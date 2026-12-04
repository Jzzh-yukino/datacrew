// DataCrew SSE 事件契约（与 app/application/ask_service.py 的产出逐字段对齐）
// 帧格式：event: <类型>\n data: <json>\n\n（注意 finrag 的帧没有 event: 头）

export interface NodeDoneEvent {
  event: 'node_done'
  node: string
  latency_ms?: number
  detail?: Record<string, unknown>
}

export interface ClarificationEvent {
  event: 'clarification'
  type: 'clarification'
  question: string
  options: string[]
}

export interface ApprovalEvent {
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

export interface MetricConfirmationEvent {
  event: 'metric_confirmation'
  type: 'metric_confirmation'
  draft: MetricDraft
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
}

export interface ErrorEvent {
  event: 'error'
  message: string
}

export type AskEvent =
  | NodeDoneEvent
  | ClarificationEvent
  | ApprovalEvent
  | MetricConfirmationEvent
  | ResultEvent
  | ErrorEvent

export type EventType = AskEvent['event']
