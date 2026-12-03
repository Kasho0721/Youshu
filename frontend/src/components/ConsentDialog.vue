<script setup lang="ts">
import { CircleAlert } from 'lucide-vue-next'
import { ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'

import { getErrorMessage } from '../api/http'
import { LEGAL_UPDATED, LEGAL_VERSION } from '../content/legal/config'
import { useAuthStore } from '../stores/auth'

/**
 * D19：旧用户 / 协议版本升级后的阻塞式同意弹窗。
 * - 不提供关闭按钮，未同意前不能使用应用其他功能（路由守卫也会拦截）；
 * - 两个协议链接在新标签页打开，避免丢失当前操作；
 * - 退出登录始终可用。
 */
const auth = useAuthStore()
const router = useRouter()
const accepting = ref(false)
const errorMessage = ref('')

async function agree(): Promise<void> {
  if (accepting.value) return
  accepting.value = true
  errorMessage.value = ''
  try {
    await auth.acceptConsent()
  } catch (error) {
    errorMessage.value = getErrorMessage(error, '同意失败，请稍后重试')
  } finally {
    accepting.value = false
  }
}

function logout(): void {
  auth.logout()
  void router.replace({ name: 'login' })
}
</script>

<template>
  <Teleport to="body">
    <div class="fixed inset-0 z-[100] flex items-center justify-center bg-scrim/50 px-4 py-6">
      <section
        class="w-full max-w-md rounded-card bg-pop p-5 shadow-modal md:p-6"
        role="dialog"
        aria-modal="true"
        aria-labelledby="d19-consent-title"
        aria-describedby="d19-consent-desc"
      >
        <span class="flex h-11 w-11 items-center justify-center rounded-full bg-primary-50 text-primary">
          <CircleAlert :size="22" aria-hidden="true" />
        </span>
        <h1 id="d19-consent-title" class="mt-3 text-card-title leading-7 text-ink">
          我们更新了用户协议和隐私政策
        </h1>
        <p id="d19-consent-desc" class="mt-2 text-secondary leading-6 text-ink-2">
          为了继续使用小企有数，请阅读并同意最新版本的
          <RouterLink
            :to="{ name: 'legal-terms' }"
            target="_blank"
            rel="noopener noreferrer"
            class="text-primary underline underline-offset-2"
          >
            《用户协议》
          </RouterLink>
          和
          <RouterLink
            :to="{ name: 'legal-privacy' }"
            target="_blank"
            rel="noopener noreferrer"
            class="text-primary underline underline-offset-2"
          >
            《隐私政策》
          </RouterLink>
          。
        </p>
        <p class="mt-2 text-caption text-ink-3">协议版本：{{ LEGAL_VERSION }}（{{ LEGAL_UPDATED }}）</p>

        <p
          v-if="errorMessage"
          class="mt-3 rounded-btn bg-warn-50 px-3 py-2 text-caption text-warn"
          role="alert"
        >
          {{ errorMessage }}
        </p>

        <div class="mt-5 flex flex-col gap-2">
          <button
            type="button"
            :disabled="accepting"
            class="flex h-11 items-center justify-center gap-2 rounded-btn bg-primary-500 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
            @click="agree"
          >
            <span
              v-if="accepting"
              class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
              aria-hidden="true"
            />
            {{ accepting ? '提交中…' : '同意并继续' }}
          </button>
          <button
            type="button"
            class="flex h-11 items-center justify-center rounded-btn border border-line bg-card text-body text-ink-2 transition-colors hover:bg-bg"
            @click="logout"
          >
            退出登录
          </button>
        </div>

        <p class="mt-3 text-center text-caption leading-5 text-ink-3">
          点击「同意并继续」即表示你已阅读并同意上述协议。
        </p>
      </section>
    </div>
  </Teleport>
</template>
