<script setup lang="ts">
import { CircleAlert, FileText, X } from 'lucide-vue-next'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { getKnowledgeDoc } from '../api/chat'
import type { KnowledgeDoc } from '../api/chat'
import { getErrorMessage } from '../api/http'
import StreamText from './StreamText.vue'

/**
 * 政策原文抽屉：docId 非空时打开，右侧滑入（移动端占满宽度）。
 * 展示标题 / 来源 / 有效期 / 各个 ## 小节；支持遮罩与 Esc 关闭。
 */
const props = defineProps<{
  docId: string | null
}>()

const emit = defineEmits<{
  (event: 'close'): void
}>()

const open = computed(() => props.docId !== null)
const doc = ref<KnowledgeDoc | null>(null)
const loading = ref(false)
const error = ref('')
const closeButton = ref<HTMLButtonElement | null>(null)
const docCache = new Map<string, KnowledgeDoc>()
let requestSeq = 0

const validity = computed(() => {
  if (!doc.value) return ''
  const start = doc.value.effective || '—'
  const end = doc.value.expires || '长期有效'
  return `${start} 至 ${end}`
})

async function load(docId: string): Promise<void> {
  const seq = ++requestSeq
  const cached = docCache.get(docId)
  if (cached) {
    doc.value = cached
    loading.value = false
    error.value = ''
    return
  }
  loading.value = true
  error.value = ''
  doc.value = null
  try {
    const result = await getKnowledgeDoc(docId)
    if (seq !== requestSeq) return
    docCache.set(docId, result)
    doc.value = result
  } catch (cause) {
    if (seq !== requestSeq) return
    error.value = getErrorMessage(cause, '政策原文加载失败，请稍后重试')
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function close(): void {
  emit('close')
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && open.value) close()
}

watch(
  () => props.docId,
  (docId) => {
    if (!docId) {
      requestSeq += 1
      return
    }
    void load(docId)
    void nextTick(() => closeButton.value?.focus())
  },
  { immediate: true },
)

watch(open, (isOpen) => {
  document.body.style.overflow = isOpen ? 'hidden' : ''
})

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown)
  document.body.style.overflow = ''
})
</script>

<template>
  <Teleport to="body">
    <Transition name="d4-drawer">
      <div v-if="open" class="fixed inset-0 z-[60]">
        <div class="d4-drawer-mask absolute inset-0 bg-scrim/40" @click="close" />
        <aside
          class="d4-drawer-panel absolute inset-y-0 right-0 flex w-full max-w-[480px] flex-col bg-pop shadow-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="d4-policy-drawer-title"
        >
          <header class="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
            <div class="min-w-0">
              <p class="flex items-center gap-1.5 text-caption font-medium text-primary">
                <FileText :size="14" aria-hidden="true" />
                政策原文
              </p>
              <h2
                id="d4-policy-drawer-title"
                class="mt-1 text-card-title leading-7 text-ink"
              >
                {{ doc?.title || '政策原文' }}
              </h2>
            </div>
            <button
              ref="closeButton"
              type="button"
              class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-ink-3 transition-colors hover:bg-bg hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/40"
              aria-label="关闭政策原文"
              @click="close"
            >
              <X :size="20" />
            </button>
          </header>

          <div class="min-h-0 flex-1 overflow-y-auto px-5 py-4">
            <div v-if="loading" class="flex flex-col gap-3" aria-label="加载中">
              <div class="h-4 w-2/3 animate-pulse rounded-tag bg-bg" />
              <div class="h-4 w-1/2 animate-pulse rounded-tag bg-bg" />
              <div class="h-20 animate-pulse rounded-btn bg-bg" />
              <div class="h-4 w-3/4 animate-pulse rounded-tag bg-bg" />
            </div>

            <div v-else-if="error" class="rounded-btn bg-warn-50 p-4">
              <p class="flex items-center gap-2 text-body font-medium text-ink">
                <CircleAlert :size="18" class="shrink-0 text-warn" aria-hidden="true" />
                {{ error }}
              </p>
              <button
                type="button"
                class="mt-3 rounded-full border border-warn-200 bg-card px-3 py-1 text-caption font-medium text-warn"
                @click="props.docId && load(props.docId)"
              >
                重试
              </button>
            </div>

            <template v-else-if="doc">
              <dl class="flex flex-col gap-1.5 rounded-btn bg-bg px-4 py-3 text-secondary">
                <div class="flex gap-2">
                  <dt class="shrink-0 text-ink-3">来源</dt>
                  <dd class="min-w-0 text-ink-2">{{ doc.source }}</dd>
                </div>
                <div class="flex gap-2">
                  <dt class="shrink-0 text-ink-3">有效期</dt>
                  <dd class="min-w-0 text-ink-2">{{ validity }}</dd>
                </div>
              </dl>

              <div class="mt-4 flex flex-col gap-5">
                <section
                  v-for="(section, index) in doc.sections"
                  :key="`${section.heading}-${index}`"
                  class="border-t border-line pt-4 first:border-t-0 first:pt-0"
                >
                  <h3 class="mb-1.5 text-body font-semibold text-ink">{{ section.heading }}</h3>
                  <StreamText :content="section.body" compact />
                </section>
              </div>

              <p class="mt-6 text-caption text-ink-3">
                以上内容来自政策知识库，具体执行以主管税务机关口径为准。
              </p>
            </template>
          </div>
        </aside>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.d4-drawer-enter-active,
.d4-drawer-leave-active {
  transition: opacity 0.2s ease;
}

.d4-drawer-enter-from,
.d4-drawer-leave-to {
  opacity: 0;
}

.d4-drawer-enter-active .d4-drawer-panel,
.d4-drawer-leave-active .d4-drawer-panel {
  transition: transform 0.25s ease;
}

.d4-drawer-enter-from .d4-drawer-panel,
.d4-drawer-leave-to .d4-drawer-panel {
  transform: translateX(24px);
}
</style>
