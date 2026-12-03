<script setup lang="ts">
import { BarChart3, BookOpen, Home, MessageSquareText, Plus } from 'lucide-vue-next'
import type { Component } from 'vue'
import { RouterLink } from 'vue-router'

interface TabItem {
  to: string
  label: string
  icon: Component
  /** 根路由（/）必须精确匹配：Vue Router 的 RouterLink 没有 React Router 的 :end 属性 */
  exact?: boolean
  /** 记账入口：中间 44px 蓝色圆形 "+" */
  center?: boolean
}

const tabs: TabItem[] = [
  { to: '/', label: '首页', icon: Home, exact: true },
  { to: '/chat', label: '问答', icon: MessageSquareText },
  { to: '/invoice', label: '记账', icon: Plus, center: true },
  { to: '/ledger', label: '台账', icon: BookOpen },
  { to: '/report', label: '报表', icon: BarChart3 },
  // 底栏 5 项、记账居中左右对称；「我的 / 设置」移到顶栏「…」菜单（/settings 路由不变）
]

/** 首页用 isExactActive 精确匹配，其余用 isActive（前缀匹配）。 */
function isTabActive(tab: TabItem, isActive: boolean, isExactActive: boolean): boolean {
  return tab.exact ? isExactActive : isActive
}
</script>

<template>
  <nav
    class="fixed inset-x-0 bottom-0 z-40 border-t border-line bg-card pb-safe md:hidden"
    aria-label="底部导航"
  >
    <div class="flex h-tabbar items-stretch">
      <RouterLink
        v-for="tab in tabs"
        :key="tab.to"
        v-slot="{ href, isActive, isExactActive, navigate }"
        :to="tab.to"
        custom
      >
        <a
          :href="href"
          class="flex flex-1 flex-col items-center justify-center gap-1"
          :class="isTabActive(tab, isActive, isExactActive) ? 'text-primary' : 'text-ink-3'"
          :aria-current="isTabActive(tab, isActive, isExactActive) ? 'page' : undefined"
          @click="navigate"
        >
          <span
            v-if="tab.center"
            class="-mt-6 flex h-11 w-11 items-center justify-center rounded-full bg-primary-500 ring-4 ring-card text-white shadow-pop"
          >
            <component :is="tab.icon" :size="22" :stroke-width="2.4" />
          </span>
          <component
            v-else
            :is="tab.icon"
            :size="20"
            :stroke-width="isTabActive(tab, isActive, isExactActive) ? 2.2 : 2"
          />
          <span
            class="text-caption leading-none"
            :class="{ 'font-medium': isTabActive(tab, isActive, isExactActive) }"
          >
            {{ tab.label }}
          </span>
        </a>
      </RouterLink>
    </div>
  </nav>
</template>
