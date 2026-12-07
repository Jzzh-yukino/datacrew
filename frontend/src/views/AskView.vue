<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import AskForm from '@/components/AskForm.vue'
import SessionBar from '@/components/SessionBar.vue'
import EventTimeline from '@/components/EventTimeline.vue'
import ClarificationCard from '@/components/ClarificationCard.vue'
import ApprovalCard from '@/components/ApprovalCard.vue'
import MetricConfirmationCard from '@/components/MetricConfirmationCard.vue'
import ResultCard from '@/components/ResultCard.vue'
import ReportExports from '@/components/ReportExports.vue'
import { useAsk } from '@/composables/useAsk'
import { ApiError } from '@/services/api'

const {
  state, running, recoveringPending, errorMessage, apiKey, setApiKey,
  member, credential, signIn, signOut, analysisSelection,
  sessionId, setSessionId, healthDown, healthState, probeNow,
  ask, answerClarification, decideApproval, decideMetric, discard, cancel, reset,
} = useAsk()

const settingsOpen = ref(false)
const email = ref('')
const signedInEmail = ref('')
const password = ref('')
const signingIn = ref(false)
const loginError = ref('')

async function submitLogin() {
  signingIn.value = true
  loginError.value = ''
  const targetEmail = email.value.trim()
  try {
    await signIn(targetEmail, password.value)
    signedInEmail.value = targetEmail
    settingsOpen.value = false
  } catch (error) {
    loginError.value = error instanceof ApiError && error.status === 401
      ? '邮箱或密码不正确'
      : '登录暂时不可用'
  } finally {
    password.value = ''
    signingIn.value = false
  }
}

function handleSignOut() {
  signOut()
  signedInEmail.value = ''
}

const downSeconds = ref(0)
const timer = window.setInterval(() => {
  downSeconds.value = Math.max(0, Math.round((Date.now() - healthState.since) / 1000))
}, 1000)
onUnmounted(() => window.clearInterval(timer))

const PHASE_META: Record<string, { label: string; tone: string }> = {
  idle: { label: '待命', tone: '' },
  running: { label: '分析中', tone: 'accent' },
  clarifying: { label: '等待补充说明', tone: 'warn' },
  approving: { label: '等待确认', tone: 'warn' },
  confirming_metric: { label: '等待确认指标', tone: 'warn' },
  done: { label: '已完成', tone: 'ok' },
  error: { label: '查询失败', tone: 'err' },
  cancelled: { label: '已取消', tone: '' },
}
const phaseMeta = computed(() => PHASE_META[state.value.phase] ?? { label: state.value.phase, tone: '' })
</script>

