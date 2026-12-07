<script setup lang="ts">
import Spinner from './Spinner.vue'

// 设计系统·按钮：variant 决定语义色，loading 时自转并禁用。
// 存在理由：以前每个组件手写 class 与禁用条件，改一处漏三处；
// 现在按钮的语义（primary=主操作/ok=批准/err=拒绝/ghost=次要）只有这一份定义。
defineProps<{
  variant?: 'default' | 'primary' | 'ok' | 'err' | 'ghost'
  size?: 'sm' | 'md'
  loading?: boolean
  disabled?: boolean
  type?: 'button' | 'submit'
}>()
const emit = defineEmits<{ (e: 'click', ev: MouseEvent): void }>()
</script>

<template>
  <button
    class="base-btn btn"
    :class="[variant ?? 'default', size ?? 'md', 'btn-' + (variant ?? 'default'), 'btn-' + (size ?? 'md'), { loading: loading }]"
    :disabled="disabled || loading"
    :type="type ?? 'button'"
    @click="emit('click', $event)"
  >
    <Spinner v-if="loading" class="base-btn-spin" :size="14" />
    <slot />
  </button>
</template>
