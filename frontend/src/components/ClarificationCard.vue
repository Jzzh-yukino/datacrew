<script setup lang="ts">
import { ref } from 'vue'
import BaseButton from './base/BaseButton.vue'

defineProps<{ question: string; options: string[] }>()
const emit = defineEmits<{ (e: 'answer', v: string): void }>()
const custom = ref('')

function submit(text: string) {
  const t = text.trim()
  if (t) {
    emit('answer', t)
    custom.value = ''
  }
}
</script>

<template>
  <div class="interrupt clarify rise">
    <div class="head">
      <strong>请确认统计口径</strong>
      <span class="interrupt-note">选择一项或补充你的统计方式</span>
    </div>
    <p class="q">{{ question }}</p>
    <div v-if="options.length > 0" class="options">
      <button v-for="o in options" :key="o" type="button" class="btn" @click="submit(o)">{{ o }}</button>
    </div>
    <div class="custom">
      <input
        v-model="custom"
        aria-label="补充你的统计方式"
        placeholder="或直接输入你的想法…"
        @keyup.enter="submit(custom)"
      />
      <BaseButton variant="primary" :disabled="!custom.trim()" @click="submit(custom)">确认并继续</BaseButton>
    </div>
  </div>
</template>

<style scoped>
.interrupt-note { color: var(--text-dim); font-size: var(--text-sm); }
.q { margin: 0 0 14px; font-size: var(--text-heading); font-weight: 600; }
.options, .custom { display: flex; flex-wrap: wrap; gap: 8px; }
.options { margin-bottom: 12px; }
.options button { max-width: 100%; white-space: normal; overflow-wrap: anywhere; }
.custom input { flex: 1 1 180px; }
</style>
