<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterView, useRoute } from 'vue-router'

import AppSidebar from '../components/AppSidebar.vue'
import AppTabBar from '../components/AppTabBar.vue'
import AppTopBar from '../components/AppTopBar.vue'

const route = useRoute()

/**
 * D11-fix4：真机 iPhone 上键盘检测/文档滚动/面板定位。
 *
 * 与 D11-fix3 的差异：
 * - 键盘判断不再用 innerHeight（iOS 上它可能一直等于布局高度），而是用
 *   baselineHeight = 未聚焦任何输入框时见过的最大 visualViewport.height，
 *   keyboardOpen = 有输入框聚焦 && baseline - vv.height > 120；
 * - 一个 recomputeKeyboardState() 从 vv resize/scroll、window resize、focusin、
 *   focusout（下一帧）统一触发；聚焦期间每 300ms 再查一次；每次事件都走 rAF；
 * - chatLocked 时挂 window scroll 守卫，发现文档被 iOS 滚走立即在下一帧拉回 0；
 * - 把 --app-vtop 写入 <html>，手机聊天面板/顶栏改为 fixed 到可见视口，避免漂移。
 */
const supportsVisualViewport =
  typeof window !== 'undefined' && !!window.visualViewport

const isMobile = ref(false)
/** 有可编辑输入框拥有焦点 */
const editableFocused = ref(false)
/** 未聚焦输入框时见过的最大可见高度（CSS px） */
const baselineHeight = ref(0)
/** visualViewport 可用时的键盘打开状态 */
const keyboardOpen = ref(false)
/** 无 visualViewport 的旧浏览器：focus-only 兜底 */
const focusOpen = ref(false)

const chatLocked = computed(() => isMobile.value && route.name === 'chat')
const hideTabbar = computed(() => {
  if (!isMobile.value) return false
  return supportsVisualViewport ? keyboardOpen.value : focusOpen.value
})
const tabbarVisible = computed(() => isMobile.value && !hideTabbar.value)

let mobileQuery: MediaQueryList | null = null
let visualViewport: VisualViewport | null = null
let baselineMax = 0
let focusCheckTimer = 0
let focusOutTimer = 0
let recomputePending = false
let scrollResetPending = false
let scrollGuardAttached = false

function isMobileWidth(): boolean {
  if (mobileQuery) return mobileQuery.matches
  return window.matchMedia('(max-width: 767px)').matches
}

function isEditableElement(target: Element | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  if (target.isContentEditable) return true
  const tag = target.tagName.toLowerCase()
  return tag === 'input' || tag === 'textarea' || tag === 'select'
}

function hasEditableFocus(): boolean {
  return isEditableElement(document.activeElement)
}

function viewportHeight(): number {
  return visualViewport ? visualViewport.height : window.innerHeight
}

function viewportTop(): number {
  return visualViewport ? visualViewport.offsetTop : 0
}

function updateBaselineWhileBlurred(): void {
  if (editableFocused.value) return
  const height = viewportHeight()
  if (height > baselineMax) {
    baselineMax = height
    baselineHeight.value = baselineMax
  }
}

/**
 * 下一帧执行一次：requestAnimationFrame 与 50ms 定时器谁先到谁执行，另一个作废。
 * 后台标签页、低电量模式或 iOS 丢帧时 rAF 可能不回调；只依赖 rAF 会让「待执行」标记永远不清，
 * 之后的重算全部被跳过。
 */
function nextFrame(callback: () => void): void {
  let done = false
  const run = (): void => {
    if (done) return
    done = true
    callback()
  }
  window.requestAnimationFrame(run)
  window.setTimeout(run, 50)
}

function resetDocumentScroll(): void {
  window.scrollTo(0, 0)
  const scrolling = document.scrollingElement
  if (scrolling) scrolling.scrollTop = 0
  // 下一帧再补一次：iOS 在键盘/流式布局变化后可能晚一帧再滚
  nextFrame(() => {
    window.scrollTo(0, 0)
    if (document.scrollingElement) document.scrollingElement.scrollTop = 0
  })
}

