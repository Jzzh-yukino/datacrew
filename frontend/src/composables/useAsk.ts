import { computed, ref, onScopeDispose, watch } from 'vue'
import { askReducer, initialState, type AskState } from '@/services/reducer'
import {
  createAskRun, createResumeRun, subscribeRunEvents,
  discardPending, loginMember, ApiError,
  type AnalysisSelection, type MemberCredential,
} from '@/services/api'
import {
  createRunCancelTracker, recoverSessionWork, resolveSubmittedRun,
} from '@/services/askRun'
import { createRound, type Round, type Settlement } from '@/services/round'
import { getSessionId, setSessionId, onSessionChange } from '@/services/session'
import { useHealth } from '@/composables/useHealth'
import type { RunCreated, MetricDecision } from '@/types/events'

// Vue 薄接线层：轮次生命周期/健康状态都在 services/ 的纯模块里（有单测锁行为）。
// 这里只做三件事：把事件喂给 reducer、把轮次终态映射成 reducer 动作、把 SSE 接上 fetch。
//
// 重构要点（相对旧版）：
//   1. 健康探测改用全局单例 useHealth()——侧栏状态灯与提问门控同源，
//      不再一个是 setInterval 轮询、一个是状态机各跑各的；
//   2. 会话 ID 走 services/session.ts 单一事实源，侧栏显示与实际使用不会分叉；
//   3. API Key 支持运行时修改并持久化（localStorage），401/429 时改 key 即可续跑。

const INACTIVITY_MS = 30_000
const DEFAULT_API_KEY = import.meta.env.VITE_API_KEY ?? 'dev-key-001'
const LIVE_PHASES = ['running', 'clarifying', 'approving', 'confirming_metric']
const API_KEY_STORAGE = 'datacrew.apiKey'

function loadApiKey(): string {
  try {
    return localStorage.getItem(API_KEY_STORAGE) || DEFAULT_API_KEY
  } catch {
    return DEFAULT_API_KEY // 存储不可用：内存态照样跑
  }
}

