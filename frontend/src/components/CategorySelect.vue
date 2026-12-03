<script setup lang="ts">
import { computed } from 'vue'

import type { CategoryGroup, CategorySuggestion } from '../api/invoice'

/**
 * ALGO-4：按准则科目分组的分类下拉；Qwen 建议置顶并加标记，用户点选后才生效。
 * 建议分类不会在下方重复出现，其余选项保持原顺序。
 */
const props = defineProps<{
  modelValue: string
  groups: readonly CategoryGroup[]
  suggestion?: CategorySuggestion | null
  loading?: boolean
  label?: string
  hint?: string
  selectClass?: string
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: string): void
}>()

const normalGroups = computed(() => {
  const suggested = props.suggestion?.category ?? ''
  return props.groups
    .map((group) => ({
      ...group,
      categories: group.categories.filter((category) => category !== suggested),
    }))
    .filter((group) => group.categories.length > 0)
})

function groupLabel(group: CategoryGroup): string {
  return group.businessTag
    ? `${group.subject} · ${group.businessTag}`
    : group.subject
}

function onChange(event: Event): void {
  emit('update:modelValue', (event.target as HTMLSelectElement).value)
}
</script>

<template>
  <div class="flex min-w-0 flex-col gap-1">
    <div class="flex items-center justify-between gap-2">
      <span class="text-secondary text-ink-2">{{ label || '分类' }}</span>
      <span class="text-caption text-ink-3">{{ hint || '按准则科目分组' }}</span>
    </div>
    <select
      :value="modelValue"
      :class="
        selectClass ||
        'h-10 w-full rounded-btn border border-line bg-bg px-3 text-body text-ink focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15'
      "
      :aria-label="label || '分类'"
      @change="onChange"
    >
      <optgroup v-if="suggestion" label="AI 建议">
        <option :value="suggestion.category">
          ★ 建议：{{ suggestion.category }}（{{ suggestion.subject }} · {{ suggestion.businessTag }}）
        </option>
      </optgroup>
      <optgroup v-for="group in normalGroups" :key="group.subject" :label="groupLabel(group)">
        <option v-for="category in group.categories" :key="category" :value="category">
          {{ category }}
        </option>
      </optgroup>
    </select>
    <p
      v-if="suggestion"
      class="text-caption leading-5 text-ink-3"
      aria-live="polite"
    >
      理由：{{ suggestion.reason }}
    </p>
    <p v-else-if="loading" class="text-caption leading-5 text-ink-3" aria-live="polite">
      正在建议科目…
    </p>
  </div>
</template>
