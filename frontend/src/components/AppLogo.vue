<script setup lang="ts">
import { useId } from 'vue'

/** 品牌 Logo：iOS 风格圆角方形 + 票据与上升箭头（ComfyUI 出图 C4 手工重绘）。size 为像素边长。 */
withDefaults(defineProps<{ size?: number }>(), { size: 36 })

// 同页多个 Logo 时渐变 id 不能重复
const uid = useId()
const bgId = `xq-bg-${uid}`
const hlId = `xq-hl-${uid}`
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 64 64"
    fill="none"
    aria-hidden="true"
    class="shrink-0"
  >
  <defs>
    <linearGradient :id="bgId" x1="32" y1="0" x2="32" y2="64" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="#1677FF" />
      <stop offset="1" stop-color="#08308F" />
    </linearGradient>
    <linearGradient :id="hlId" x1="32" y1="0" x2="32" y2="30" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="#FFFFFF" stop-opacity=".22" />
      <stop offset="1" stop-color="#FFFFFF" stop-opacity="0" />
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="14.5" :fill="`url(#${bgId})`" />
  <rect x=".75" y=".75" width="62.5" height="62.5" rx="13.75" :stroke="`url(#${hlId})`" stroke-width="1.5" />
  <path d="M23 15h18a5 5 0 0 1 5 5v26c0 2.6-1.4 4.6-3.6 4.6s-3.3-2.6-5.73-2.6s-3.5 2.6-5.67 2.6s-3.5-2.6-5.67-2.6s-3.5 2.6-5.73 2.6S18 48.6 18 46V20a5 5 0 0 1 5-5Z" fill="#0A2F86" opacity=".25" transform="translate(0 1.2)" />
  <path d="M23 15h18a5 5 0 0 1 5 5v26c0 2.6-1.4 4.6-3.6 4.6s-3.3-2.6-5.73-2.6s-3.5 2.6-5.67 2.6s-3.5-2.6-5.67-2.6s-3.5 2.6-5.73 2.6S18 48.6 18 46V20a5 5 0 0 1 5-5Z" fill="#FFFFFF" />
  <path d="M23.2 37.2 29 30.8l3.6 3.8 7.6-8.6M35 25.4h5.6V31" stroke="#1668DC" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" />
</svg>
</template>
