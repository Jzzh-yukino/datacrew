<script setup lang="ts">
// 设计系统·卡片：统一的面板容器。title 走命名 slot（带左侧色条），
// 也可以整个自定义头部。padding 密度可调（dense）。
defineProps<{ title?: string; tone?: 'default' | 'ok' | 'warn' | 'err' | 'accent'; dense?: boolean }>()
</script>

<template>
  <section class="base-card card" :class="[tone ?? 'default', { dense: dense }]">
    <header v-if="title || $slots.actions" class="base-card-head">
      <div class="base-card-title">
        <span v-if="tone && tone !== 'default'" class="title-bar" aria-hidden="true" />
        <slot name="title">{{ title }}</slot>
      </div>
      <div v-if="$slots.actions" class="base-card-actions"><slot name="actions" /></div>
    </header>
    <slot />
  </section>
</template>

<style scoped>
.base-card.dense { padding: 12px 16px; }
.base-card.ok { border-left: 3px solid var(--ok); }
.base-card.warn { border-left: 3px solid var(--warn); }
.base-card.err { border-left: 3px solid var(--err); }
.base-card.accent { border-left: 3px solid var(--accent); }
.base-card-head, .base-card-title, .base-card-actions { display: flex; align-items: center; gap: 8px; }
.base-card-head { justify-content: space-between; margin-bottom: 12px; }
.base-card-title { font-size: var(--text-heading); font-weight: 600; }
</style>
