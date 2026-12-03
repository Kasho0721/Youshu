<script setup lang="ts">
import { computed } from 'vue'

import type { ChatRole } from '../api/chat'

/** 单条聊天气泡：用户右对齐 primary 气泡 / AI 左对齐卡片。 */
const props = defineProps<{
  role: ChatRole
}>()

const isUser = computed(() => props.role === 'user')
</script>

<template>
  <div class="flex w-full min-w-0" :class="isUser ? 'justify-end' : 'justify-start'">
    <div
      v-if="isUser"
      class="min-w-0 max-w-[80%] whitespace-pre-wrap break-words rounded-card rounded-tr-tag bg-primary-500 px-4 py-2.5 text-body text-white"
    >
      <slot />
    </div>
    <div v-else class="w-full min-w-0 overflow-hidden rounded-card bg-card p-4 shadow-card md:p-5">
      <slot />
    </div>
  </div>
</template>
