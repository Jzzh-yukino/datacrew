<script setup lang="ts">
import { computed } from 'vue'
import EmptyState from './base/EmptyState.vue'

const props = defineProps<{
  columns: string[] | null
  rows: unknown[][] | null
}>()

const MAX_ROWS = 50
const shownRows = computed(() => (props.rows ?? []).slice(0, MAX_ROWS))

function cell(v: unknown): string {
  if (v === null || v === undefined) return '—'
  if (typeof v === 'object') return JSON.stringify(v)
  return String(v)
}
function isNumeric(v: unknown): boolean {
  return typeof v === 'number' || (typeof v === 'string' && v !== '' && !Number.isNaN(Number(v)))
}
</script>

<template>
  <div v-if="columns && columns.length > 0 && shownRows.length > 0" class="table-wrap">
    <table>
      <thead>
        <tr>
          <th class="rownum">#</th>
          <th v-for="c in columns" :key="c">{{ c }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, i) in shownRows" :key="i">
          <td class="rownum">{{ i + 1 }}</td>
          <td v-for="(v, j) in row" :key="j" :class="{ num: isNumeric(v) }">{{ cell(v) }}</td>
        </tr>
      </tbody>
    </table>
    <p v-if="rows && rows.length > MAX_ROWS" class="faint trunc-note">
      仅展示前 {{ MAX_ROWS }} 条，共 {{ rows.length }} 条
    </p>
  </div>
  <EmptyState
    v-else
    icon="▤"
    title="暂无符合条件的数据"
    description="没有查到符合条件的数据，可以试着调整时间范围或换一种问法。"
  />
</template>

<style scoped>
.table-wrap { overflow: auto; max-height: 360px; border: 1px solid var(--border); border-radius: var(--radius-s); }
table { border-collapse: separate; border-spacing: 0; width: 100%; font-size: var(--text-sm); font-variant-numeric: tabular-nums; }
th, td { border-bottom: 1px solid var(--border); padding: 9px 12px; white-space: nowrap; text-align: left; }
th { background: var(--panel-2); position: sticky; top: 0; color: var(--text-dim); font-weight: 600; }
tbody tr:hover { background: var(--panel-2); }
.num, .rownum { text-align: right; font-variant-numeric: tabular-nums; }
.rownum { color: var(--text-faint); width: 1%; }
.trunc-note { padding: 8px 12px; margin: 0; font-size: var(--text-sm); }
</style>
