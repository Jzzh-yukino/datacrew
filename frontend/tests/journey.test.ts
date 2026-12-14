// @vitest-environment jsdom
// UI 端到端旅程：AskView 把事件渲染成正确的界面。
// 与 tests/api.stream.test.ts 的分工：那个锁"流式管道收敛"，这个锁"AskView 编排"。
// 旅程回归：
//   ① 澄清卡 → 人类回答 → 结果卡，全程无错误横幅（30s 看门狗不得误报）；
//   ② 页面在后端不可达时打开 → 后端恢复 → 横幅消失、提问解锁
//      （曾经的坑：isDown 是普通 getter，解构即固化，"后端恢复了横幅永不消"）。
// 用手工 reader 桩：jsdom 的 Response 不支持流构造，必须绕开。
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AskView from '@/views/AskView.vue'

// ---- 后端真实帧序（event: + data: JSON，与 app/api/main.py 一致）----
function frame(event: string, payload = ''): string {
  return `event: ${event}\ndata: {"event":"${event}"${payload ? ',' + payload : ''}}\n\n`
}
const ASK_CHUNKS = [
  frame('clarification', '"card_id":"clarify-1","original_question":"销售额是多少","question":"您说的销售额是指 GMV 还是实付销售额？","options":["GMV","实付销售额"]'),
]
const RESUME_CHUNKS = [
  frame('node_done', '"node":"schema_curator","latency_ms":12'),
  frame('node_done', '"node":"sql_generator","latency_ms":8') + frame('node_done', '"node":"executor","latency_ms":20'),
  frame('result', '"summary":"app 渠道占比最高。","sql":"SELECT 1","columns":["c"],"rows":[["1"]],"row_count":1'),
]

// 可控后端：健康灯可开关，提交任务后订阅对应事件流
function stubBackend(opts: {
  healthOk: () => boolean
  askChunks?: string[]
  pending?: () => object | null
  resumeStatus?: number
}) {
  const enc = new TextEncoder()
  const fetch = vi.fn(async (url: string, _init?: RequestInit) => {
    const u = String(url)
    if (u.endsWith('/health')) return { ok: opts.healthOk() }
    if (u.includes('/ask/runs/active?')) return { ok: true, json: async () => null }
    if (u.includes('/ask/pending?')) return { ok: true, json: async () => opts.pending?.() ?? null }
    if (u.endsWith('/ask/discard')) return { ok: true, status: 204 }
    if (u.endsWith('/ask/runs/resume') && opts.resumeStatus === 409) {
      return { ok: false, status: 409, text: async (): Promise<string> => '待确认事项已结束或已变更' }
    }
    if (u.endsWith('/ask/runs') || u.endsWith('/ask/runs/resume')) {
      const id = u.endsWith('/resume') ? 'resume-1' : 'ask-1'
      return { ok: true, json: async () => ({ run_id: id, status: 'queued' }) }
    }
    const chunks = u.endsWith('/resume-1/events') ? RESUME_CHUNKS : (opts.askChunks ?? ASK_CHUNKS)
    let i = 0
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => {
            if (i < chunks.length) {
              const value = enc.encode(chunks[i++])
              await new Promise((r) => setTimeout(r, 2))
              return { done: false, value }
            }
            return { done: true, value: undefined }
          },
          cancel: async () => undefined,
        }),
      },
    } as unknown as Response
  })
  vi.stubGlobal('fetch', fetch)
  return fetch
}

