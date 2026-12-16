// @vitest-environment jsdom
// 组件测试：只测"展示契约"——组件的渲染规则是产品行为的一部分
// （时间线的重试徽标、Markdown 消毒、结果卡标签页），值得单测锁死。
import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import AskForm from '@/components/AskForm.vue'
import EventTimeline from '@/components/EventTimeline.vue'
import MarkdownBlock from '@/components/MarkdownBlock.vue'
import ReportExports from '@/components/ReportExports.vue'
import ResultCard from '@/components/ResultCard.vue'
import type { ResultEvent } from '@/types/events'

const baseResult: ResultEvent = {
  event: 'result',
  summary: '实付销售额 **120 万**。',
  sql: 'SELECT channel, SUM(pay_amount) FROM biz.orders GROUP BY channel',
  columns: ['channel', 'pay_amount'],
  rows: [['app', 700000], ['mini', 500000]],
  row_count: 2,
  chart_url: '/files/charts/x.svg',
}

describe('ReportExports', () => {
  it('加载更早报告时保留已展示的列表，最后一页隐藏入口', async () => {
    const fetchReports = vi.fn()
      .mockResolvedValueOnce(Response.json(
        [{ id: 'latest', question: '本月报告', status: 'ready' }],
        { headers: { 'X-Next-Cursor': 'latest' } },
      ))
      .mockResolvedValueOnce(Response.json(
        [{ id: 'older', question: '上月报告', status: 'ready' }],
      ))
    vi.stubGlobal('fetch', fetchReports)
    const wrapper = mount(ReportExports, {
      props: { member: { accessToken: 'test-token' }, selection: null },
    })
    try {
      await flushPromises()
      const nextButton = wrapper.findAll('button').find(button => button.text() === '加载更早报告')
      expect(nextButton).toBeDefined()
      await nextButton!.trigger('click')
      await flushPromises()
      expect(fetchReports).toHaveBeenNthCalledWith(2, '/reports?before=latest', expect.any(Object))
      expect(wrapper.findAll('li span:first-child').map(item => item.text())).toEqual([
        '本月报告', '上月报告',
      ])
      expect(wrapper.text()).not.toContain('加载更早报告')
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
    }
  })
})

describe('EventTimeline', () => {
  it('空时间线不渲染（没有节点事件时不该占位）', () => {
    const w = mount(EventTimeline, { props: { entries: [] } })
    expect(w.find('.timeline').exists()).toBe(false)
  })

  it('渲染步骤中文名 + 延迟 + 耗时（不暴露内部节点名）', () => {
    const w = mount(EventTimeline, {
      props: {
        entries: [
          { node: 'schema_curator', latency_ms: 12 },
          { node: 'sql_generator', latency_ms: 340 },
        ],
      },
    })
    expect(w.text()).toContain('查找相关数据')
    expect(w.text()).toContain('整理查询方式')
    expect(w.text()).toContain('12ms')
    expect(w.text()).toContain('340ms')
    expect(w.text()).toContain('耗时 352ms')
    expect(w.find('.tl-node').exists()).toBe(false)
    expect(w.text()).not.toContain('schema_curator')
  })

  it('同步骤第二次出现打 ×2 重试徽标', () => {
    const w = mount(EventTimeline, {
      props: {
        entries: [
          { node: 'executor', latency_ms: 100 },
          { node: 'executor', latency_ms: 90 },
        ],
      },
    })
    const retry = w.findAll('.tl-retry')
    expect(retry).toHaveLength(1)
    expect(retry[0].text()).toBe('×2')
    expect(w.text()).toContain('读取数据')
  })

  it('detail 扁平化为 chip（含嵌套对象 JSON 摘要）', () => {
    const w = mount(EventTimeline, {
      props: { entries: [{ node: 'executor', detail: { n: 1000, meta: { retries: 1 } } }] },
    })
    expect(w.text()).toContain('n')
    expect(w.text()).toContain('1000')
    expect(w.text()).toContain('{"retries":1}')
  })
})

describe('MarkdownBlock（LLM 输出按不可信内容处理）', () => {
  it('渲染 Markdown 表格/加粗', () => {
    const w = mount(MarkdownBlock, { props: { content: '| a | b |\n|---|---|\n| 1 | 2 |' } })
    expect(w.find('table').exists()).toBe(true)
  })

  it('消毒脚本与事件属性（XSS 不执行）', () => {
    const w = mount(MarkdownBlock, {
      props: {
        content: '<img src=x onerror="window.__xss=1">\n\n<script>window.__xss2=1</script>',
      },
    })
    const html = w.html()
    expect(html).not.toContain('onerror')
    expect(html).not.toContain('<script')
    expect((window as unknown as { __xss?: number }).__xss).toBeUndefined()
  })
})

