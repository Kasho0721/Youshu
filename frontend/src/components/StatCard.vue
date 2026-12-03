<script setup lang="ts">
import { TrendingDown, TrendingUp } from 'lucide-vue-next'
import type { Component } from 'vue'
import { computed } from 'vue'

import IconChip from './IconChip.vue'

type Tone = 'primary' | 'teal' | 'warn' | 'violet' | 'income' | 'expense'

const props = withDefaults(
  defineProps<{
    label: string
    amount?: string
    icon: Component
    tone?: Tone
    /** 环比文案，如 "+12.4%"；无数据时为 null，显示 "—" */
    trend?: string | null
    trendDirection?: 'up' | 'down' | null
    trendLabel?: string
  }>(),
  {
    amount: '—',
    tone: 'primary',
    trend: null,
    trendDirection: null,
    trendLabel: '较上月',
  },
)

const trendClass = computed<string>(() => {
  if (props.trendDirection === 'up') return 'text-warn'
  if (props.trendDirection === 'down') return 'text-success'
  return 'text-ink-3'
})
</script>

<template>
  <article class="flex flex-col gap-4 rounded-card bg-card p-4 shadow-card md:p-5">
    <IconChip :tone="tone">
      <component :is="icon" :size="20" :stroke-width="2" />
    </IconChip>

    <div>
      <p class="text-secondary text-ink-2">{{ label }}</p>
      <p class="mt-1 text-kpi-sm text-ink tabular-nums md:text-kpi">{{ amount }}</p>
      <p class="mt-2 flex flex-wrap items-center gap-1 text-caption text-ink-3">
        <span>{{ trendLabel }}</span>
        <template v-if="trend">
          <TrendingUp v-if="trendDirection === 'up'" :size="14" class="text-warn" />
          <TrendingDown v-else-if="trendDirection === 'down'" :size="14" class="text-success" />
          <span class="tabular-nums" :class="trendClass">{{ trend }}</span>
        </template>
        <span v-else class="text-ink-3">—</span>
      </p>
    </div>
  </article>
</template>
