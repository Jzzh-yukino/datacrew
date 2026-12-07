<script setup lang="ts">
import { computed } from 'vue'
import { buildTimelineRows, formatLatency, totalLatency } from '@/services/timeline'
import type { TimelineEntry } from '@/services/reducer'

const props = defineProps<{ entries: TimelineEntry[] }>()
const rows = computed(() => buildTimelineRows(props.entries))
const total = computed(() => totalLatency(rows.value))
</script>

<template>
  <div v-if="rows.length > 0" class="timeline">
    <div class="tl-head">
      <span class="tl-title">处理进度</span>
      <span class="tl-meta">共 {{ rows.length }} 步 · 耗时 {{ formatLatency(total) }}</span>
    </div>
    <ol class="tl-list">
      <li v-for="row in rows" :key="row.key" class="tl-row">
        <span class="tl-dot" :class="[row.tone, { retry: row.attempt > 1 }]" aria-hidden="true" />
        <div class="tl-body">
          <div class="tl-line">
            <span class="tl-label">{{ row.label }}</span>
            <span v-if="row.attempt > 1" class="tl-retry" :title="'第 ' + row.attempt + ' 次尝试（已自动调整后重试）'">
              ×{{ row.attempt }}
            </span>
            <span class="tl-latency">{{ formatLatency(row.latency_ms) }}</span>
          </div>
          <div v-if="row.detail.length > 0" class="tl-detail">
            <span v-for="[k, v] in row.detail" :key="k" class="tl-chip">
              <b>{{ k }}</b>{{ v }}
            </span>
          </div>
        </div>
      </li>
    </ol>
  </div>
</template>

<style scoped>
.timeline { background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius-l); padding: 18px 20px; box-shadow: var(--shadow-sm); }
.tl-head, .tl-line { display: flex; gap: 8px; flex-wrap: wrap; align-items: baseline; }
.tl-head { justify-content: space-between; padding-bottom: 12px; border-bottom: 1px solid var(--border); }
.tl-title { font-size: var(--text-heading); font-weight: 600; }
.tl-meta, .tl-latency { color: var(--text-faint); font-size: var(--text-sm); font-variant-numeric: tabular-nums; }
.tl-list { list-style: none; margin: 8px 0 0; padding: 0; }
.tl-row { display: flex; gap: 12px; position: relative; padding: 8px 0; }
.tl-row:not(:last-child)::before { content: ''; position: absolute; left: 3px; top: 18px; bottom: -18px; width: 1px; background: var(--border-strong); }
.tl-dot { position: relative; width: 7px; height: 7px; border-radius: 50%; flex: none; margin-top: 9px; background: var(--accent); }
.tl-dot.ok { background: var(--ok); }
.tl-dot.warn, .tl-dot.retry { background: var(--warn); }
.tl-body { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.tl-label { font-weight: 500; }
.tl-latency { margin-left: auto; }
.tl-retry, .tl-chip { padding: 1px 8px; border-radius: var(--radius-s); font-size: var(--text-sm); line-height: 1.5; font-variant-numeric: tabular-nums; }
.tl-retry { color: var(--warn); background: var(--warn-soft); border: 1px solid var(--warn-border); font-weight: 600; }
.tl-detail { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.tl-chip { max-width: 100%; color: var(--text-dim); background: var(--panel-2); border: 1px solid var(--border); }
.tl-chip b { margin-right: 6px; font-weight: 600; color: var(--text); }
</style>
