import {
  ApiError,
  cancelAskRun,
  getActiveRun,
  getPending,
  type Credential,
} from '@/services/api'
import type { Round } from '@/services/round'
import type { ActiveRun, PendingEvent, RunCreated } from '@/types/events'

export type SessionRecovery =
  | { kind: 'active'; run: ActiveRun }
  | { kind: 'pending'; card: PendingEvent }
  | { kind: 'none' }

export interface ResolvedRun {
  runId: string
  attached: boolean
}

export interface RunCancelTracker {
  bind(round: Round, runId: string, owner: Credential): boolean
  cancel(round: Round | null): void
  clear(): void
}

/** 恢复当前会话未完成的工作：优先续看活跃 Run，其次恢复待确认卡片。 */
export async function recoverSessionWork(
  sessionId: string,
  credential: Credential,
  signal: AbortSignal,
): Promise<SessionRecovery> {
  const active = await getActiveRun(sessionId, credential, signal)
  if (signal.aborted) return { kind: 'none' }
  if (active) return { kind: 'active', run: active }
  const card = await getPending(sessionId, credential, signal)
  if (signal.aborted || !card) return { kind: 'none' }
  return { kind: 'pending', card }
}

/** 解析提交结果；若同会话已有活跃 Run（409），自动转为附着订阅该 Run。 */
export async function resolveSubmittedRun(
  submission: Promise<RunCreated> | RunCreated,
): Promise<ResolvedRun> {
  try {
    const created = await submission
    return { runId: created.run_id, attached: false }
  } catch (error) {
    if (error instanceof ApiError && error.status === 409 && error.active_run_id) {
      return { runId: error.active_run_id, attached: true }
    }
    throw error
  }
}

/** 协调客户端取消与后端 Run 生命周期：处理创建响应到达前的提前取消竞态。 */
export function createRunCancelTracker(): RunCancelTracker {
  const cancelledBeforeCreation = new WeakSet<Round>()
  let active: { round: Round; runId: string; owner: Credential } | null = null

  return {
    bind(round: Round, runId: string, owner: Credential): boolean {
      if (round.settled) {
        if (cancelledBeforeCreation.has(round)) {
          void cancelAskRun(runId, owner).catch(() => undefined)
        }
        return false
      }
      active = { round, runId, owner }
      return true
    },

    cancel(round: Round | null): void {
      if (active && (!round || active.round === round)) {
        const { runId, owner } = active
        active = null
        void cancelAskRun(runId, owner).catch(() => undefined)
        return
      }
      if (round) cancelledBeforeCreation.add(round)
    },

    clear(): void {
      active = null
    },
  }
}
