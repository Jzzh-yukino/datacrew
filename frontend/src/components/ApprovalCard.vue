<script setup lang="ts">
import { ref } from 'vue'
import BaseButton from './base/BaseButton.vue'

defineProps<{ reason: string; sql: string }>()
const emit = defineEmits<{ (e: 'decide', v: boolean): void }>()
const showSql = ref(true)
</script>

<template>
  <div class="interrupt approval rise">
    <div class="head">
      <strong>数据范围较大，请确认是否继续</strong>
      <BaseButton variant="ghost" size="sm" @click="showSql = !showSql">
        {{ showSql ? '收起查询详情' : '查看查询详情' }}
      </BaseButton>
    </div>
    <p class="reason">{{ reason }}</p>
    <pre v-if="showSql">{{ sql }}</pre>
    <div class="actions">
      <BaseButton variant="primary" @click="emit('decide', true)">确认并继续</BaseButton>
      <BaseButton variant="ghost" @click="emit('decide', false)">取消本次查询</BaseButton>
      <span class="note">确认后最多展示前 1000 条数据，保障加载流畅。</span>
    </div>
  </div>
</template>

<style scoped>
.reason { margin: 0 0 12px; }
.actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 14px; }
.note { color: var(--text-faint); font-size: var(--text-sm); }
</style>