<template>
  <div class="ask-view">
    <div class="context-wrap">
      <div class="context-bar">
        <div class="context-summary">
          <span class="ctx-item">当前对话 <strong>{{ sessionId }}</strong></span>
          <span class="ctx-sep" aria-hidden="true">·</span>
          <template v-if="member">
            <span class="ctx-item">{{ signedInEmail || email || '已登录成员账号' }}</span>
            <button type="button" class="btn btn-ghost btn-sm" @click="handleSignOut">退出登录</button>
          </template>
          <span v-else class="ctx-item muted">未登录成员账号</span>
        </div>

        <div class="context-actions">
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            :disabled="running || recoveringPending || !!state.pending"
            @click="reset"
          >
            清空
          </button>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            :aria-expanded="settingsOpen"
            aria-controls="workspace-settings"
            @click="settingsOpen = !settingsOpen"
          >
            {{ settingsOpen ? '收起设置' : '账号与设置' }}
          </button>
        </div>
      </div>

      <div v-if="settingsOpen" id="workspace-settings" class="settings-drawer rise">
        <form v-if="!member" class="member-login" @submit.prevent="submitLogin">
          <label class="field">
            <span>成员邮箱</span>
            <input v-model="email" type="email" autocomplete="username" placeholder="name@company.com" required />
          </label>
          <label class="field">
            <span>密码</span>
            <input v-model="password" type="password" autocomplete="current-password" placeholder="请输入密码" required />
          </label>
          <button class="btn btn-primary btn-sm" type="submit" :disabled="signingIn">
            {{ signingIn ? '登录中…' : '登录' }}
          </button>
          <p v-if="loginError" class="login-error" role="alert">{{ loginError }}</p>
        </form>

        <SessionBar
          :session-id="sessionId"
          :api-key="apiKey"
          :running="running || recoveringPending || !!state.pending"
          :member="!!member"
          @update:session-id="setSessionId"
          @update:api-key="setApiKey"
        />
      </div>
    </div>

    <div v-if="healthDown" class="banner health-banner rise">
      <span>
        <b>数据服务暂时未连接</b>{{ healthState.status === 'probing' ? '（检查连接中）' : `（已等待 ${downSeconds}s）` }}，暂时无法提问，请稍后重试。
      </span>
      <button type="button" class="btn btn-ghost btn-sm" @click="probeNow">重试连接</button>
    </div>

    <AskForm
      :disabled="running || healthDown || recoveringPending || !!state.pending"
      :busy="running"
      @submit="ask"
    />

    <ReportExports
      v-if="member"
      :member="member"
      :selection="running ? null : analysisSelection"
    />

    <div v-if="errorMessage" class="banner error-banner rise">
      <b>提示</b><span>{{ errorMessage }}</span>
    </div>

    <template v-if="state.phase !== 'idle'">
      <div class="run-head rise">
        <span class="tag" :class="phaseMeta.tone">{{ phaseMeta.label }}</span>
        <span class="q-text">“{{ state.question }}”</span>
        <span v-if="running" class="running">
          <span class="pulse" aria-hidden="true">●</span> 分析中
          <button type="button" class="btn btn-ghost btn-sm" @click="cancel">取消</button>
        </span>
      </div>

      <EventTimeline :entries="state.timeline" />

      <ClarificationCard
        v-if="state.pending?.event === 'clarification'"
        :key="state.pending.card_id"
        :question="state.pending.question"
        :options="state.pending.options"
        @answer="answerClarification"
      />

      <ApprovalCard
        v-if="state.pending?.event === 'approval'"
        :key="state.pending.card_id"
        :reason="state.pending.reason"
        :sql="state.pending.sql"
        @decide="decideApproval"
      />

      <MetricConfirmationCard
        v-if="state.pending?.event === 'metric_confirmation'"
        :key="state.pending.card_id"
        :definition="state.pending.draft.definition"
        :disabled="running"
        @decide="decideMetric"
      />

      <div v-if="state.pending">
        <button type="button" class="btn btn-ghost btn-sm" :disabled="running || healthDown" @click="discard">
          放弃本次提问
        </button>
      </div>

      <ResultCard v-if="state.result" :result="state.result" :api-key="credential" />

      <p v-if="state.phase === 'cancelled'" class="banner cancel-banner rise">已取消本次提问。</p>

      <div v-if="state.phase === 'error' && state.error" class="card error-card rise">
        <div class="card-title error-title">查询失败</div>
        <p class="err-text">{{ state.error }}</p>
      </div>
    </template>
  </div>
</template>

<style scoped>
.ask-view { display: grid; grid-template-columns: minmax(0, 1fr); gap: 22px; }
.context-wrap {
  border-bottom: 1px solid var(--border);
  padding-bottom: 12px;
}
.context-bar {
  display: flex; align-items: center; justify-content: space-between;
  flex-wrap: wrap; gap: 8px 16px; min-height: 34px;
}
.context-summary {
  display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px;
  font-size: var(--text-sm);
}
.context-actions {
  display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px;
  font-size: var(--text-sm); margin-left: auto;
}
.ctx-item { color: var(--text-dim); overflow-wrap: anywhere; }
.ctx-item strong { color: var(--text); font-weight: 600; }
.ctx-sep { color: var(--border-strong); }
.settings-drawer {
  display: grid; gap: 16px;
  margin-top: 12px; padding: 16px 18px;
  background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius-m);
}
.member-login {
  display: flex; align-items: end; flex-wrap: wrap; gap: 12px 16px;
  padding-bottom: 16px; border-bottom: 1px solid var(--border);
}
.member-login .field { display: grid; gap: 6px; flex: 1 1 180px; min-width: 0; }
.member-login .field span { color: var(--text-dim); font-size: var(--text-sm); font-weight: 500; }
.login-error { flex: 1 1 100%; margin: 0; font-size: var(--text-sm); color: var(--err); }
.banner, .run-head { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; overflow-wrap: anywhere; }
.banner {
  font-size: var(--text-sm); border: 1px solid var(--border);
  padding: 12px 16px; border-radius: var(--radius-m); margin: 0; background: var(--panel);
}
.health-banner, .error-banner { background: var(--err-soft); border-color: var(--err-border); }
.health-banner b, .error-banner, .err-text, .error-title { color: var(--err); }
.health-banner button, .running { margin-left: auto; }
.running { display: flex; gap: 8px; align-items: center; font-size: var(--text-sm); color: var(--accent); }
.error-card { border-left: 3px solid var(--err); }
.err-text { margin: 0; }
.q-text { font-weight: 600; }
</style>