export function useAsk() {
  const state = ref<AskState>({ ...initialState })
  let round: Round | null = null
  let pendingRequest: AbortController | undefined
  const running = ref(false)
  const activeRunId = ref<string | null>(null)
  const runCancel = createRunCancelTracker()
  const recoveringPending = ref(false)
  const errorMessage = ref('')
  const apiKey = ref(loadApiKey())
  const member = ref<MemberCredential | null>(null)
  const analysisSelection = ref<AnalysisSelection | null>(null)
  const credential = computed(() => member.value ?? apiKey.value)
  const sessionId = ref(getSessionId())
  // 会话被别处（侧栏）修改时同步过来：单一事实源，不各持一份
  const offSession = onSessionChange((v) => { sessionId.value = v })
  onScopeDispose(() => {
    offSession()
    pendingRequest?.abort()
    round?.cancel()
  })

  // 健康：全局单例（App 壳与 AskView 共用同一个探测实程）
  const { state: healthState, isDown: healthDown, probeNow } = useHealth()

  function setSessionIdValue(v: string) {
    setSessionId(v) // 模块内广播 → 上面的订阅会把 ref 同步过来
  }

  function setApiKey(v: string) {
    apiKey.value = v
    try {
      localStorage.setItem(API_KEY_STORAGE, v)
    } catch {
      /* 隐私模式：仅内存生效，不阻塞 */
    }
  }

  async function signIn(email: string, password: string) {
    member.value = await loginMember(email, password)
  }

  function signOut() {
    member.value = null
  }

  async function refreshPending() {
    pendingRequest?.abort()
    const request = new AbortController()
    pendingRequest = request
    recoveringPending.value = true
    try {
      const recovered = await recoverSessionWork(sessionId.value, credential.value, request.signal)
      if (request.signal.aborted) return
      if (recovered.kind === 'active') {
        state.value = askReducer(state.value, { type: 'start', question: recovered.run.question ?? '' })
        void run(recovered.run)
        return
      }
      if (recovered.kind === 'pending') {
        state.value = askReducer(state.value, { type: 'event', ev: recovered.card })
      }
    } catch (error) {
      if (!request.signal.aborted && !(error instanceof ApiError && error.status === 401)) {
        errorMessage.value = '暂时无法读取待确认事项，请刷新页面后重试。'
      }
    } finally {
      if (pendingRequest === request) {
        pendingRequest = undefined
        recoveringPending.value = false
      }
    }
  }

  watch([sessionId, credential], () => {
    reset()
    void refreshPending()
  }, { immediate: true, flush: 'sync' })

  function fail(msg: string) {
    errorMessage.value = msg
    state.value = askReducer(state.value, { type: 'event', ev: { event: 'error', message: msg } })
  }

  function onSettle(kind: Settlement) {
    if (kind === 'cancelled' && LIVE_PHASES.includes(state.value.phase)) {
      state.value = askReducer(state.value, { type: 'cancel' })
    }
    running.value = false
    activeRunId.value = null
    runCancel.clear()
    round = null
  }

  async function reloadChangedCard() {
    reset()
    errorMessage.value = '待确认事项已结束或已变更，请核对当前事项。'
    await refreshPending()
  }

  async function run(submission: Promise<RunCreated> | RunCreated): Promise<void> {
    running.value = true
    errorMessage.value = ''
    const r = newRound()
    const sourceSession = sessionId.value
    const owner = credential.value
    r.arm()
    try {
      const { runId, attached } = await resolveSubmittedRun(submission)
      if (attached && !r.settled) {
        // 订阅另一标签页已提交的问题，等待 accepted 恢复原文。
        state.value = askReducer(state.value, { type: 'start', question: '' })
      }
      if (!runCancel.bind(r, runId, owner)) return
      activeRunId.value = runId
      const events = subscribeRunEvents(runId, owner, { signal: r.signal, onPing: r.arm })
      for await (const ev of events) {
        if (r.settled) return // 已被取消/超时收口：迟到的事件不再改状态
        if (ev.event === 'error' && ev.code === 'stale_card') {
          await reloadChangedCard()
          return
        }
        state.value = askReducer(state.value, { type: 'event', ev })
        if (ev.event === 'result') {
          analysisSelection.value = ev.analysis_id
            ? { session_id: sourceSession, analysis_id: ev.analysis_id }
            : null
        }
        r.arm() // 每个事件都是"活着"的证据，重置 deadline
      }
      if (!r.settled && state.value.phase === 'running') {
        fail('连接中断：流已结束但未收到终态事件。请重试或检查后端')
      }
    } catch (e) {
      if (r.settled) return // 取消/超时路径已收口
      if (e instanceof ApiError && e.status === 409) {
        await reloadChangedCard()
        return
      }
      const msg = e instanceof ApiError ? `HTTP ${e.status}: ${e.message}` : String(e)
      fail(msg)
      r.settle('failed')
    } finally {
      if (r.settled === null) r.settle('done')
    }
  }

  function newRound(): Round {
    // 上一轮若还在（用户狂点/上一轮挂死），先静默停表取代，不弹状态
    round?.disarm()
    const r = createRound({
      inactivityMs: INACTIVITY_MS,
      onInactivity: () => fail(`连接 ${INACTIVITY_MS / 1000} 秒无新事件，已自动断开（后端无响应或连接被中断）`),
      onSettle,
    })
    round = r
    return r
  }

  function ask(question: string) {
    if (running.value || recoveringPending.value || state.value.pending) return
    analysisSelection.value = null
    state.value = askReducer(state.value, { type: 'start', question })
    return run(createAskRun(question, sessionId.value, credential.value))
  }

  function resumePending(value: string | { approved: boolean } | MetricDecision) {
    const card = state.value.pending
    if (running.value || !card) return
    state.value = askReducer(state.value, { type: 'resume' })
    return run(createResumeRun(sessionId.value, card.card_id, value, credential.value))
  }

  function answerClarification(answer: string) {
    return resumePending(answer)
  }

  function decideApproval(approved: boolean) {
    return resumePending({ approved })
  }

  function decideMetric(approved: boolean) {
    const card = state.value.pending
    if (card?.event !== 'metric_confirmation') return
    const { draft_id, version, definition_digest } = card.draft
    return resumePending({ draft_id, version, definition_digest, approved })
  }

  async function discard() {
    const card = state.value.pending
    if (running.value || !card) return
    const r = newRound()
    running.value = true
    errorMessage.value = ''
    try {
      await discardPending(sessionId.value, card.card_id, credential.value, r.signal)
      if (!r.settled) reset()
    } catch (error) {
      if (r.settled) return
      if (error instanceof ApiError && error.status === 409) {
        await reloadChangedCard()
      } else {
        errorMessage.value = '暂时无法放弃这轮问数，请重试。'
      }
    } finally {
      if (r.settled === null) r.settle('done')
    }
  }

  // 取消：同步收口（round.cancel 不等 abort 传播，tests/round.test.ts 锁死）
  function cancel() {
    runCancel.cancel(round)
    round?.cancel()
  }

  function reset() {
    // 切换会话、身份或卸载时只断开订阅。
    runCancel.clear()
    round?.cancel()
    activeRunId.value = null
    state.value = askReducer(state.value, { type: 'reset' })
    analysisSelection.value = null
    errorMessage.value = ''
    running.value = false
  }

  return {
    state, running, activeRunId, recoveringPending, errorMessage, apiKey, setApiKey,
    member, credential, signIn, signOut, analysisSelection,
    sessionId, setSessionId: setSessionIdValue,
    healthState, healthDown, probeNow,
    ask, answerClarification, decideApproval, decideMetric, discard, cancel, reset,
  }
}
