<script setup lang="ts">
import { CircleAlert } from 'lucide-vue-next'
import { ref } from 'vue'
import { RouterView, useRouter } from 'vue-router'

import { ApiError, getErrorMessage } from './api/http'
import ConsentDialog from './components/ConsentDialog.vue'
import ViewportDebug from './components/ViewportDebug.vue'
import { useAuthStore } from './stores/auth'

const auth = useAuthStore()
const router = useRouter()
const retrying = ref(false)

/**
 * 重试：先确认后端已恢复（ensureUser 会重新请求 /me），
 * 成功后才清掉错误卡并回到当前路由；失败则更新文案继续停留，避免页面闪烁。
 */
async function retry(): Promise<void> {
  if (retrying.value) return
  retrying.value = true
  try {
    await auth.ensureUser()
    auth.clearBootError()
    // fullPath 可能带 query，不能当成 path 传入；replace 同地址时守卫不会重复执行
    const current = router.currentRoute.value
    await router.replace(current.fullPath)
  } catch (error) {
    // FIX-5：token 过期时拦截器已登出并跳登录页（logout 会清 bootError），
    // 这里不能再写 bootError，否则「服务连接失败」卡会盖住登录页。
    if (error instanceof ApiError && error.status === 401) return
    auth.setBootError(getErrorMessage(error, '服务连接失败，请稍后重试'))
  } finally {
    retrying.value = false
  }
}
</script>

<template>
  <div
    v-if="auth.bootError"
    class="flex min-h-screen items-center justify-center bg-bg px-4 py-10"
    role="alert"
    aria-live="assertive"
  >
    <div class="w-full max-w-[400px] rounded-card bg-card p-6 text-center shadow-card md:p-8">
      <span
        class="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-warn-50 text-warn"
      >
        <CircleAlert :size="26" />
      </span>
      <h1 class="mt-4 text-2xl font-semibold text-ink">服务连接失败</h1>
      <p class="mt-2 text-secondary leading-6 text-ink-3">{{ auth.bootError }}</p>
      <button
        type="button"
        :disabled="retrying"
        class="mt-6 flex h-11 w-full items-center justify-center gap-2 rounded-btn bg-primary-500 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
        @click="retry"
      >
        <span
          v-if="retrying"
          class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
          aria-hidden="true"
        />
        {{ retrying ? '重试中…' : '重试' }}
      </button>
    </div>
  </div>
  <RouterView v-else />
  <!-- D19：旧用户/协议升级时阻塞整个应用，直到同意或退出登录 -->
  <ConsentDialog v-if="auth.consentRequired" />
  <ViewportDebug />
</template>
