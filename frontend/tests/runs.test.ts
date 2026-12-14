// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, subscribeRunEvents } from '@/services/api'
import {
  createRunCancelTracker,
  recoverSessionWork,
  resolveSubmittedRun,
} from '@/services/askRun'
import { createRound } from '@/services/round'
import AskView from '@/views/AskView.vue'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('Run 订阅', () => {
  it('从最后一个完整帧续看，保留 JWT，收到终态立即结束', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(
        'id: 2-0\nevent: node_done\ndata: {"node":"executor"}\n\nid: 3-0\ndata: {',
      ))
      .mockResolvedValueOnce(new Response(
        'id: 3-0\nevent: result\ndata: {"summary":"完成"}\n\nevent: error\ndata: {}\n\n',
      ))
    vi.stubGlobal('fetch', fetch)
    const events = []
    for await (const ev of subscribeRunEvents('r1', { accessToken: 'jwt' }, { lastEventId: '1-0' })) {
      events.push(ev.event)
    }
    expect(events).toEqual(['node_done', 'result'])
    expect(fetch.mock.calls[0][1].headers['Last-Event-ID']).toBe('1-0')
    expect(fetch.mock.calls[1][1].headers).toMatchObject({
      'Last-Event-ID': '2-0', Authorization: 'Bearer jwt',
    })
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('404 不重试', async () => {
    const fetch = vi.fn().mockResolvedValue(new Response('missing', { status: 404 }))
    vi.stubGlobal('fetch', fetch)
    await expect(subscribeRunEvents('r2', 'key').next()).rejects.toMatchObject({ status: 404 })
    expect(fetch).toHaveBeenCalledTimes(1)
  })

  it('提前点击取消，创建响应到达后补发一次取消且不再订阅', async () => {
    let complete!: (response: Response) => void
    const creation = new Promise<Response>(resolve => { complete = resolve })
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith('/ask/runs')) return creation
      return Response.json(null)
    })
    vi.stubGlobal('fetch', fetch)
    const wrapper = mount(AskView)
    try {
      await flushPromises()
      await wrapper.get('textarea').setValue('订单量')
      await wrapper.get('textarea').trigger('keydown.enter')
      await wrapper.get('.running button').trigger('click')
      expect(wrapper.text()).toContain('已取消本次提问')
      complete(Response.json({ run_id: 'late', status: 'queued' }))
      await flushPromises()
      expect(fetch.mock.calls.filter(([url]) => url.includes('/late/'))).toEqual([
        ['/ask/runs/late/cancel', expect.objectContaining({ method: 'POST' })],
      ])
    } finally {
      wrapper.unmount()
    }
  })

  it('刷新后续看活跃任务，心跳延长看门狗，点击取消立即提交到后端', async () => {
    vi.useFakeTimers()
    let controller!: ReadableStreamDefaultController<Uint8Array>
    const body = new ReadableStream<Uint8Array>({ start(c) { controller = c } })
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/ask/runs/active?')) {
        return Response.json({ run_id: 'r3', status: 'running', kind: 'ask', question: '北京订单量' })
      }
      if (url.endsWith('/r3/events')) {
        init?.signal?.addEventListener('abort', () => controller.close())
        return new Response(body)
      }
      return Response.json({})
    })
    vi.stubGlobal('fetch', fetch)
    const wrapper = mount(AskView)
    try {
      await flushPromises()
      expect(wrapper.text()).toContain('北京订单量')
      expect(fetch.mock.calls.some(([url]) => url.includes('/ask/pending'))).toBe(false)
      await vi.advanceTimersByTimeAsync(20_000)
      controller.enqueue(new TextEncoder().encode(': ping\n\n'))
      await flushPromises()
      await vi.advanceTimersByTimeAsync(20_000)
      expect(wrapper.text()).not.toContain('无新事件')
      await wrapper.get('.running button').trigger('click')
      expect(wrapper.text()).toContain('已取消本次提问')
      expect(fetch).toHaveBeenCalledWith('/ask/runs/r3/cancel', expect.objectContaining({
        method: 'POST', headers: expect.objectContaining({ 'X-API-Key': expect.any(String) }),
      }))
    } finally {
      wrapper.unmount()
    }
  })

  it('409 附着已有任务，恢复原问题，离开页面只断开订阅', async () => {
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/ask/runs')) return Response.json({ active_run_id: 'r4' }, { status: 409 })
      if (url.endsWith('/r4/events')) {
        return new Response(new ReadableStream({
          start(controller) {
            controller.enqueue(new TextEncoder().encode(
              'id: 1-0\nevent: accepted\ndata: {"question":"已有问题"}\n\n',
            ))
            init?.signal?.addEventListener('abort', () => controller.close())
          },
        }))
      }
      return Response.json(null)
    })
    vi.stubGlobal('fetch', fetch)
    const wrapper = mount(AskView)
    try {
      await flushPromises()
      await wrapper.get('textarea').setValue('另一个问题')
      await wrapper.get('textarea').trigger('keydown.enter')
      await flushPromises()
      expect(wrapper.get('.q-text').text()).toContain('已有问题')
    } finally {
      wrapper.unmount()
    }
    expect(fetch.mock.calls.some(([url]) => url.endsWith('/cancel'))).toBe(false)
    expect(fetch.mock.calls.find(([url]) => url.endsWith('/r4/events'))?.[1]?.signal?.aborted).toBe(true)
  })
})

describe('askRun 服务纯逻辑', () => {
  it('recoverSessionWork 优先返回活跃任务，无活跃任务时回退待确认卡片', async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.includes('/ask/runs/active?')) return Response.json(null)
      if (url.includes('/ask/pending?')) {
        return Response.json({ event: 'approval', card_id: 'c1', sql: 'SELECT 1', reason: '大表' })
      }
      return Response.json(null)
    })
    vi.stubGlobal('fetch', fetch)
    const recovered = await recoverSessionWork('s1', 'key', new AbortController().signal)
    expect(recovered).toEqual({
      kind: 'pending',
      card: { event: 'approval', card_id: 'c1', sql: 'SELECT 1', reason: '大表' },
    })
  })

  it('resolveSubmittedRun 在 409 带 active_run_id 时附着，其他错误透传', async () => {
    const attached = await resolveSubmittedRun(
      Promise.reject(new ApiError(409, 'busy', 'run-409')),
    )
    expect(attached).toEqual({ runId: 'run-409', attached: true })
    await expect(resolveSubmittedRun(Promise.reject(new ApiError(409, 'stale')))).rejects
      .toMatchObject({ status: 409, message: 'stale' })
  })

  it('createRunCancelTracker 在创建前取消时补发，仅重置不触发服务端取消', async () => {
    const fetch = vi.fn(async () => Response.json({ run_id: 'r9', status: 'cancelled' }))
    vi.stubGlobal('fetch', fetch)
    const tracker = createRunCancelTracker()
    const cancelledRound = createRound({ inactivityMs: 1000, onInactivity: () => undefined })
    tracker.cancel(cancelledRound)
    cancelledRound.cancel()
    expect(tracker.bind(cancelledRound, 'r9', 'key')).toBe(false)
    expect(fetch).toHaveBeenCalledWith('/ask/runs/r9/cancel', expect.objectContaining({
      method: 'POST',
    }))

    fetch.mockClear()
    const resetRound = createRound({ inactivityMs: 1000, onInactivity: () => undefined })
    tracker.clear()
    resetRound.cancel()
    expect(tracker.bind(resetRound, 'r10', 'key')).toBe(false)
    expect(fetch).not.toHaveBeenCalled()
  })
})
