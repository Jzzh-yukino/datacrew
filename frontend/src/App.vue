<script setup lang="ts">
import { computed } from 'vue'
import { useHealth } from '@/composables/useHealth'
import { getSessionId } from '@/services/session'

const { state: health, probeNow } = useHealth()
const sessionId = computed(() => getSessionId())

const HEALTH_TEXT: Record<string, string> = {
  probing: '检查连接中',
  ok: '服务已连接',
  unreachable: '服务未连接',
}
</script>

<template>
  <div class="app-shell">
    <aside class="sidebar">
      <div class="brand">
        <div class="logo">
          <svg viewBox="0 0 32 32" width="28" height="28" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
            <path d="m4 10 12-6 12 6-12 6zM4 16l12 6 12-6M4 22l12 6 12-6" />
            <path d="m11 7 12 6" />
          </svg>
        </div>
        <div class="brand-text">
          <h1>DataCrew</h1>
          <p>智能问数</p>
        </div>
      </div>

      <div class="side-block">
        <div class="side-label">服务状态</div>
        <button type="button" class="health" :class="health.status" title="点击重新检查连接" @click="probeNow">
          <span class="dot" />
          <span>{{ HEALTH_TEXT[health.status] ?? health.status }}</span>
        </button>
        <p v-if="health.status === 'unreachable'" class="side-hint">
          暂时无法连接到数据服务，请稍后重试。
        </p>
      </div>

      <div class="side-block">
        <div class="side-label">当前对话</div>
        <div class="session-chip">{{ sessionId }}</div>
        <p class="side-hint">保留同一对话编号可继续追问。</p>
      </div>

      <div class="side-block side-tips">
        <div class="side-label">使用提示</div>
        <ul class="tips-list">
          <li>说明时间范围与指标名称，结果更贴合需求</li>
          <li>遇到统计口径不明确时，可按提示选择或补充</li>
          <li>查询完成后可切换查看明细数据与趋势图表</li>
        </ul>
      </div>
    </aside>

    <main class="workspace">
      <header class="ws-header">
        <h2>问数工作台</h2>
        <p class="sub">直接提问，快速获取数据与分析结论。</p>
      </header>
      <router-view />
    </main>
  </div>
</template>

<style scoped>
.app-shell { display: grid; grid-template-columns: 256px minmax(0, 1fr); min-height: 100dvh; }
.sidebar {
  position: sticky; top: 0; max-height: 100dvh; min-height: 100dvh; overflow-y: auto;
  padding: 28px 20px 32px; display: flex; flex-direction: column; gap: 24px;
  background: var(--sidebar-bg); border-right: 1px solid var(--border);
}
.brand { display: flex; align-items: center; gap: 12px; padding-bottom: 22px; border-bottom: 1px solid var(--border-strong); }
.logo { display: grid; place-items: center; width: 42px; height: 42px; flex: none; border-radius: var(--radius-m); background: var(--accent); color: var(--panel); }
.brand-text { min-width: 0; }
.brand h1, .ws-header h2 { font-size: var(--text-display); letter-spacing: -0.025em; line-height: 1.25; margin: 0; }
.brand-text p, .side-hint { font-size: var(--text-sm); line-height: 1.55; color: var(--text-faint); margin: 0; }
.side-block { display: grid; gap: 8px; min-width: 0; }
.side-label { font-size: var(--text-sm); font-weight: 600; color: var(--text); }
.health {
  justify-self: start; display: inline-flex; gap: 9px; align-items: center;
  color: var(--text-dim); border: 0; background: transparent; padding: 2px 0; font-size: var(--text-sm);
  transition: color var(--motion);
}
.health:hover { color: var(--text); }
.dot { width: 8px; height: 8px; flex: none; border-radius: 50%; }
.health.ok .dot { background: var(--ok); box-shadow: 0 0 0 3px var(--ok-soft); }
.health.probing .dot { background: var(--text-faint); animation: pulse 1.6s ease-in-out infinite; }
.health.unreachable .dot { background: var(--err); box-shadow: 0 0 0 3px var(--err-soft); animation: pulse 1.6s ease-in-out infinite; }
.session-chip {
  border-left: 2px solid var(--border-strong); padding-left: 10px;
  overflow-wrap: anywhere; font-size: var(--text-sm); font-weight: 500; color: var(--text-dim);
}
.side-tips { margin-top: auto; padding-top: 18px; border-top: 1px solid var(--border); }
.tips-list {
  margin: 0; padding-left: 16px; display: grid; gap: 8px;
  font-size: var(--text-sm); line-height: 1.55; color: var(--text-faint);
}
.workspace { min-width: 0; width: 100%; max-width: 960px; margin-inline: auto; padding: 36px clamp(20px, 3.5vw, 48px) 64px; }
.ws-header { margin-bottom: 24px; }
.sub { margin: 6px 0 0; color: var(--text-dim); }
@media (max-width: 920px) {
  .app-shell { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto minmax(0, 1fr); }
  .sidebar {
    position: static; max-height: none; min-height: 0; overflow: visible;
    flex-direction: row; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px 16px; padding: 14px 16px; border-right: 0; border-bottom: 1px solid var(--border);
  }
  .brand { border-bottom: 0; padding-bottom: 0; }
  .sidebar .side-label, .sidebar .side-hint, .sidebar .side-block:nth-child(n+3) { display: none; }
  .workspace { padding: 20px 16px 48px; }
  .ws-header { margin-bottom: 18px; }
}
</style>
