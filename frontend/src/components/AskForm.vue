<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import BaseButton from './base/BaseButton.vue'

const props = defineProps<{ disabled: boolean; busy?: boolean }>()
const emit = defineEmits<{ (e: 'submit', v: string): void }>()
const question = ref('')
const ta = ref<HTMLTextAreaElement | null>(null)

const EXAMPLES = [
  '上个月各渠道实付销售额是多少',
  '销售额是多少',
  '流量日志表一共有多少行记录',
]

async function autosize() {
  await nextTick()
  const el = ta.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 120) + 'px'
}
watch(question, autosize)

function submit() {
  const q = question.value.trim()
  if (q && !props.disabled) emit('submit', q)
}
</script>

<template>
  <div class="ask-form">
    <div class="cmd">
      <svg class="ask-icon" width="18" height="18" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" aria-hidden="true">
        <circle cx="9" cy="9" r="6" />
        <path d="m13.5 13.5 3.5 3.5" stroke-linecap="round" />
      </svg>
      <textarea
        id="ask-question"
        ref="ta"
        v-model="question"
        aria-label="输入你想了解的数据问题"
        rows="1"
        placeholder="输入你想了解的数据问题，例如：上个月各渠道实付销售额是多少"
        @keydown.enter.exact.prevent="submit"
      />
      <BaseButton variant="primary" :disabled="disabled || !question.trim()" :loading="busy" @click="submit">
        <svg v-if="!busy" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M3 8h10m-5-5 5 5-5 5" /></svg>
        {{ busy ? '分析中' : '提问' }}
      </BaseButton>
    </div>

    <div class="ask-foot">
      <div class="examples">
        <span class="examples-label">试试这样问</span>
        <button
          v-for="q in EXAMPLES"
          :key="q"
          type="button"
          class="example-link"
          :disabled="disabled"
          @click="question = q"
        >
          {{ q }}
        </button>
      </div>
      <span class="faint enter-hint"><kbd class="kbd">Enter</kbd> 发送 · <kbd class="kbd">Shift+Enter</kbd> 换行</span>
    </div>
  </div>
</template>

<style scoped>
.ask-form { display: grid; gap: 14px; }
.cmd {
  display: flex; gap: 14px; align-items: center;
  padding: 14px 16px 14px 18px;
  background: var(--panel);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-l);
  box-shadow: var(--shadow);
  transition: border-color var(--motion), box-shadow var(--motion);
}
.cmd:focus-within {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft), var(--shadow);
}
.ask-icon { flex: none; color: var(--text-faint); }
.cmd textarea {
  flex: 1; min-height: 44px; max-height: 120px; resize: none;
  padding: 9px 0; background: transparent; border: 0;
  font-size: var(--text-body); line-height: 1.65;
}
.cmd textarea:focus-visible { outline: none; }
.cmd :deep(button) { min-height: 40px; padding-inline: 18px; flex: none; }
.cmd :deep(.btn-primary:disabled) { color: var(--panel); background: var(--accent-hover); border-color: var(--accent-hover); opacity: .72; }
.ask-foot {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 10px 16px; padding-inline: 2px;
}
.examples { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: var(--text-sm); }
.examples-label { color: var(--text-faint); margin-right: 2px; }
.example-link {
  max-width: 100%; padding: 5px 12px; text-align: left;
  font-size: var(--text-sm); line-height: 1.45;
  color: var(--text-dim); background: var(--panel); border: 1px solid var(--border);
  border-radius: var(--radius-s);
  transition: border-color var(--motion), background-color var(--motion), color var(--motion);
}
.example-link:hover:enabled {
  border-color: var(--accent-border); background: var(--accent-soft); color: var(--accent);
}
.enter-hint { font-size: var(--text-sm); line-height: 1.5; white-space: nowrap; }
@media (max-width: 640px) {
  .cmd { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 8px 10px; padding: 12px 14px; }
  .ask-icon { align-self: start; margin-top: 10px; }
  .cmd textarea { grid-column: 2; min-height: 60px; padding: 6px 0; }
  .cmd :deep(button) { grid-column: 1 / -1; justify-self: end; }
  .enter-hint { display: none; }
}
</style>
