// 一次"提问轮次"的状态机（纯函数：state + action -> state，可单测、可时间旅行调试）。
// 与后端边界：这里的 action 只来自 SSE 事件，不掺任何网络/UI 细节。
import type { AskEvent, PendingEvent, ResultEvent, NodeDoneEvent } from '@/types/events'

export type Phase =
  | 'idle' | 'running' | 'clarifying' | 'approving' | 'confirming_metric'
  | 'done' | 'error' | 'cancelled'

export interface TimelineEntry {
  node: string
  latency_ms?: number
  detail?: Record<string, unknown>
}

export interface AskState {
  phase: Phase
  question: string
  timeline: TimelineEntry[]
  pending?: PendingEvent
  result?: ResultEvent
  error?: string
}

export const initialState: AskState = {
  phase: 'idle',
  question: '',
  timeline: [],
}

export type AskAction =
  | { type: 'start'; question: string }
  | { type: 'resume' }
  | { type: 'event'; ev: AskEvent }
  | { type: 'reset' }
  | { type: 'cancel' }

export function askReducer(state: AskState, action: AskAction): AskState {
  switch (action.type) {
    case 'start':
      return { ...initialState, phase: 'running', question: action.question }
    case 'resume':
      return { ...state, phase: 'running', pending: undefined }
    case 'reset':
      return initialState
    case 'cancel':
      // 用户主动取消：保留问题与已产出的轨迹作为证据，但明确标记未完成
      return { ...state, phase: 'cancelled' }
    case 'event':
      return applyEvent(state, action.ev)
  }
}

const PENDING_PHASE = {
  clarification: 'clarifying',
  approval: 'approving',
  metric_confirmation: 'confirming_metric',
} as const

function applyEvent(state: AskState, ev: AskEvent): AskState {
  switch (ev.event) {
    case 'accepted':
      return { ...state, phase: 'running', question: state.question || ev.question || '' }
    case 'cancelled':
      return { ...state, phase: 'cancelled', pending: undefined }
    case 'node_done': {
      const e = ev as NodeDoneEvent
      // 同一节点可能一轮出现多次（重试/自愈），时间线保留全量——它就是排查询链
      return {
        ...state,
        timeline: [...state.timeline, { node: e.node, latency_ms: e.latency_ms, detail: e.detail }],
      }
    }
    case 'clarification':
    case 'approval':
    case 'metric_confirmation':
      return {
        ...state, phase: PENDING_PHASE[ev.event], question: ev.original_question, pending: ev,
      }
    case 'result':
      return { ...state, phase: 'done', pending: undefined, result: ev as ResultEvent }
    case 'error':
      return { ...state, phase: 'error', pending: undefined, error: ev.message }
    default:
      return state
  }
}
