<script setup lang="ts">
// 设计系统·空态：图标 + 标题 + 描述 + 操作位。空状态是产品的一部分，
// 不是"没数据"三个字——每个空态都要告诉用户下一步做什么。
defineProps<{ icon?: string; title: string; description?: string }>()
</script>

<template>
  <div class="empty-state">
    <div v-if="icon" class="empty-icon" aria-hidden="true">{{ icon }}</div>
    <p class="empty-title">{{ title }}</p>
    <p v-if="description" class="empty-desc">{{ description }}</p>
    <div v-if="$slots.default" class="empty-actions"><slot /></div>
  </div>
</template>

<style scoped>
.empty-state { display: grid; justify-items: center; gap: 6px; padding: 28px 18px; background: var(--panel-2); border-radius: var(--radius-m); text-align: center; }
.empty-icon { color: var(--accent); }
.empty-title { margin: 0; font-size: var(--text-heading); font-weight: 600; }
.empty-desc { margin: 0; max-width: 44ch; font-size: var(--text-sm); color: var(--text-faint); }
.empty-actions { margin-top: 8px; }
</style>
