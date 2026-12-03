<script setup lang="ts">
import { computed } from 'vue'
import { RouterLink, useRoute } from 'vue-router'

import StreamText from '../components/StreamText.vue'
import { getLegalDocument } from '../content/legal'
import type { LegalDocKey } from '../content/legal'

/** D19：公开法律页（/legal/terms、/legal/privacy），无需登录。 */
const route = useRoute()
const doc = computed(() => {
  const key = (route.meta.legalDoc as LegalDocKey | undefined) ?? 'terms'
  return getLegalDocument(key)
})
</script>

<template>
  <main class="min-h-screen bg-bg px-4 py-6 md:py-10">
    <div class="mx-auto w-full max-w-3xl">
      <div class="flex items-center justify-between gap-3">
        <RouterLink
          to="/"
          class="flex items-center gap-1 rounded-full border border-line bg-card px-3 py-1.5 text-caption text-ink-2 transition-colors hover:border-primary/40 hover:text-primary"
        >
          ← 返回
        </RouterLink>
        <span class="text-caption text-ink-3">小企有数 · {{ doc.title }}</span>
      </div>

      <article class="mt-3 rounded-card bg-card p-4 shadow-card md:p-8">
        <div class="legal-article">
          <!-- 复用现有 markdown-it（html:false）渲染；正文与 docs/legal/*.zh.md 逐字节一致 -->
          <StreamText :content="doc.markdown" />
        </div>
      </article>
    </div>
  </main>
</template>

<style scoped>
.legal-article :deep(.d4-md-body) {
  max-width: 72ch;
  margin: 0 auto;
  font-size: 15px;
  line-height: 26px;
  color: rgb(var(--c-ink));
}

.legal-article :deep(.d4-md-body h1) {
  margin: 0 0 14px;
  font-size: 22px;
  line-height: 1.35;
  color: rgb(var(--c-ink));
}

.legal-article :deep(.d4-md-body h2) {
  margin: 24px 0 8px;
  padding-top: 18px;
  border-top: 1px solid rgb(var(--c-line));
  font-size: 17px;
  line-height: 1.5;
  color: rgb(var(--c-ink));
}

.legal-article :deep(.d4-md-body h2:first-of-type) {
  margin-top: 18px;
}

.legal-article :deep(.d4-md-body p) {
  margin: 10px 0;
}

.legal-article :deep(.d4-md-body ul) {
  margin: 8px 0;
  padding-left: 1.4em;
  list-style: disc;
}

.legal-article :deep(.d4-md-body li) {
  margin: 4px 0;
}

.legal-article :deep(.d4-md-body strong) {
  color: rgb(var(--c-ink));
  font-weight: 600;
}

.legal-article :deep(.d4-md-body a) {
  color: rgb(var(--c-primary));
  text-decoration: underline;
  text-underline-offset: 2px;
}
</style>
