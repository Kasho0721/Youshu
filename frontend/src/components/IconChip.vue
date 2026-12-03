<script setup lang="ts">
import { computed } from 'vue'

type Tone = 'primary' | 'teal' | 'warn' | 'violet' | 'income' | 'expense'

const props = withDefaults(
  defineProps<{
    tone?: Tone
    size?: 'sm' | 'md'
  }>(),
  { tone: 'primary', size: 'md' },
)

const toneClass = computed<string>(() => {
  const map: Record<Tone, string> = {
    primary: 'bg-primary-50 text-primary',
    teal: 'bg-teal-50 text-teal',
    warn: 'bg-warn-50 text-warn',
    violet: 'bg-violet-50 text-violet',
    income: 'bg-income-50 text-income',
    expense: 'bg-expense-50 text-expense',
  }
  return map[props.tone]
})

const sizeClass = computed<string>(() => (props.size === 'sm' ? 'h-9 w-9' : 'h-11 w-11'))
</script>

<template>
  <span
    class="inline-flex shrink-0 items-center justify-center rounded-full"
    :class="[toneClass, sizeClass]"
  >
    <slot />
  </span>
</template>
