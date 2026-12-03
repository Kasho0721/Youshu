<script setup lang="ts">
import { Paperclip } from 'lucide-vue-next'
import { useRouter } from 'vue-router'

import type { DataRef } from '../api/chat'

defineProps<{
  items: DataRef[]
}>()

const router = useRouter()
const amount = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

function openLedger({ date, counterparty, direction }: DataRef): void {
  void router.push({ name: 'ledger', query: { start: date, end: date, counterparty, direction } })
}
</script>

<template>
  <div class="mt-3 min-w-0 rounded-btn border border-line bg-card">
    <p class="px-2.5 py-1.5 text-caption font-medium text-ink-2">引用的账目</p>
    <ul class="divide-y divide-line border-t border-line">
      <li v-for="(item, index) in items" :key="item.ref">
        <button
          type="button"
          class="flex w-full min-w-0 items-center gap-1.5 px-2.5 py-2 text-left text-caption transition-colors hover:bg-primary-50 focus-visible:bg-primary-50 sm:gap-2"
          @click="openLedger(item)"
        >
          <span class="shrink-0 rounded bg-primary-50 px-1 font-semibold text-primary">
            {{ index + 1 }}
          </span>
          <time :datetime="item.date" class="shrink-0 tabular-nums text-ink-2">
            {{ item.date.slice(5, 10) }}
          </time>
          <span :title="item.counterparty" class="min-w-0 flex-1 truncate text-ink">
            {{ item.counterparty }}
          </span>
          <span :title="item.summary" class="hidden min-w-0 flex-1 truncate text-ink-2 sm:block">
            {{ item.summary }}
          </span>
          <span
            class="max-w-[45%] shrink-0 break-all text-right font-medium tabular-nums"
            :class="item.direction === 'income' ? 'text-success' : 'text-ink'"
          >
            ¥{{ amount.format(item.total) }}
          </span>
          <template v-if="item.has_attachment">
            <Paperclip :size="14" class="shrink-0 text-ink-2" aria-hidden="true" />
            <span class="sr-only">有附件</span>
          </template>
        </button>
      </li>
    </ul>
  </div>
</template>