describe('AskView 旅程', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('回归：页面在后端不可达时打开，后端恢复后横幅消失、提问解锁', async () => {
    let healthOk = false
    stubBackend({ healthOk: () => healthOk })
    const w = mount(AskView)
    await flushPromises()
    expect(w.text()).toContain('数据服务暂时未连接') // 探测中即视为不可达：门控先行

    await w.find('.health-banner button').trigger('click') // 立即重试（仍失败）
    await flushPromises()

    healthOk = true
    await w.find('.health-banner button').trigger('click')
    await vi.waitFor(() => expect(w.text()).not.toContain('数据服务暂时未连接'))
  })

  it('提问出澄清卡；点选项回答后出结果卡，全程无错误横幅', async () => {
    stubBackend({ healthOk: () => true })
    const w = mount(AskView)
    await flushPromises()

    await w.find('textarea').setValue('上个月各渠道实付销售额')
    await w.find('textarea').trigger('keydown.enter')
    await vi.waitFor(() => expect(w.text()).toContain('GMV'))
    expect(w.find('.clarify').exists()).toBe(true)

    const opts = w.findAll('.clarify .options button')
    expect(opts.length).toBeGreaterThan(0)
    await opts[0].trigger('click')

    await vi.waitFor(() => expect(w.text()).toContain('查询完成'))
    expect(w.text()).not.toContain('无新事件')
    expect(w.text()).not.toContain('连接中断')
  })

  it('重新打开会话时显示待确认事项，放弃后可继续提问', async () => {
    const pending = {
      event: 'clarification', type: 'clarification', card_id: 'pending-1',
      original_question: '上个月各渠道的销售额是多少',
      question: '请选择销售额口径', options: ['GMV', '实付销售额'],
    }
    const fetch = stubBackend({ healthOk: () => true, pending: () => pending })
    const w = mount(AskView)
    try {
      await vi.waitFor(() => expect(w.text()).toContain(pending.question))
      expect(w.text()).toContain(pending.original_question)
      await w.find('textarea').setValue('下一个问题')
      const submit = w.find<HTMLButtonElement>('.ask-form .cmd button')
      expect(submit.element.disabled).toBe(true)
      const discard = w.findAll('button').find((button) => button.text() === '放弃本次提问')!
      await discard.trigger('click')

      await vi.waitFor(() => expect(submit.element.disabled).toBe(false))
      expect(w.find('.clarify').exists()).toBe(false)
      const sent = fetch.mock.calls.find(([url]) => url.endsWith('/ask/discard'))
      expect(JSON.parse(String(sent?.[1]?.body)).card_id).toBe(pending.card_id)
    } finally {
      w.unmount()
    }
  })

  it('拒绝过期审批后显示新的卡片，等待用户重新决定', async () => {
    let pending = {
      event: 'approval', type: 'approval', card_id: 'approval-1',
      original_question: '旧查询', reason: '查询需要审批', sql: 'SELECT 1',
    }
    const fetch = stubBackend({ healthOk: () => true, pending: () => pending, resumeStatus: 409 })
    const w = mount(AskView)
    try {
      await vi.waitFor(() => expect(w.text()).toContain('SELECT 1'))
      pending = { ...pending, card_id: 'approval-2', original_question: '新查询', sql: 'SELECT 2' }
      const approve = w.findAll('.approval button').find((button) => button.text().includes('确认并继续'))!
      await approve.trigger('click')

      await vi.waitFor(() => expect(w.text()).toContain('SELECT 2'))
      expect(w.text()).toContain('待确认事项已结束或已变更')
      const submissions = fetch.mock.calls.filter(([url]) => url.endsWith('/ask/runs/resume'))
      expect(submissions).toHaveLength(1)
      expect(JSON.parse(String(submissions[0][1]?.body))).toMatchObject({
        card_id: 'approval-1', value: { approved: true },
      })
    } finally {
      w.unmount()
    }
  })

  it.each([['确认并查询', true], ['拒绝', false]])('口径草案的「%s」回传完整草案凭据', async (label, approved) => {
    const draft = {
      draft_id: 'draft-1', version: 1, definition_digest: 'digest-1',
      definition: {
        name: '优质订单量', population: '订单', formula: '统计订单数',
        filters: ['实付金额大于 100 元'], time_basis: '下单时间', unit: '单',
      },
    }
    const fetch = stubBackend({
      healthOk: () => true,
      askChunks: [frame('metric_confirmation', `"type":"metric_confirmation","card_id":"metric-1","original_question":"新增指标优质订单量","draft":${JSON.stringify(draft)}`)],
    })
    const w = mount(AskView)
    await flushPromises()

    await w.find('textarea').setValue('新增指标优质订单量')
    await w.find('textarea').trigger('keydown.enter')
    await vi.waitFor(() => expect(w.find('.metric-confirmation').text()).toContain('实付金额大于 100 元'))

    const button = w.findAll('.metric-confirmation button').find((item) => item.text() === label)!
    await vi.waitFor(() => expect((button.element as HTMLButtonElement).disabled).toBe(false))
    await button.trigger('click')
    await vi.waitFor(() => expect(w.text()).toContain('查询完成'))

    const sent = fetch.mock.calls.find(([url]) => url.endsWith('/ask/runs/resume'))
    expect(JSON.parse(String(sent?.[1]?.body))).toMatchObject({
      card_id: 'metric-1',
      value: { draft_id: draft.draft_id, version: draft.version,
        definition_digest: draft.definition_digest, approved },
    })
    expect(w.find('.metric-confirmation').exists()).toBe(false)
    w.unmount()
  })

  it('顶部上下文栏默认折叠设置面板，展开后可切换对话与登录', async () => {
    const fetch = vi.fn(async (url: string) => {
      const u = String(url)
      if (u.endsWith('/health')) return { ok: true }
      if (u.includes('/ask/pending?')) return { ok: true, json: async () => null }
      if (u.endsWith('/auth/login')) {
        return { ok: true, json: async () => ({ access_token: 'tok-1' }) }
      }
      if (u.startsWith('/reports')) return Response.json([])
      return { ok: true, json: async () => null }
    })
    vi.stubGlobal('fetch', fetch)
    const w = mount(AskView)
    await flushPromises()

    const toggle = w.findAll('button').find((b) => b.text() === '账号与设置')!
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(w.find('#workspace-settings').exists()).toBe(false)

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(w.find('#workspace-settings').exists()).toBe(true)

    await w.find('#workspace-settings input[type="email"]').setValue('analyst@company.com')
    await w.find('#workspace-settings input[type="password"]').setValue('secret123')
    await w.find('#workspace-settings form.member-login').trigger('submit')
    await flushPromises()

    expect(w.text()).toContain('analyst@company.com')
    expect(w.text()).toContain('退出登录')
    expect(w.find('#workspace-settings').exists()).toBe(false)

    w.unmount()
  })
})