describe('ResultCard', () => {
  const mountCard = (patch: Partial<ResultEvent> = {}) =>
    mount(ResultCard, { props: { result: { ...baseResult, ...patch }, apiKey: 'dev-key-001' } })

  it('默认落在结论页，展示统计且不含技术黑话', () => {
    const w = mountCard({ retry_count: 1 })
    expect(w.text()).toContain('查询完成')
    expect(w.text()).toContain('120 万')
    expect(w.text()).toContain('已自动修正 1 次')
    expect(w.text()).not.toContain('七道闸')
    expect(w.text()).not.toContain('自愈')
    expect(w.find('.markdown').exists()).toBe(true)
  })

  it('图表 Tab 仅在 chart_url 存在时出现', () => {
    expect(mountCard().text()).toContain('图表')
    const noChart = mountCard({ chart_url: null })
    expect(noChart.text()).not.toContain('图表')
  })

  it('点击 Tab 切换标签页', async () => {
    const w = mountCard()
    const tabs = w.findAll('.tab')
    expect(tabs.map((t) => t.text())).toEqual(['结论', '查询明细', '数据表', '图表'])
    await tabs[2].trigger('click') // 数据表
    expect(w.find('table').exists()).toBe(true)
    expect(w.text()).toContain('#') // 行号列
    await tabs[1].trigger('click') // 查询明细
    expect(w.find('pre').text()).toContain('SELECT')
  })

  it('high + agreed 渲染双路核验一致徽标与口径核验说明', async () => {
    const w = mountCard({
      verification: {
        confidence: 'high',
        consistency: 'agreed',
        verdict: 'passed',
        sql_explanation: '按渠道汇总实付金额',
      },
    })
    const badge = w.find('.verification-badge')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toBe('双路核验一致')
    expect(badge.classes()).toContain('ok')
    expect(w.find('.verification-note').text()).toContain('核验口径')
    expect(w.find('.verification-note').text()).toContain('按渠道汇总实付金额')
    expect(w.find('.verification-warning').exists()).toBe(false)

    // 切换到查询明细也保留口径核验说明
    const sqlTab = w.findAll('.tab').find((t) => t.text() === '查询明细')!
    await sqlTab.trigger('click')
    expect(w.find('.verification-note-sql').text()).toContain('按渠道汇总实付金额')
  })

  it('high + deterministic 渲染确定性口径徽标', () => {
    const w = mountCard({
      verification: {
        confidence: 'high',
        consistency: 'deterministic',
        verdict: 'skipped',
        sql_explanation: '匹配已确认指标口径：实付销售额',
      },
    })
    const badge = w.find('.verification-badge')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toBe('确定性口径')
    expect(badge.classes()).toContain('ok')
  })

  it('medium + arbitrated 渲染已仲裁核验徽标', () => {
    const w = mountCard({
      verification: {
        confidence: 'medium',
        consistency: 'arbitrated',
        verdict: 'arbitrated',
        sql_explanation: '仲裁后保留剔除退款订单的口径',
      },
    })
    const badge = w.find('.verification-badge')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toBe('已仲裁核验')
    expect(badge.classes()).toContain('accent')
  })

  it('low + degraded + warning 渲染需人工复核徽标与警告提醒条', () => {
    const w = mountCard({
      verification: {
        confidence: 'low',
        consistency: 'divergent',
        verdict: 'degraded',
        sql_explanation: '统计近 7 天订单实付总额',
        warning: '双路交叉验证存在差异，建议核对时间窗口与过滤条件。',
      },
    })
    const badge = w.find('.verification-badge')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toBe('需人工复核')
    expect(badge.classes()).toContain('warn')
    const warning = w.find('.verification-warning')
    expect(warning.exists()).toBe(true)
    expect(warning.attributes('role')).toBe('alert')
    expect(warning.text()).toContain('双路交叉验证存在差异，建议核对时间窗口与过滤条件。')
  })

  it('无 verification 字段的旧结果与拒答结果保持原样，不渲染核验徽标或提醒', () => {
    const legacy = mountCard()
    expect(legacy.find('.verification-badge').exists()).toBe(false)
    expect(legacy.find('.verification-note').exists()).toBe(false)
    expect(legacy.find('.verification-warning').exists()).toBe(false)

    const refused = mountCard({
      refusal: '超出权限范围',
      verification: {
        confidence: 'low',
        consistency: 'divergent',
        verdict: 'degraded',
        warning: '不应显示在拒答上',
      },
    })
    expect(refused.find('.verification-badge').exists()).toBe(false)
    expect(refused.find('.verification-warning').exists()).toBe(false)
  })
})

describe('AskForm', () => {
  it('展示纯业务示例问题且无测试标签或接口路径，点击即填入', async () => {
    const w = mount(AskForm, { props: { disabled: false } })
    expect(w.text()).not.toContain('POST /ask')
    expect(w.text()).not.toContain('正常问')
    expect(w.text()).not.toContain('澄清')
    expect(w.text()).not.toContain('审批')

    const examples = w.findAll('.example-link')
    expect(examples.map((b) => b.text())).toEqual([
      '上个月各渠道实付销售额是多少',
      '销售额是多少',
      '流量日志表一共有多少行记录',
    ])
    await examples[1].trigger('click')
    expect((w.find('textarea').element as HTMLTextAreaElement).value).toBe('销售额是多少')
  })
})
