import { describe, expect, it } from 'vitest'
import { buildVerificationView } from '@/services/verification'

describe('buildVerificationView', () => {
  it('缺失或 null 返回 null', () => {
    expect(buildVerificationView(undefined)).toBeNull()
    expect(buildVerificationView(null)).toBeNull()
  })

  it('high + deterministic 映射为确定性口径（ok）', () => {
    const view = buildVerificationView({
      confidence: 'high',
      consistency: 'deterministic',
      verdict: 'skipped',
      sql_explanation: '  统计已支付订单的实付金额汇总  ',
      warning: null,
    })
    expect(view).toEqual({
      badgeLabel: '确定性口径',
      badgeTone: 'ok',
      consistencyLabel: '确定性口径匹配',
      sqlExplanation: '统计已支付订单的实付金额汇总',
      warning: null,
    })
  })

  it('high + agreed 映射为双路核验一致（ok）', () => {
    const view = buildVerificationView({
      confidence: 'high',
      consistency: 'agreed',
      verdict: 'passed',
      sql_explanation: '按渠道分组统计上月实付金额',
    })
    expect(view?.badgeLabel).toBe('双路核验一致')
    expect(view?.badgeTone).toBe('ok')
    expect(view?.consistencyLabel).toBe('双路结果一致')
    expect(view?.sqlExplanation).toBe('按渠道分组统计上月实付金额')
    expect(view?.warning).toBeNull()
  })

  it('medium + arbitrated 映射为已仲裁核验（accent）', () => {
    const view = buildVerificationView({
      confidence: 'medium',
      consistency: 'arbitrated',
      verdict: 'arbitrated',
      sql_explanation: '经仲裁选用包含退款过滤的订单口径',
    })
    expect(view?.badgeLabel).toBe('已仲裁核验')
    expect(view?.badgeTone).toBe('accent')
    expect(view?.consistencyLabel).toBe('分歧已仲裁')
    expect(view?.sqlExplanation).toBe('经仲裁选用包含退款过滤的订单口径')
  })

  it('medium + single/skipped 映射为已语义核验（accent）', () => {
    const singleView = buildVerificationView({
      confidence: 'medium',
      consistency: 'single',
      verdict: 'passed',
    })
    expect(singleView?.badgeLabel).toBe('已语义核验')
    expect(singleView?.badgeTone).toBe('accent')
    expect(singleView?.consistencyLabel).toBe('单路语义核验')

    const skippedView = buildVerificationView({
      confidence: 'medium',
      consistency: 'single',
      verdict: 'skipped',
      sql_explanation: '   ',
      warning: '',
    })
    expect(skippedView?.badgeLabel).toBe('已语义核验')
    expect(skippedView?.sqlExplanation).toBeNull()
    expect(skippedView?.warning).toBeNull()
  })

  it('low + degraded/divergent 映射为需人工复核（warn）并保留 warning', () => {
    const view = buildVerificationView({
      confidence: 'low',
      consistency: 'divergent',
      verdict: 'degraded',
      sql_explanation: '统计近30天订单金额',
      warning: '  两条生成路径结果不一致，请复核时间筛选范围。  ',
    })
    expect(view?.badgeLabel).toBe('需人工复核')
    expect(view?.badgeTone).toBe('warn')
    expect(view?.consistencyLabel).toBe('双路结果存在分歧')
    expect(view?.warning).toBe('两条生成路径结果不一致，请复核时间筛选范围。')
    expect(view?.sqlExplanation).toBe('统计近30天订单金额')
  })
})
