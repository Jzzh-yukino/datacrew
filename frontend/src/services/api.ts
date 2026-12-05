// 后端 HTTP 客户端：ask / resume 的 SSE 流 + 带鉴权的文件下载。
// 鉴权走 X-API-Key 头（与 API 的 require_api_key 一致），key 运行时传入——
// 界面可直接改（localStorage 持久化），不需要重新构建。
// 图表经 fetch 拿 blob，因为 <img src> 带不了自定义头。
import { createSseParser, type SseFrame } from './sse'
import type { AskEvent, MetricDecision, PendingEvent } from '@/types/events'

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
    this.name = 'ApiError'
  }
}

/** API 基址：dev 留空走 Vite proxy；生产由 VITE_API_BASE 指向网关。
 *  导出它是为了让健康探测（useHealth）打到同一个后端，别各写各的。 */
export const API_BASE: string = import.meta.env.VITE_API_BASE ?? ''

export type MemberCredential = { accessToken: string }
export type Credential = string | MemberCredential
export type AnalysisSelection = { session_id: string; analysis_id: string }
export type ReportExport = {
  id: string
  question: string
  status: 'pending_dispatch' | 'queued' | 'running' | 'retrying' | 'ready' | 'failed' | 'revoked'
}

type ReportPage = {
  reports: ReportExport[]
  nextCursor: string | null
}

function authHeaders(credential: Credential): Record<string, string> {
  const h: Record<string, string> = { 'Content-Type': 'application/json' }
  if (typeof credential !== 'string') h.Authorization = `Bearer ${credential.accessToken}`
  else if (credential) h['X-API-Key'] = credential
  return h
}

export async function loginMember(email: string, password: string): Promise<MemberCredential> {
  const res = await fetch(API_BASE + '/auth/login', {
    method: 'POST',
    headers: authHeaders(''),
    body: JSON.stringify({ email, password }),
  })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
  const { access_token } = await res.json() as { access_token: string }
  return { accessToken: access_token }
}

export async function submitAnalysisExport(
  selection: AnalysisSelection, member: MemberCredential,
): Promise<ReportExport> {
  const res = await fetch(API_BASE + '/reports', {
    method: 'POST',
    headers: authHeaders(member),
    body: JSON.stringify(selection),
  })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
  return res.json()
}

export async function listReportExports(
  member: MemberCredential, before?: string,
): Promise<ReportPage> {
  const query = before ? `?before=${encodeURIComponent(before)}` : ''
  const res = await fetch(API_BASE + '/reports' + query, { headers: authHeaders(member) })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
  return { reports: await res.json(), nextCursor: res.headers.get('X-Next-Cursor') }
}

export async function retryReportExport(id: string, member: MemberCredential): Promise<ReportExport> {
  const res = await fetch(API_BASE + `/reports/${encodeURIComponent(id)}/retry`, {
    method: 'POST', headers: authHeaders(member),
  })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
  return res.json()
}

export async function downloadReportExport(id: string, member: MemberCredential): Promise<Blob> {
  const res = await fetch(API_BASE + `/reports/${encodeURIComponent(id)}/download`, {
    headers: authHeaders(member),
  })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
  return res.blob()
}

/** 通用的 POST SSE：把响应流转成结构化事件序列。 */
export async function* postSse(
  path: string,
  body: unknown,
  credential: Credential,
  signal?: AbortSignal,
): AsyncGenerator<AskEvent> {
  const res = await fetch(API_BASE + path, {
    method: 'POST',
    headers: authHeaders(credential),
    body: JSON.stringify(body),
    signal,
  })
  if (!res.ok || !res.body) {
    throw new ApiError(res.status, await safeText(res))
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  const queue: AskEvent[] = []

  const parser = createSseParser((frame: SseFrame) => {
    if (!frame.data) return
    let payload: Record<string, unknown>
    try {
      payload = JSON.parse(frame.data)
    } catch {
      return // 非 JSON 帧（心跳/注释）忽略
    }
    // datacrew 帧带 event: 头；没有时退回 payload.event
    queue.push({ ...payload, event: frame.event ?? payload.event } as AskEvent)
  })

  // 朴素 read 循环：解析器是同步的，一个块里的多帧在同一轮 yield 完，块间靠 read() 天然同步。
  // 曾经的坑（线上事故，2026-10-03 实机复现）：初版用 wake/notify 做"跨块信号量"——
  // notify 只在 parser.feed 时触发，feed 只在 reader.read 之后发生，而循环却在等 wake
  // 才肯继续 read：第一个块的事件 yield 完后死锁，生成器永不收敛 → run() 的 for-await
  // 永不退出 → 轮次永不 settle → 30s 无事件看门狗把已经显示的结果误报成错误横幅。
  // 回归测试见 tests/api.stream.test.ts（多分片流 + 生成器必须收敛 + 迟到尾帧）。
  try {
    while (true) {
      const { value, done: streamDone } = await reader.read()
      if (value) parser.feed(decoder.decode(value, { stream: true }))
      while (queue.length > 0) {
        yield queue.shift() as AskEvent
      }
      if (streamDone) break
    }
    const tail = decoder.decode()
    if (tail) parser.feed(tail)
    while (queue.length > 0) {
      yield queue.shift() as AskEvent
    }
  } finally {
    reader.cancel().catch(() => undefined)
  }
}

export function askStream(
  question: string,
  sessionId: string,
  credential: Credential,
  signal?: AbortSignal,
): AsyncGenerator<AskEvent> {
  return postSse('/ask', { question, session_id: sessionId }, credential, signal)
}

export async function getPending(
  sessionId: string, credential: Credential, signal: AbortSignal,
): Promise<PendingEvent | null> {
  const query = new URLSearchParams({ session_id: sessionId })
  const res = await fetch(API_BASE + '/ask/pending?' + query, {
    headers: authHeaders(credential), signal,
  })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
  return res.json()
}

export async function discardPending(
  sessionId: string, cardId: string, credential: Credential, signal: AbortSignal,
): Promise<void> {
  const res = await fetch(API_BASE + '/ask/discard', {
    method: 'POST',
    headers: authHeaders(credential),
    body: JSON.stringify({ session_id: sessionId, card_id: cardId }),
    signal,
  })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
}

/** 恢复澄清、查询审批或口径确认。 */
export function resumeStream(
  sessionId: string,
  cardId: string,
  value: string | { approved: boolean } | MetricDecision,
  credential: Credential,
  signal?: AbortSignal,
): AsyncGenerator<AskEvent> {
  return postSse('/ask/resume', { session_id: sessionId, card_id: cardId, value }, credential, signal)
}

/** 图表下载需要调用方凭证，先用 fetch 取回 Blob。 */
export async function fetchFileObjectUrl(
  filePath: string,
  credential: Credential,
  signal?: AbortSignal,
): Promise<string> {
  if (typeof credential !== 'string' && !/^\/charts\/[0-9a-f-]+$/.test(filePath)) {
    throw new ApiError(400, '无效的成员图表地址')
  }
  const res = await fetch(API_BASE + filePath, { headers: authHeaders(credential), signal })
  if (!res.ok) throw new ApiError(res.status, await safeText(res))
  const blob = await res.blob()
  return URL.createObjectURL(blob)
}

async function safeText(res: Response): Promise<string> {
  try {
    return await res.text()
  } catch {
    return res.statusText
  }
}
