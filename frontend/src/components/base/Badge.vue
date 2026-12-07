<script setup lang="ts">
defineProps<{
  tone?: 'neutral' | 'accent' | 'ok' | 'warn' | 'err'
  mono?: boolean
}>()
</script>

<template>
  <span class="badge tag" :class="[tone ?? 'neutral', { mono: mono ?? false }]"><slot /></span>
</template>
