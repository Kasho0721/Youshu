<script setup lang="ts">
import { ArrowLeft, Bell, ChevronDown, LogOut, MoreHorizontal, Settings } from 'lucide-vue-next'
import { storeToRefs } from 'pinia'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { getUpcomingFilings } from '../api/filing'
import type { FilingCalendarItem } from '../api/filing'
import { useAuthStore } from '../stores/auth'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const { user, company } = storeToRefs(auth)

const menuOpen = ref(false)

// 顶栏铃铛：近 7 天未申报的申报节点（D10，真实数据，不再用假红点）
const bellOpen = ref(false)
const bellItems = ref<FilingCalendarItem[]>([])
const bellLoading = ref(false)
const bellLoaded = ref(false)

const bellCount = computed(() => bellItems.value.length)
const bellOverdue = computed(() => bellItems.value.some((item) => isOverdue(item)))

function isOverdue(item: FilingCalendarItem): boolean {
  return item.overdue || (!item.filed && item.daysLeft !== null && item.daysLeft < 0)
}

function sortByUrgency(items: FilingCalendarItem[]): FilingCalendarItem[] {
  return items.slice().sort((a, b) => {
    const aOverdue = isOverdue(a) ? 0 : 1
    const bOverdue = isOverdue(b) ? 0 : 1
    if (aOverdue !== bOverdue) return aOverdue - bOverdue
    const aDays = a.daysLeft === null ? Number.MAX_SAFE_INTEGER : a.daysLeft
    const bDays = b.daysLeft === null ? Number.MAX_SAFE_INTEGER : b.daysLeft
    return aDays - bDays
  })
}

function bellCountdown(item: FilingCalendarItem): string {
  if (isOverdue(item)) {
    return item.daysLeft === null ? '已逾期' : '已逾期 ' + Math.abs(item.daysLeft) + ' 天'
  }
  if (item.daysLeft === null) return item.dueDate ? '待确认' : '待公布'
  if (item.daysLeft === 0) return '今天截止'
  return '剩余 ' + item.daysLeft + ' 天'
}

async function loadBell(): Promise<void> {
  bellLoading.value = true
  try {
    bellItems.value = sortByUrgency(await getUpcomingFilings(7))
    bellLoaded.value = true
  } catch {
    // 铃铛属于辅助信息，失败时静默降级为无角标
    bellItems.value = []
    bellLoaded.value = true
  } finally {
    bellLoading.value = false
  }
}

function toggleBell(): void {
  bellOpen.value = !bellOpen.value
  menuOpen.value = false
  if (bellOpen.value && !bellLoaded.value) void loadBell()
}

function openCalendarFromBell(): void {
  bellOpen.value = false
  void router.push('/calendar')
}

function onFilingChanged(): void {
  void loadBell()
}

const title = computed(() => route.meta.title ?? '小企有数')
const subtitle = computed(() => route.meta.subtitle ?? '')
const username = computed(() => user.value?.username ?? '')
const companyName = computed(
  () => company.value?.short_name || company.value?.name || '尚未填写企业资料',
)
const avatarText = computed(() =>
  username.value ? username.value.slice(0, 1).toUpperCase() : '企',
)

function toggleMenu(): void {
  menuOpen.value = !menuOpen.value
  if (menuOpen.value) bellOpen.value = false
}

function closeMenu(): void {
  menuOpen.value = false
}

function goBack(): void {
  const state = window.history.state as { back?: string | null } | null
  if (state?.back) router.back()
  else void router.push('/')
}

function logout(): void {
  closeMenu()
  auth.logout()
  void router.replace({ name: 'login' })
}

function onDocumentClick(): void {
  closeMenu()
  bellOpen.value = false
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    closeMenu()
    bellOpen.value = false
  }
}

onMounted(() => {
  document.addEventListener('click', onDocumentClick)
  document.addEventListener('keydown', onKeydown)
  window.addEventListener('filing-changed', onFilingChanged)
  void loadBell()
})

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocumentClick)
  document.removeEventListener('keydown', onKeydown)
  window.removeEventListener('filing-changed', onFilingChanged)
})

