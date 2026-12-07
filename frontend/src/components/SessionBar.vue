<script setup lang="ts">
defineProps<{
  sessionId: string
  apiKey: string
  running: boolean
  member?: boolean
}>()
const emit = defineEmits<{
  (e: 'update:sessionId', v: string): void
  (e: 'update:apiKey', v: string): void
}>()
</script>

<template>
  <div class="session-bar">
    <label class="field">
      <span>对话编号</span>
      <input
        :value="sessionId"
        :disabled="running"
        placeholder="例如 demo-001"
        @change="emit('update:sessionId', ($event.target as HTMLInputElement).value)"
      />
    </label>
    <label v-if="!member" class="field">
      <span>访问密钥</span>
      <input
        :value="apiKey"
        :disabled="running"
        type="password"
        placeholder="请输入访问密钥"
        @change="emit('update:apiKey', ($event.target as HTMLInputElement).value)"
      />
    </label>
  </div>
</template>

<style scoped>
.session-bar { display: flex; gap: 12px 16px; align-items: end; flex-wrap: wrap; }
.field { min-width: 0; display: grid; gap: 6px; flex: 1 1 180px; }
.field span { color: var(--text-dim); font-size: var(--text-sm); font-weight: 500; }
</style>
