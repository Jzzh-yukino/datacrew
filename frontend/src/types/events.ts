// DataCrew SSE 事件契约（与 app/application/ask_service.py 的产出逐字段对齐）
// 帧格式：event: <类型>\n data: <json>\n\n（注意 finrag 的帧没有 event: 头）

export interface NodeDoneEvent {
  event: 'node_done'
  node: string
  latency_ms?: number
  detail?: Record<string, unknown>
}

interface PendingCard {
  card_id: string
  original_question: string
}

export interface ClarificationEvent extends PendingCard {
  event: 'clarification'
  type: 'clarification'
  question: string
  options: string[]
}

export interface ApprovalEvent extends PendingCard {
  event: 'approval'
  type: 'approval'
  reason: string
  sql: string
}

export interface MetricDraft {
  draft_id: string
  version: number
  definition_digest: string
  definition: {
    name: string
    population: string
    formula: string
    filters: string[]
    time_basis: string
    unit: string
  }
}

export type MetricDecision = Pick<MetricDraft, 'draft_id' | 'version' | 'definition_digest'> & {
  approved: boolean
}

export interface MetricConfirmationEvent extends PendingCard {
  event: 'metric_confirmation'
  type: 'metric_confirmation'
  draft: MetricDraft
}

export interface VerificationInfo {
  confidence: 'high' | 'medium' | 'low'
  consistency: 'agreed' | 'arbitrated' | 'single' | 'deterministic' | 'divergent'
  sql_explanation?: string | null
  verdict: 'passed' | 'arbitrated' | 'degraded' | 'skipped'
  warning?: string | null
}

export interface ResultEvent {
  event: 'result'
  summary: string
  sql: string | null
  columns: string[] | null
  rows: unknown[][] | null
  row_count?: number
  chart_url?: string | null
  retry_count?: number
  refusal?: string | null
  analysis_id?: string | null
  row_limit_reached?: boolean
  verification?: VerificationInfo | null
}

export interface ErrorEvent {
  event: 'error'
  message: string
  code?: 'stale_card' | 'worker_lost' | 'member_revoked'
}

export interface RunCreated {
  run_id: string
  status: string
}

export interface ActiveRun extends RunCreated {
  kind: 'ask' | 'resume'
  question?: string | null
  created_at?: string
}

export interface AcceptedEvent extends RunCreated {
  event: 'accepted'
  question?: string
}

export interface CancelledEvent {
  event: 'cancelled'
  run_id?: string
  message: string
}

export type PendingEvent = ClarificationEvent | ApprovalEvent | MetricConfirmationEvent

export type AskEvent =
  | AcceptedEvent
  | CancelledEvent
  | NodeDoneEvent
  | PendingEvent
  | ResultEvent
  | ErrorEvent

export type EventType = AskEvent['event']
