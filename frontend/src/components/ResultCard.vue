<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Badge from './base/Badge.vue'
import ChartImage from './ChartImage.vue'
import RowTable from './RowTable.vue'
import MarkdownBlock from './MarkdownBlock.vue'
import type { ResultEvent } from '@/types/events'
import type { Credential } from '@/services/api'
import { buildVerificationView } from '@/services/verification'

const props = defineProps<{ result: ResultEvent; apiKey: Credential }>()
const active = ref('conclusion')
const verification = computed(() =>
  props.result.refusal ? null : buildVerificationView(props.result.verification),
)

watch(() => props.result, () => {
  active.value = 'conclusion'
})

const tabs = computed(() => {
  const t = [{ id: 'conclusion', label: '结论' }]
  if (props.result.sql) t.push({ id: 'sql', label: '查询明细' })
  if (props.result.columns && props.result.columns.length > 0) t.push({ id: 'data', label: '数据表' })
  if (props.result.chart_url) t.push({ id: 'chart', label: '图表' })
  return t
})

const copied = ref(false)
async function copySql() {
  if (!props.result.sql) return
  try {
    await navigator.clipboard.writeText(props.result.sql)
    copied.value = true
    setTimeout(() => { copied.value = false }, 1500)
  } catch {
    /* 剪贴板不可用时静默处理 */
  }
}
</script>

<template>
  <div class="result rise">
    <div class="result-head">
      <div class="result-badges">
        <Badge v-if="result.refusal" tone="warn">未执行查询</Badge>
        <Badge v-else tone="ok">✓ 查询完成</Badge>
        <Badge
          v-if="verification"
          :tone="verification.badgeTone"
          class="verification-badge"
          :title="verification.consistencyLabel"
        >{{ verification.badgeLabel }}</Badge>
      </div>
      <div class="stats">
        <span v-if="result.row_count != null" class="stat"><b>{{ result.row_count }}</b> 条数据</span>
        <span v-if="result.row_limit_reached" class="stat warn">已达到展示上限</span>
        <span v-if="result.retry_count" class="stat warn">已自动修正 <b>{{ result.retry_count }}</b> 次</span>
      </div>
    </div>

    <div class="card result-card">
      <div class="tabs" role="tablist" aria-label="结果视图">
        <button
          v-for="t in tabs" :key="t.id"
          type="button"
          class="tab" :class="{ active: active === t.id }"
          role="tab" :aria-selected="active === t.id"
          @click="active = t.id"
        >{{ t.label }}</button>
      </div>

      <div v-if="active === 'conclusion'" class="tab-pane">
        <div v-if="verification?.warning" class="verification-warning" role="alert">
          <strong class="verification-warning-title">核验提醒</strong>
          <p class="verification-warning-text">{{ verification.warning }}</p>
        </div>
        <MarkdownBlock :content="result.summary" />
      </div>

      <div v-if="active === 'sql'" class="tab-pane">
        <div class="pane-head">
          <span class="faint">本次查询所使用的取数语句</span>
          <button type="button" class="btn btn-ghost btn-sm" @click="copySql">{{ copied ? '已复制 ✓' : '复制' }}</button>
        </div>
        <pre>{{ result.sql }}</pre>
      </div>

      <div
        v-if="verification?.sqlExplanation && (active === 'conclusion' || active === 'sql')"
        class="verification-note"
        :class="{ 'verification-note-sql': active === 'sql' }"
      >
        <span class="verification-note-label">核验口径</span>
        <p class="verification-note-text">{{ verification.sqlExplanation }}</p>
      </div>

      <div v-if="active === 'data'" class="tab-pane">
        <RowTable :columns="result.columns" :rows="result.rows" />
      </div>

      <div v-if="active === 'chart'" class="tab-pane">
        <ChartImage :url="result.chart_url" :api-key="apiKey" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.result { min-width: 0; }
.result-head, .stats, .pane-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 14px; }
.result-head, .pane-head { justify-content: space-between; }
.result-head { margin-bottom: 10px; }
.result-badges { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.verification-warning {
  margin-bottom: 14px; padding: 10px 14px;
  background: var(--warn-soft); border: 1px solid var(--warn-border);
  border-left: 3px solid var(--warn); border-radius: var(--radius-m);
  color: var(--warn); font-size: var(--text-sm); line-height: 1.55;
}
.verification-warning-title { display: block; font-weight: 600; margin-bottom: 2px; }
.verification-warning-text { margin: 0; color: var(--text); }
.verification-note {
  display: flex; align-items: baseline; gap: 10px;
  margin: 0 20px 18px; padding: 10px 14px;
  background: var(--panel-2); border: 1px solid var(--border);
  border-radius: var(--radius-m); font-size: var(--text-sm); line-height: 1.6;
}
.verification-note-label {
  flex: none; font-weight: 600; color: var(--text-dim);
  padding: 1px 8px; border-radius: var(--radius-s);
  background: var(--card); border: 1px solid var(--border);
}
.verification-note-text { margin: 0; color: var(--text-dim); overflow-wrap: anywhere; }
.stat, .pane-head { font-size: var(--text-sm); color: var(--text-dim); font-variant-numeric: tabular-nums; }
.stat b { color: var(--text); font-weight: 600; }
.stat.warn, .stat.warn b { color: var(--warn); }
.result-card { padding: 0; }
.tabs { display: flex; gap: 4px; padding: 0 12px; border-bottom: 1px solid var(--border); overflow-x: auto; }
.tab {
  white-space: nowrap; font-weight: 600; font-size: var(--text-sm); color: var(--text-dim);
  background: transparent; border: 0; border-bottom: 2px solid transparent;
  padding: 12px clamp(8px, 2vw, 18px);
  transition: color var(--motion), border-color var(--motion);
}
.tab:hover, .tab.active { color: var(--accent); }
.tab.active { border-bottom-color: var(--accent); }
.tab-pane { padding: 18px 20px; }
</style>
