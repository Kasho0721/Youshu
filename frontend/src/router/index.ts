import { createRouter, createWebHistory } from 'vue-router'
import type { RouteLocationNormalized, RouteLocationRaw, RouteRecordRaw } from 'vue-router'

import { ApiError, getErrorMessage } from '../api/http'
import AppLayout from '../layouts/AppLayout.vue'
import { useAuthStore } from '../stores/auth'
import CalendarView from '../views/CalendarView.vue'
import ChatView from '../views/ChatView.vue'
import HomeView from '../views/HomeView.vue'
import InvoiceView from '../views/InvoiceView.vue'
import LoginView from '../views/LoginView.vue'
import SettingsView from '../views/SettingsView.vue'
import SetupView from '../views/SetupView.vue'

declare module 'vue-router' {
  interface RouteMeta {
    /** 无需登录即可访问 */
    public?: boolean
    title?: string
    subtitle?: string
    /** 底部 TabBar 的根页面：移动端顶栏不显示返回箭头 */
    tabRoot?: boolean
    /** D19：公开法律页（用户协议 / 隐私政策），不触发登录跳转或同意拦截 */
    legalDoc?: 'terms' | 'privacy'
    /** 路演演示入口 /demo：自己完成登录和跳转，守卫直接放行 */
    demoEntry?: boolean
  }
}

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: LoginView,
    meta: { public: true, title: '登录' },
  },
  {
    path: '/legal/terms',
    name: 'legal-terms',
    component: () => import('../views/LegalView.vue'),
    meta: { public: true, legalDoc: 'terms', title: '用户协议' },
  },
  {
    path: '/legal/privacy',
    name: 'legal-privacy',
    component: () => import('../views/LegalView.vue'),
    meta: { public: true, legalDoc: 'privacy', title: '隐私政策' },
  },
  {
    // 路演演示入口：/demo?to=/report#k=<DEMO_LOGIN_KEY>（密钥放在 # 后面，不会发给服务器、不进访问日志）
    path: '/demo',
    name: 'demo',
    component: () => import('../views/DemoView.vue'),
    meta: { public: true, demoEntry: true, title: '演示' },
  },
  {
    path: '/setup',
    name: 'setup',
    component: SetupView,
    meta: { title: '企业资料' },
  },
  {
    path: '/',
    component: AppLayout,
    children: [
      {
        path: '',
        name: 'home',
        component: HomeView,
        meta: { title: '首页', tabRoot: true },
      },
      {
        path: 'chat',
        name: 'chat',
        component: ChatView,
        meta: { title: '财税问答', tabRoot: true },
      },
      {
        path: 'invoice',
        name: 'invoice',
        component: InvoiceView,
        meta: { title: '票据记账', tabRoot: true },
      },
      {
        path: 'ledger',
        name: 'ledger',
        // D30：台账独立页面（复用 LedgerEntryRow + 编辑弹窗，无 ECharts）
        component: () => import('../views/LedgerView.vue'),
        meta: { title: '台账', tabRoot: true },
      },
      {
        path: 'report',
        name: 'report',
        // FIX-7：报告页携带 echarts，路由级懒加载，避免进入首屏主 chunk
        component: () => import('../views/ReportView.vue'),
        meta: { title: '经营报表', tabRoot: true },
      },
      {
        path: 'calendar',
        name: 'calendar',
        component: CalendarView,
        meta: { title: '申报日历' },
      },
      {
        path: 'settings',
        name: 'settings',
        component: SettingsView,
        meta: { title: '企业设置' },
      },
    ],
  },
  { path: '/:pathMatch(.*)*', redirect: '/' },
]

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes,
  scrollBehavior: () => ({ top: 0 }),
})

function isUnauthorized(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401
}

/** 旧链接里的布尔值（1 / true，允许数组形式） */
function isTruthyQuery(value: unknown): boolean {
  const text = Array.isArray(value) ? value[0] : value
  return text === '1' || text === 'true'
}

