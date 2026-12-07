// @vitest-environment jsdom
// App 外壳冒烟：真实挂载一次（路由 + 健康单例 + 会话模块全跑真），
// 拦"构建过但一挂载就炸"的运行时错（模块循环依赖/顶层副作用/模板绑定）。
// 注意：健康探测是异步状态机，用 waitFor 轮询等状态落定，不用一次性 flush。
import { mount } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import App from '@/App.vue'

const router = createRouter({
  history: createMemoryHistory(),
  routes: [{ path: '/', component: { template: '<div class="stub-view" />' } }],
})

describe('DataCrew App 外壳', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: true })))
  })

  it('挂载即显示品牌、当前对话与健康灯（探测桩返回 ok → 服务已连接）', async () => {
    await router.push('/')
    const w = mount(App, { global: { plugins: [router] } })
    await router.isReady()
    await vi.waitFor(() => expect(w.text()).toContain('服务已连接'))
    expect(w.text()).toContain('DataCrew')
    expect(w.text()).toContain('智能问数')
    expect(w.text()).toContain('问数工作台')
    expect(w.text()).not.toContain('SchemaCurator')
    expect(w.text()).not.toContain('七道闸')
    expect(w.text()).not.toContain('SSE v1')
    expect(w.find('.stub-view').exists()).toBe(true)
  })

  it('探测失败（点灯重探）→ 显示服务未连接并给自然提示（不假装绿）', async () => {
    await router.push('/')
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('down'))))
    const w = mount(App, { global: { plugins: [router] } })
    await router.isReady()
    await w.find('.health').trigger('click')
    await vi.waitFor(() => expect(w.text()).toContain('服务未连接'))
    expect(w.text()).toContain('暂时无法连接到数据服务，请稍后重试')
    expect(w.text()).not.toContain('docker')
  })
})
