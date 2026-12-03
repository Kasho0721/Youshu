<script setup lang="ts">
import {
  BookOpen,
  CalendarDays,
  ChartColumn,
  Home,
  MessageSquareText,
  ReceiptText,
  Settings,
} from 'lucide-vue-next'
import type { Component } from 'vue'
import { RouterLink } from 'vue-router'

import AppLogo from './AppLogo.vue'

interface NavItem {
  to: string
  label: string
  icon: Component
  /** 根路由（/）必须精确匹配：Vue Router 的 RouterLink 没有 React Router 的 :end 属性 */
  exact?: boolean
}

const navItems: NavItem[] = [
  { to: '/', label: '首页', icon: Home, exact: true },
  { to: '/chat', label: '财税问答', icon: MessageSquareText },
  { to: '/invoice', label: '票据记账', icon: ReceiptText },
  // D30：台账独立页面（在票据记账与经营报表之间）
  { to: '/ledger', label: '台账', icon: BookOpen },
  { to: '/report', label: '经营报表', icon: ChartColumn },
  { to: '/calendar', label: '申报日历', icon: CalendarDays },
  { to: '/settings', label: '企业设置', icon: Settings },
]

/** 首页用 isExactActive 精确匹配，其余用 isActive（前缀匹配）。 */
function isNavActive(item: NavItem, isActive: boolean, isExactActive: boolean): boolean {
  return item.exact ? isExactActive : isActive
}
</script>

<template>
  <aside
    class="fixed inset-y-0 left-0 z-40 hidden w-sidebar flex-col border-r border-line bg-card md:flex"
  >
    <RouterLink to="/" class="flex items-center gap-3 px-card pb-6 pt-6">
      <!-- 品牌六边形 Logo（设计规范 §5：全站统一） -->
      <AppLogo :size="36" />
      <span class="flex min-w-0 flex-col">
        <span class="text-lg font-semibold leading-6 tracking-wide text-ink">小企有数</span>
        <span class="text-caption text-ink-3">月底之前，心里有数</span>
      </span>
    </RouterLink>

    <nav class="flex flex-1 flex-col gap-1 px-3" aria-label="主导航">
      <RouterLink
        v-for="item in navItems"
        :key="item.to"
        v-slot="{ href, isActive, isExactActive, navigate }"
        :to="item.to"
        custom
      >
        <a
          :href="href"
          class="relative flex items-center gap-3 rounded-btn px-3 py-2.5 text-body transition-colors"
          :class="
            isNavActive(item, isActive, isExactActive)
              ? 'bg-primary-50 font-medium text-primary'
              : 'text-ink-2 hover:bg-bg hover:text-ink'
          "
          :aria-current="isNavActive(item, isActive, isExactActive) ? 'page' : undefined"
          @click="navigate"
        >
          <!-- 选中态左侧 3px 蓝色竖条 -->
          <span
            v-if="isNavActive(item, isActive, isExactActive)"
            class="absolute left-0 top-1/2 h-5 w-[3px] -translate-y-1/2 rounded-full bg-primary"
            aria-hidden="true"
          />
          <component :is="item.icon" :size="20" :stroke-width="2" class="shrink-0" />
          <span>{{ item.label }}</span>
        </a>
      </RouterLink>
    </nav>
  </aside>
</template>
