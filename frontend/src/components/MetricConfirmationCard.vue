<script setup lang="ts">
import type { MetricDraft } from '@/types/events'
import BaseButton from './base/BaseButton.vue'

defineProps<{ definition: MetricDraft['definition']; disabled: boolean }>()
const emit = defineEmits<{ (e: 'decide', approved: boolean): void }>()
</script>

<template>
  <section class="interrupt metric-confirmation rise" aria-labelledby="metric-draft-name">
    <header class="head"><strong>请确认指标定义</strong></header>
    <h2 id="metric-draft-name" class="card-title">{{ definition.name }}</h2>
    <dl>
      <dt>统计对象</dt><dd>{{ definition.population }}</dd>
      <dt>计算公式</dt><dd>{{ definition.formula }}</dd>
      <dt>筛选条件</dt><dd>{{ definition.filters.join('、') || '无' }}</dd>
      <dt>时间口径</dt><dd>{{ definition.time_basis }}</dd>
      <dt>单位</dt><dd>{{ definition.unit }}</dd>
    </dl>
    <p>确认后，本次对话中的后续追问将沿用这个口径。</p>
    <div class="actions">
      <BaseButton variant="primary" :disabled="disabled" @click="emit('decide', true)">确认并查询</BaseButton>
      <BaseButton variant="ghost" :disabled="disabled" @click="emit('decide', false)">拒绝</BaseButton>
    </div>
  </section>
</template>

<style scoped>
dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); margin: 12px 0; }
dt, dd { margin: 0; padding: 8px 12px; border-bottom: 1px solid var(--border); font-size: var(--text-sm); }
dt { background: var(--panel-2); color: var(--text-dim); font-weight: 500; }
p { color: var(--text-dim); font-size: var(--text-sm); margin: 0 0 14px; }
.actions { display: flex; flex-wrap: wrap; gap: 10px; }
</style>