watch(
  () => route.fullPath,
  () => {
    closeMenu()
    bellOpen.value = false
    // 从申报日历返回时刷新角标（标记已申报会改变数量）
    void loadBell()
  },
)
</script>

<template>
  <div>
    <!-- 桌面端顶栏：页面标题 + 副标题，右侧通知与头像菜单 -->
    <header
      class="sticky top-0 z-30 hidden h-16 items-center justify-between border-b border-line bg-card px-6 md:flex lg:px-8"
    >
      <div class="min-w-0">
        <h1 class="truncate text-page-title-sm text-ink">{{ title }}</h1>
        <p v-if="subtitle" class="truncate text-caption text-ink-3">{{ subtitle }}</p>
      </div>

      <div class="flex shrink-0 items-center gap-2">
        <button
          type="button"
          class="relative flex h-10 w-10 items-center justify-center rounded-full text-ink-2 transition-colors hover:bg-bg hover:text-ink"
          aria-label="申报提醒"
          title="近 7 天申报提醒"
          :aria-expanded="bellOpen"
          aria-haspopup="menu"
          @click.stop="toggleBell"
        >
          <Bell :size="20" />
          <span
            v-if="bellCount > 0"
            class="absolute right-0 top-0 flex h-4 min-w-[16px] items-center justify-center rounded-full px-1 text-badge font-semibold leading-none text-white"
            :class="bellOverdue ? 'bg-danger-500' : 'bg-warn-500'"
          >
            {{ bellCount > 9 ? '9+' : bellCount }}
          </span>
        </button>
        <span class="h-6 w-px bg-line" aria-hidden="true" />
        <button
          type="button"
          class="flex items-center gap-2 rounded-full py-1 pl-1 pr-2 transition-colors hover:bg-bg"
          :aria-expanded="menuOpen"
          aria-haspopup="menu"
          @click.stop="toggleMenu"
        >
          <span
            class="flex h-9 w-9 items-center justify-center rounded-full bg-primary-50 text-sm font-semibold text-primary"
          >
            {{ avatarText }}
          </span>
          <span class="hidden max-w-[120px] truncate text-secondary text-ink-2 lg:block">
            {{ username }}
          </span>
          <ChevronDown
            :size="16"
            class="text-ink-3 transition-transform"
            :class="menuOpen ? 'rotate-180' : ''"
          />
        </button>
      </div>
    </header>

    <!-- 移动端 44px 顶栏：返回 + 居中标题 + 更多 -->
    <header
      class="sticky top-0 z-30 flex h-topbar items-center justify-between border-b border-line bg-card px-2 md:hidden"
    >
      <div class="flex w-[76px] shrink-0 items-center">
        <button
          v-if="!route.meta.tabRoot"
          type="button"
          class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-ink-2 active:bg-bg"
          aria-label="返回"
          @click="goBack"
        >
          <ArrowLeft :size="20" />
        </button>
        <!-- TabBar 根页面不显示返回箭头，用等宽占位保证标题居中 -->
        <span v-else class="h-9 w-9 shrink-0" aria-hidden="true" />
      </div>
      <h1 class="min-w-0 flex-1 truncate px-1 text-center text-page-title-sm text-ink">
        {{ title }}
      </h1>
      <div class="flex w-[76px] shrink-0 items-center justify-end">
        <button
          type="button"
          class="relative flex h-9 w-9 items-center justify-center rounded-full text-ink-2 active:bg-bg"
          aria-label="申报提醒"
          :aria-expanded="bellOpen"
          aria-haspopup="menu"
          @click.stop="toggleBell"
        >
          <Bell :size="19" />
          <span
            v-if="bellCount > 0"
            class="absolute right-0.5 top-0.5 flex h-3.5 min-w-[14px] items-center justify-center rounded-full px-0.5 text-badge font-semibold leading-none text-white"
            :class="bellOverdue ? 'bg-danger-500' : 'bg-warn-500'"
          >
            {{ bellCount > 9 ? '9+' : bellCount }}
          </span>
        </button>
        <button
          type="button"
          class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-ink-2 active:bg-bg"
          aria-label="更多操作"
          :aria-expanded="menuOpen"
          aria-haspopup="menu"
          @click.stop="toggleMenu"
        >
          <MoreHorizontal :size="20" />
        </button>
      </div>
    </header>

    <!-- 顶栏铃铛下拉：桌面/移动共用，展示近 7 天未申报事项 -->
    <div
      v-if="bellOpen"
      class="fixed right-3 top-12 z-50 w-72 overflow-hidden rounded-btn border border-line bg-pop shadow-pop md:right-6 md:top-[68px]"
      role="menu"
    >
      <div class="flex items-center justify-between border-b border-line px-4 py-2.5">
        <p class="text-caption font-medium text-ink">近 7 天申报提醒</p>
        <span v-if="bellCount > 0" class="text-caption text-ink-3">{{ bellCount }} 项</span>
      </div>
      <div v-if="bellLoading" class="px-4 py-5 text-center text-caption text-ink-3">加载中…</div>
      <div v-else-if="bellItems.length === 0" class="px-4 py-5 text-center text-caption text-ink-3">
        近 7 天没有待申报事项
      </div>
      <template v-else>
        <button
          v-for="item in bellItems.slice(0, 5)"
          :key="item.key"
          type="button"
          class="flex w-full items-center gap-2 px-4 py-2.5 text-left transition-colors hover:bg-bg"
          @click="openCalendarFromBell"
        >
          <span
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full"
            :class="isOverdue(item) ? 'bg-danger-50 text-danger' : item.daysLeft !== null && item.daysLeft <= 7 && item.daysLeft >= 0 ? 'bg-warn-50 text-warn' : 'bg-bg text-ink-3'"
          >
            <Bell :size="15" />
          </span>
          <span class="min-w-0 flex-1">
            <span class="block truncate text-secondary font-medium text-ink">{{ item.taxName }}</span>
            <span class="block truncate text-caption text-ink-3">
              {{ item.periodLabel || '申报期' }}
              <template v-if="item.dueDate"> · 截止 {{ item.dueDate }}</template>
            </span>
          </span>
          <span
            class="shrink-0 whitespace-nowrap text-caption font-medium"
            :class="isOverdue(item) ? 'text-danger' : 'text-warn'"
          >
            {{ bellCountdown(item) }}
          </span>
        </button>
        <div class="border-t border-line px-4 py-2">
          <RouterLink
            to="/calendar"
            class="text-caption text-primary transition-colors dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
            @click="bellOpen = false"
          >
            查看申报日历 &gt;
          </RouterLink>
        </div>
      </template>
    </div>

    <!-- 桌面头像 / 移动端「…」共用的下拉菜单 -->
    <div
      v-if="menuOpen"
      class="fixed right-3 top-12 z-50 w-56 overflow-hidden rounded-btn border border-line bg-pop shadow-pop md:right-6 md:top-[68px]"
      role="menu"
    >
      <div class="border-b border-line px-4 py-3">
        <p class="truncate text-body font-medium text-ink">{{ username || '未登录' }}</p>
        <p class="mt-0.5 truncate text-caption text-ink-3">{{ companyName }}</p>
      </div>
      <RouterLink
        to="/settings"
        class="flex items-center gap-2.5 px-4 py-2.5 text-secondary text-ink-2 hover:bg-bg"
        role="menuitem"
        @click="closeMenu"
      >
        <Settings :size="18" />
        我的 / 设置
      </RouterLink>
      <button
        type="button"
        class="flex w-full items-center gap-2.5 px-4 py-2.5 text-left text-secondary text-ink-2 hover:bg-bg"
        role="menuitem"
        @click="logout"
      >
        <LogOut :size="18" />
        退出登录
      </button>
    </div>
  </div>
</template>