/**
 * D30：台账拆成独立页 / 待核对改成 /invoice?tab=review 后，兼容旧链接：
 * - /invoice?tab=ledger&review=1 → /invoice?tab=review
 * - /invoice?tab=ledger → /ledger（query 原样保留，去掉 tab）
 * - /ledger?review=1 或 ?needs_review=1 → /invoice?tab=review
 */
function legacyLedgerRedirect(to: RouteLocationNormalized): RouteLocationRaw | null {
  if (to.name === 'invoice' && to.query.tab === 'ledger') {
    if (isTruthyQuery(to.query.review)) {
      return { name: 'invoice', query: { tab: 'review' } }
    }
    const query = { ...to.query }
    delete query.tab
    delete query.review
    return { name: 'ledger', query }
  }
  if (
    to.name === 'ledger' &&
    (isTruthyQuery(to.query.review) || isTruthyQuery(to.query.needs_review))
  ) {
    return { name: 'invoice', query: { tab: 'review' } }
  }
  return null
}

/**
 * 启动 / 刷新时后端不可用（网络错误、502、超时等）：
 * 保留 token，只记录 bootError 让 App.vue 展示「服务连接失败 + 重试」，
 * 绝不能像 401 那样清 token 把人踢回登录页。
 */
function handleBootFailure(error: unknown): void {
  const auth = useAuthStore()
  auth.setBootError(getErrorMessage(error, '服务连接失败，请稍后重试'))
}

router.beforeEach(async (to) => {
  const legacyRedirect = legacyLedgerRedirect(to)
  if (legacyRedirect) return legacyRedirect

  const auth = useAuthStore()

  // D19：法律页始终公开；即使已登录也不跳首页（用户可能从设置/注册页新标签打开）
  if (to.meta.legalDoc) return true

  // 演示入口自己换 token 再跳转；不能被「已登录就去首页」的逻辑拦下
  if (to.meta.demoEntry) return true

  // 登录 / 注册页：已登录则直接进入应用
  if (to.meta.public) {
    if (!auth.token) return true
    try {
      await auth.ensureUser()
    } catch (error) {
      if (isUnauthorized(error)) {
        // 登录态确实失效：拦截器已清 token，这里兜底并允许停留在登录页
        auth.logout()
        return true
      }
      // 后端暂时不可用：保留 token，交给 App.vue 的全屏错误卡片处理
      handleBootFailure(error)
      return true
    }
    return auth.hasCompany ? { name: 'home' } : { name: 'setup' }
  }

  // 未登录 → 登录页（记住目标地址，登录后跳回）
  if (!auth.token) {
    return {
      name: 'login',
      query: to.fullPath !== '/' ? { redirect: to.fullPath } : {},
    }
  }

  try {
    await auth.ensureUser()
  } catch (error) {
    if (isUnauthorized(error)) {
      auth.logout()
      // 记住目标页，重新登录后回到原页面（fullPath 可能含 query）
      return {
        name: 'login',
        query: to.fullPath !== '/' ? { redirect: to.fullPath } : {},
      }
    }
    // 非 401（后端重启 / 网络波动）：保留 token 并允许导航继续，
    // 同时跳过企业资料检查，避免误判为「没有企业资料」而跳到 /setup。
    handleBootFailure(error)
    return true
  }

  // D19：旧用户 / 协议版本升级 → 先同意协议。登录后落在合适的首页/资料页，
  // 弹窗会覆盖页面；未同意前访问其他页面一律被守卫拉回，不能使用应用。
  if (auth.consentRequired) {
    const landing = auth.hasCompany ? { name: 'home' } : { name: 'setup' }
    if (to.name !== landing.name) return landing
    return true
  }

  // 有 token 但还没有企业资料 → 必须先完善企业资料
  if (!auth.hasCompany && to.name !== 'setup') {
    return { name: 'setup' }
  }

  return true
})

router.afterEach((to, _from, failure) => {
  // FIX-3：取消「确定离开？」等被中止的导航也会触发 afterEach(failure)，
  // 此时不能改 document.title，否则留在本页但浏览器标签已变成目标页。
  if (failure) return
  document.title = to.meta.title ? `${to.meta.title} · 小企有数` : '小企有数'
})

export default router
