<script setup lang="ts">
/**
 * 手机键盘布局排查用的测量面板：只在地址带 ?debug=vv 时出现（本标签页内记住，?debug=off 关闭）。
 * 显示 window / visualViewport / 文档滚动 / 聊天面板与输入框位置，方便在真机上截图对照。
 */
import { onBeforeUnmount, onMounted, ref } from 'vue'

const STORAGE_KEY = 'xqys.debug.vv'
const enabled = ref(false)
const lines = ref<string[]>([])
let timer = 0

function readEnabled(): boolean {
  const flag = new URLSearchParams(window.location.search).get('debug')
  try {
    if (flag === 'vv') sessionStorage.setItem(STORAGE_KEY, '1')
    if (flag === 'off') sessionStorage.removeItem(STORAGE_KEY)
    return sessionStorage.getItem(STORAGE_KEY) === '1'
  } catch {
    return flag === 'vv'
  }
}

function rectText(selector: string): string {
  const element = document.querySelector(selector)
  if (!element) return '—'
  const rect = element.getBoundingClientRect()
  return `${Math.round(rect.top)}→${Math.round(rect.bottom)}`
}

function sample(): void {
  const vv = window.visualViewport
  const root = document.documentElement
  const style = getComputedStyle(root)
  const active = document.activeElement
  const tabbar = [...document.querySelectorAll('nav')].find((nav) => {
    const rect = nav.getBoundingClientRect()
    return /记账/.test(nav.textContent || '') && rect.height > 0 && rect.top > 0
  })
  lines.value = [
    `inner ${window.innerWidth}×${window.innerHeight}  outer ${window.outerHeight}`,
    `vv ${vv ? `${Math.round(vv.width)}×${Math.round(vv.height)} top ${Math.round(vv.offsetTop)} pageTop ${Math.round(vv.pageTop)}` : 'none'}`,
    `kb ${root.dataset.xqysKb ?? '—'}  base ${root.dataset.xqysBase ?? '—'}px`,
    `scrollY ${Math.round(window.scrollY)}  docTop ${Math.round(document.scrollingElement?.scrollTop ?? 0)}`,
    `--app-vh ${style.getPropertyValue('--app-vh').trim() || '—'}  --app-tabbar ${style.getPropertyValue('--app-tabbar').trim() || '—'}`,
    `locked ${root.classList.contains('chat-locked')}  focus ${active ? active.tagName.toLowerCase() : '—'}`,
    `panel ${rectText('.chat-panel')}  input ${rectText('textarea[aria-label]')}`,
    `tabbar ${tabbar ? `${Math.round(tabbar.getBoundingClientRect().top)}→${Math.round(tabbar.getBoundingClientRect().bottom)}` : 'hidden'}  screen ${window.screen.height}`,
  ]
}

function onAnyChange(): void {
  sample()
}

onMounted(() => {
  enabled.value = readEnabled()
  if (!enabled.value) return
  sample()
  window.visualViewport?.addEventListener('resize', onAnyChange)
  window.visualViewport?.addEventListener('scroll', onAnyChange)
  window.addEventListener('scroll', onAnyChange, { passive: true })
  window.addEventListener('resize', onAnyChange)
  document.addEventListener('focusin', onAnyChange)
  document.addEventListener('focusout', onAnyChange)
  timer = window.setInterval(sample, 400)
})

onBeforeUnmount(() => {
  window.clearInterval(timer)
  window.visualViewport?.removeEventListener('resize', onAnyChange)
  window.visualViewport?.removeEventListener('scroll', onAnyChange)
  window.removeEventListener('scroll', onAnyChange)
  window.removeEventListener('resize', onAnyChange)
  document.removeEventListener('focusin', onAnyChange)
  document.removeEventListener('focusout', onAnyChange)
})
</script>

<template>
  <div
    v-if="enabled"
    class="pointer-events-none fixed left-1 top-1 z-[100] max-w-[96vw] rounded-tag bg-black/75 px-2 py-1 font-mono text-[10px] leading-[14px] text-white break-all"
    aria-hidden="true"
  >
    <div v-for="(line, index) in lines" :key="index">{{ line }}</div>
  </div>
</template>
