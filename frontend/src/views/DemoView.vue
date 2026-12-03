<script setup lang="ts">
import { CircleAlert } from 'lucide-vue-next'
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { getErrorMessage } from '../api/http'
import AppLogo from '../components/AppLogo.vue'
import { useAuthStore } from '../stores/auth'

/**
 * 路演演示入口（嵌在 reveal.js 幻灯片的 iframe 里）。
 * 链接形如 /demo?to=/report#k=<密钥>（可以是 DEMO_LOGIN_KEY，也可以是评委用的 JUDGE_LOGIN_KEY）：
 * - 密钥只从 # 后面读，浏览器不会把它发给服务器；
 * - 每次打开都重新换 token，不依赖浏览器里存着的旧登录态；
 * - to 只允许下面几个页面，避免被拿来跳到任意地址。
 */
const DEMO_TARGETS = new Set(['/', '/chat', '/invoice', '/ledger', '/report', '/calendar'])

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const errorMessage = ref('')

function readKey(hash: string): string {
  return (new URLSearchParams(hash.replace(/^#/, '')).get('k') ?? '').trim()
}

function readTarget(value: unknown): string {
  const text = Array.isArray(value) ? value[0] : value
  return typeof text === 'string' && DEMO_TARGETS.has(text) ? text : '/'
}

onMounted(async () => {
  const key = readKey(route.hash)
  const target = readTarget(route.query.to)
  if (!key) {
    errorMessage.value = '演示链接缺少密钥'
    return
  }
  try {
    await auth.demoLogin(key)
    await router.replace(target)
  } catch (error) {
    errorMessage.value = getErrorMessage(error, '演示登录失败，请稍后重试')
  }
})
</script>

<template>
  <main class="flex min-h-screen items-center justify-center bg-bg px-4 py-10">
    <div class="flex flex-col items-center text-center">
      <AppLogo :size="48" />
      <p v-if="!errorMessage" class="mt-4 flex items-center gap-2 text-body text-ink-2">
        <span
          class="h-4 w-4 animate-spin rounded-full border-2 border-primary/30 border-t-primary"
          aria-hidden="true"
        />
        正在打开演示账号…
      </p>
      <p
        v-else
        class="mt-4 flex items-start gap-1.5 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
        role="alert"
      >
        <CircleAlert :size="16" class="mt-0.5 shrink-0" />
        {{ errorMessage }}
      </p>
    </div>
  </main>
</template>
