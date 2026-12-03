<script setup lang="ts">
import { FileText } from 'lucide-vue-next'

/**
 * 政策依据卡片：同一政策（doc_id）合并成一个框，框内用小字号列出命中的 section，
 * 点击打开政策原文抽屉。分组与折叠由 ChatView 负责。
 */
defineProps<{
  title: string
  /** 该政策命中的小节标题（按 citation 顺序去重） */
  sections: string[]
}>()

const emit = defineEmits<{
  (event: 'open'): void
}>()
</script>

<template>
  <button
    type="button"
    class="w-full rounded-btn border-l-[3px] border-primary bg-primary-50 px-3 py-2.5 text-left transition-colors hover:bg-primary/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40"
    @click="emit('open')"
  >
    <span class="flex items-center justify-between gap-2">
      <span class="flex items-center gap-1.5 text-caption font-medium text-primary">
        <FileText :size="14" aria-hidden="true" />
        政策依据
      </span>
      <span class="shrink-0 whitespace-nowrap text-caption text-primary">查看政策原文 &gt;</span>
    </span>
    <span class="mt-1 block text-secondary font-medium leading-5 text-ink">{{ title }}</span>
    <span v-if="sections.length > 0" class="mt-0.5 block text-caption leading-5 text-ink-2">
      {{ sections.join(' · ') }}
    </span>
  </button>
</template>
