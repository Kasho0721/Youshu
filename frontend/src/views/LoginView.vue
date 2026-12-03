<script setup lang="ts">
import { CircleAlert } from 'lucide-vue-next'
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { getErrorMessage } from '../api/http'
import AppLogo from '../components/AppLogo.vue'
import { useAuthStore } from '../stores/auth'

type Mode = 'login' | 'register'

const tabs: { value: Mode; label: string }[] = [
  { value: 'login', label: '登录' },
  { value: 'register', label: '注册' },
]

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

const mode = ref<Mode>('login')
const username = ref('')
const password = ref('')
const errorMessage = ref('')
const submitting = ref(false)
/** D19：注册必须主动勾选，默认不勾选；切换模式时重置，绝不预勾选 */
const agreed = ref(false)

function switchMode(next: Mode): void {
  if (mode.value === next || submitting.value) return
  mode.value = next
  agreed.value = false
  errorMessage.value = ''
}

function validate(): boolean {
  const trimmed = username.value.trim()
  if (!trimmed) {
    errorMessage.value = '请输入用户名'
    return false
  }
  if (mode.value === 'register' && (trimmed.length < 3 || trimmed.length > 32)) {
    errorMessage.value = '用户名长度需为 3-32 个字符'
    return false
  }
  if (!password.value) {
    errorMessage.value = '请输入密码'
    return false
  }
  if (mode.value === 'register' && password.value.length < 8) {
    errorMessage.value = '密码长度至少 8 位'
    return false
  }
  if (mode.value === 'register' && !agreed.value) {
    errorMessage.value = '请先阅读并同意用户协议和隐私政策'
    return false
  }
  return true
}

async function submit(): Promise<void> {
  if (submitting.value || !validate()) return
  errorMessage.value = ''
  submitting.value = true
  try {
    const trimmed = username.value.trim()
    if (mode.value === 'register') await auth.register(trimmed, password.value, agreed.value)
    else await auth.login(trimmed, password.value)

    // 有企业资料 → 回首页（或登录前想去的页面）；没有 → 先完善企业资料
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : ''
    if (!auth.company) await router.replace({ name: 'setup' })
    else if (redirect) await router.replace(redirect)
    else await router.replace({ name: 'home' })
  } catch (error) {
    errorMessage.value = getErrorMessage(error)
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <main class="flex min-h-screen items-center justify-center bg-bg px-4 py-10">
    <div class="w-full max-w-[400px] rounded-card bg-card p-6 shadow-card md:p-8">
      <!-- Logo + 产品名 -->
      <div class="flex flex-col items-center text-center">
        <AppLogo :size="48" />
        <h1 class="mt-4 text-2xl font-semibold text-ink">小企有数</h1>
        <p class="mt-1 text-secondary text-ink-3">月底之前，心里有数</p>
      </div>

      <!-- 登录 / 注册切换（设计规范 §3.6） -->
      <div class="mt-6 flex rounded-btn bg-bg p-1" role="tablist" aria-label="登录或注册">
        <button
          v-for="tab in tabs"
          :key="tab.value"
          type="button"
          role="tab"
          :aria-selected="mode === tab.value"
          class="flex-1 rounded-btn py-2 text-secondary transition-colors"
          :class="
            mode === tab.value
              ? 'bg-card font-medium text-ink shadow-card'
              : 'text-ink-2 hover:text-ink'
          "
          @click="switchMode(tab.value)"
        >
          {{ tab.label }}
        </button>
      </div>

      <form class="mt-5 flex flex-col gap-4" @submit.prevent="submit">
        <label class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">用户名</span>
          <input
            v-model="username"
            type="text"
            name="username"
            autocomplete="username"
            placeholder="3-32 位用户名"
            class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
          />
        </label>

        <label class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">密码</span>
          <input
            v-model="password"
            type="password"
            name="password"
            :autocomplete="mode === 'login' ? 'current-password' : 'new-password'"
            :placeholder="mode === 'register' ? '至少 8 位' : '请输入密码'"
            class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
          />
        </label>

        <!-- D19：注册必选同意；标题为链接，新标签打开，避免丢失已输入内容 -->
        <label
          v-if="mode === 'register'"
          class="flex items-start gap-2 text-caption leading-5 text-ink-2"
        >
          <input
            v-model="agreed"
            type="checkbox"
            class="mt-0.5 h-4 w-4 shrink-0 rounded-tag border-line accent-primary"
            aria-label="我已阅读并同意用户协议和隐私政策"
          />
          <span class="min-w-0">
            我已阅读并同意
            <a
              href="/legal/terms"
              target="_blank"
              rel="noopener noreferrer"
              class="text-primary underline underline-offset-2 dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
            >
              《用户协议》
            </a>
            和
            <a
              href="/legal/privacy"
              target="_blank"
              rel="noopener noreferrer"
              class="text-primary underline underline-offset-2 dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
            >
              《隐私政策》
            </a>
          </span>
        </label>

        <p
          v-if="errorMessage"
          class="flex items-start gap-1.5 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
          role="alert"
        >
          <CircleAlert :size="16" class="mt-0.5 shrink-0" />
          <span>{{ errorMessage }}</span>
        </p>

        <button
          type="submit"
          :disabled="submitting || (mode === 'register' && !agreed)"
          class="mt-1 flex h-11 items-center justify-center gap-2 rounded-btn bg-primary-500 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
        >
          <span
            v-if="submitting"
            class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
            aria-hidden="true"
          />
          {{
            submitting
              ? mode === 'login'
                ? '登录中…'
                : '注册中…'
              : mode === 'login'
                ? '登录'
                : '注册'
          }}
        </button>
      </form>

      <p class="mt-5 text-center text-caption text-ink-3">
        {{
          mode === 'login'
            ? '还没有账号？切换到「注册」创建企业账套'
            : '注册后将引导填写企业资料'
        }}
      </p>

      <!-- D19：登录页页脚也提供两个协议入口 -->
      <p class="mt-3 text-center text-caption text-ink-3">
        <a
          href="/legal/terms"
          target="_blank"
          rel="noopener noreferrer"
          class="hover:text-primary"
        >
          《用户协议》
        </a>
        <span class="mx-1">·</span>
        <a
          href="/legal/privacy"
          target="_blank"
          rel="noopener noreferrer"
          class="hover:text-primary"
        >
          《隐私政策》
        </a>
      </p>
    </div>
  </main>
</template>