/** chatLocked 时 iOS 仍可能把 document 滚走：scroll 事件里下一帧拉回 0。 */
function onWindowScroll(): void {
  if (!chatLocked.value) return
  if (window.scrollY === 0 && (document.scrollingElement?.scrollTop ?? 0) === 0) return
  if (scrollResetPending) return
  scrollResetPending = true
  nextFrame(() => {
    scrollResetPending = false
    resetDocumentScroll()
  })
}

function ensureScrollGuard(): void {
  if (chatLocked.value && !scrollGuardAttached) {
    window.addEventListener('scroll', onWindowScroll, { passive: true })
    scrollGuardAttached = true
  } else if (!chatLocked.value && scrollGuardAttached) {
    window.removeEventListener('scroll', onWindowScroll)
    scrollGuardAttached = false
  }
}

function syncLayout(): void {
  const root = document.documentElement
  root.style.setProperty('--app-vh', Math.round(viewportHeight()) + 'px')
  root.style.setProperty('--app-vtop', Math.round(viewportTop()) + 'px')
  root.style.setProperty(
    '--app-tabbar',
    tabbarVisible.value ? 'calc(56px + env(safe-area-inset-bottom))' : '0px',
  )
  root.classList.toggle('chat-locked', chatLocked.value)
  // 调试面板读取：kb / base / vv / vtop
  root.dataset.xqysKb = keyboardOpen.value ? '1' : '0'
  root.dataset.xqysBase = String(Math.round(baselineHeight.value))
  root.dataset.xqysVh = String(Math.round(viewportHeight()))
  root.dataset.xqysVtop = String(Math.round(viewportTop()))
  ensureScrollGuard()
}

function scheduleRecompute(): void {
  if (recomputePending) return
  recomputePending = true
  nextFrame(() => {
    recomputePending = false
    recomputeKeyboardState()
  })
}

/** 键盘状态改变时：同步 tabbar/变量，并在开/合两个方向都复位文档滚动。 */
function applyKeyboardState(next: boolean): void {
  const changed = keyboardOpen.value !== next
  keyboardOpen.value = next
  if (changed) resetDocumentScroll()
}

/** 统一重算入口：所有事件（vv resize/scroll、window resize、focus、orientationchange）最终都到这里。 */
function recomputeKeyboardState(): void {
  const wasEditableFocused = editableFocused.value
  editableFocused.value = hasEditableFocus()

  if (!supportsVisualViewport) {
    // 没有 visualViewport：保留原来的 focus-only 兜底（只在手机上隐藏 tabbar）
    if (isMobileWidth() && editableFocused.value) focusOpen.value = true
    else if (!isMobileWidth()) focusOpen.value = false
    else if (!editableFocused.value) focusOpen.value = false
    syncLayout()
    return
  }

  if (!editableFocused.value) {
    updateBaselineWhileBlurred()
  }

  let next = false
  if (isMobile.value && editableFocused.value && baselineHeight.value > 0) {
    // 关键：只用 baseline 与 vv.height，不使用 window.innerHeight
    next = baselineHeight.value - viewportHeight() > 120
  }
  applyKeyboardState(next)
  syncLayout()

  // 聚焦期间 300ms 复查一次（iOS 有时不发事件）；失焦立即停。
  if (isMobile.value && editableFocused.value) {
    if (!focusCheckTimer) {
      focusCheckTimer = window.setInterval(() => {
        editableFocused.value = hasEditableFocus()
        if (!editableFocused.value) {
          window.clearInterval(focusCheckTimer)
          focusCheckTimer = 0
          recomputeKeyboardState()
          return
        }
        recomputeKeyboardState()
      }, 300)
    }
  } else if (focusCheckTimer) {
    window.clearInterval(focusCheckTimer)
    focusCheckTimer = 0
  }

  // focus 状态变化时顺带补一次基线（例如失焦后键盘关掉，vv 恢复为最大高度）
  if (wasEditableFocused !== editableFocused.value) scheduleRecompute()
}

function onVisualViewportChange(): void {
  scheduleRecompute()
}

function onWindowResize(): void {
  scheduleRecompute()
}

function onFocusIn(): void {
  window.clearTimeout(focusOutTimer)
  if (!supportsVisualViewport) {
    if (isMobileWidth() && isEditableElement(document.activeElement)) {
      focusOpen.value = true
      syncLayout()
    }
    return
  }
  editableFocused.value = true
  scheduleRecompute()
}

