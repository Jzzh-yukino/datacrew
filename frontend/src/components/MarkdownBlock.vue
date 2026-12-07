<script setup lang="ts">
// 安全渲染 Markdown：marked 转 HTML → DOMPurify 消毒（LLM 输出按不可信内容处理）。
import { computed } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'

const props = defineProps<{ content: string }>()
const html = computed(() =>
  DOMPurify.sanitize(marked.parse(props.content || '', { async: false }) as string),
)
</script>

<template>
  <!-- eslint-disable-next-line vue/no-v-html -->
  <div class="markdown" v-html="html" />
</template>

<style scoped>
.markdown { overflow-wrap: anywhere; }
.markdown :deep(p) { max-width: 65ch; margin: 8px 0; line-height: 1.65; }
.markdown :deep(table) { border-collapse: collapse; display: block; overflow: auto; margin: 12px 0; }
.markdown :deep(th), .markdown :deep(td) { padding: 6px 12px; border: 1px solid var(--border); text-align: left; }
.markdown :deep(th) { background: var(--panel-2); font-weight: 600; }
.markdown :deep(code) { color: var(--code-inline-text); background: var(--code-inline-bg); padding: 1px 5px; border-radius: 4px; font-size: var(--text-sm); }
.markdown :deep(pre code) { background: transparent; color: inherit; padding: 0; }
.markdown :deep(img) { max-width: 100%; height: auto; }
.markdown :deep(a) { color: var(--accent); }
</style>
