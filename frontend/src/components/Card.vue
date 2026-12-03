<script setup lang="ts">
defineProps<{
  title?: string
}>()
</script>

<template>
  <section class="rounded-card bg-card p-4 shadow-card md:p-5">
    <header
      v-if="title || $slots.title || $slots.extra"
      class="mb-4 flex items-center justify-between gap-3"
    >
      <h2 class="text-card-title text-ink">
        <slot name="title">{{ title }}</slot>
      </h2>
      <div v-if="$slots.extra" class="shrink-0">
        <slot name="extra" />
      </div>
    </header>
    <slot />
  </section>
</template>