function onFocusOut(): void {
  if (!supportsVisualViewport) {
    window.clearTimeout(focusOutTimer)
    focusOutTimer = window.setTimeout(() => {
      if (!isMobileWidth() || !isEditableElement(document.activeElement)) focusOpen.value = false
      syncLayout()
    }, 0)
    return
  }
  // focusout 时 activeElement 可能还没更新：下一帧再算
  window.clearTimeout(focusOutTimer)
  focusOutTimer = window.setTimeout(() => {
    scheduleRecompute()
  }, 0)
}

function onOrientationChange(): void {
  // 旋转后旧 baseline 不再可信：重置，下一帧按「当前是否聚焦」重新建立
  baselineMax = 0
  baselineHeight.value = 0
  scheduleRecompute()
}

watch(
  () => route.name,
  () => {
    scheduleRecompute()
    if (route.name === 'chat') {
      resetDocumentScroll()
      ensureScrollGuard()
      syncLayout()
    }
  },
)

watch([chatLocked, tabbarVisible, isMobile], () => {
  syncLayout()
})

onMounted(() => {
  mobileQuery = window.matchMedia('(max-width: 767px)')
  isMobile.value = mobileQuery.matches
  mobileQuery.addEventListener('change', onMobileQueryChange)

  visualViewport = window.visualViewport ?? null
  if (visualViewport) {
    visualViewport.addEventListener('resize', onVisualViewportChange)
    visualViewport.addEventListener('scroll', onVisualViewportChange)
  }

  document.addEventListener('focusin', onFocusIn)
  document.addEventListener('focusout', onFocusOut)
  window.addEventListener('resize', onWindowResize)
  window.addEventListener('orientationchange', onOrientationChange)

  editableFocused.value = hasEditableFocus()
  if (supportsVisualViewport && !editableFocused.value) {
    baselineMax = viewportHeight()
    baselineHeight.value = baselineMax
  }
  keyboardOpen.value = false
  syncLayout()
  if (chatLocked.value) resetDocumentScroll()
  scheduleRecompute()
})

function onMobileQueryChange(event: MediaQueryListEvent): void {
  isMobile.value = event.matches
  if (!event.matches) {
    keyboardOpen.value = false
    focusOpen.value = false
  }
  scheduleRecompute()
}

onBeforeUnmount(() => {
  window.clearInterval(focusCheckTimer)
  window.clearTimeout(focusOutTimer)
  recomputePending = false
  scrollResetPending = false
  mobileQuery?.removeEventListener('change', onMobileQueryChange)
  if (visualViewport) {
    visualViewport.removeEventListener('resize', onVisualViewportChange)
    visualViewport.removeEventListener('scroll', onVisualViewportChange)
  }
  document.removeEventListener('focusin', onFocusIn)
  document.removeEventListener('focusout', onFocusOut)
  window.removeEventListener('resize', onWindowResize)
  window.removeEventListener('orientationchange', onOrientationChange)
  if (scrollGuardAttached) window.removeEventListener('scroll', onWindowScroll)

  const root = document.documentElement
  root.classList.remove('chat-locked')
  root.style.removeProperty('--app-vh')
  root.style.removeProperty('--app-vtop')
  root.style.removeProperty('--app-tabbar')
  delete root.dataset.xqysKb
  delete root.dataset.xqysBase
  delete root.dataset.xqysVh
  delete root.dataset.xqysVtop
})
</script>

<template>
  <div class="min-h-screen overflow-x-clip bg-bg">
    <!-- 桌面端：固定 240px 左侧边栏 -->
    <AppSidebar />

    <div class="flex min-h-screen flex-col md:pl-sidebar">
      <AppTopBar />

      <!-- 内容区：手机聊天页改 fixed 面板（见 style.css），去掉 main 的上下留白 -->
      <main
        class="mx-auto w-full max-w-content flex-1 px-4 pb-32 pt-4 md:px-6 md:pb-10 md:pt-6 lg:px-8"
        :class="{ 'chat-main-locked': chatLocked }"
      >
        <RouterView />
      </main>
    </div>

    <!-- 移动端：底部 TabBar；键盘打开（keyboardOpen）时隐藏 -->
    <AppTabBar v-if="tabbarVisible" />
  </div>
</template>
