// SQL 语义核验元数据视图转换（纯函数，零 Vue 依赖）。
import type { VerificationInfo } from '@/types/events'

export type VerificationBadgeTone = 'accent' | 'ok' | 'warn'

export interface VerificationViewModel {
  badgeLabel: string
  badgeTone: VerificationBadgeTone
  consistencyLabel: string
  sqlExplanation: string | null
  warning: string | null
}

const CONSISTENCY_LABELS: Record<VerificationInfo['consistency'], string> = {
  deterministic: '确定性口径匹配',
  agreed: '双路结果一致',
  arbitrated: '分歧已仲裁',
  single: '单路语义核验',
  divergent: '双路结果存在分歧',
}

function normalizeText(value?: string | null): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

function resolveBadge(
  confidence: VerificationInfo['confidence'],
  consistency: VerificationInfo['consistency'],
): { badgeLabel: string; badgeTone: VerificationBadgeTone } {
  if (confidence === 'high') {
    if (consistency === 'deterministic') {
      return { badgeLabel: '确定性口径', badgeTone: 'ok' }
    }
    return { badgeLabel: '双路核验一致', badgeTone: 'ok' }
  }
  if (confidence === 'medium') {
    if (consistency === 'arbitrated') {
      return { badgeLabel: '已仲裁核验', badgeTone: 'accent' }
    }
    return { badgeLabel: '已语义核验', badgeTone: 'accent' }
  }
  return { badgeLabel: '需人工复核', badgeTone: 'warn' }
}

/** 将后端返回的 verification 元数据转换为可直接渲染的视图模型；缺失时返回 null。 */
export function buildVerificationView(
  verification?: VerificationInfo | null,
): VerificationViewModel | null {
  if (!verification) return null
  const { badgeLabel, badgeTone } = resolveBadge(
    verification.confidence,
    verification.consistency,
  )
  return {
    badgeLabel,
    badgeTone,
    consistencyLabel: CONSISTENCY_LABELS[verification.consistency] ?? verification.consistency,
    sqlExplanation: normalizeText(verification.sql_explanation),
    warning: normalizeText(verification.warning),
  }
}
