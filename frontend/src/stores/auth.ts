import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import {
  acceptConsent as acceptConsentApi,
  demoLogin as demoLoginApi,
  getMe,
  login as loginApi,
  register as registerApi,
  saveCompany as saveCompanyApi,
} from '../api/auth'
import type { Company, CompanyPayload, ConsentInfo, TokenResponse, User } from '../api/auth'
import { LEGAL_VERSION } from '../content/legal/config'

const TOKEN_STORAGE_KEY = 'xqys.token'

/** localStorage 在隐私模式 / 禁用 Cookie 时可能抛错，读写都包一层 try/catch。 */
function readStoredToken(): string {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY) ?? ''
  } catch {
    return ''
  }
}

function persistToken(token: string): void {
  try {
    if (token) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token)
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY)
    }
  } catch {
    // 无法持久化时只保留内存态，不阻塞登录流程
  }
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref(readStoredToken())
  const user = ref<User | null>(null)
  /** 启动 / 刷新时后端不可用的提示文案；非空时 App.vue 展示全屏「服务连接失败」 */
  const bootError = ref('')

  const company = computed<Company | null>(() => user.value?.company ?? null)
  const hasCompany = computed(() => company.value !== null)
  /** D19：需要重新同意协议（旧用户 / 版本升级） */
  const consent = computed<ConsentInfo | null>(() => user.value?.consent ?? null)
  const consentRequired = computed(() => consent.value?.required === true)
  const agreedTermsVersion = computed(
    () => consent.value?.version ?? user.value?.consent?.version ?? null,
  )
  const agreedTermsAt = computed(() => consent.value?.agreed_at ?? null)
  /** 首页问候使用简称，缺少简称时退回全称 / 用户名 */
  const displayName = computed(
    () => company.value?.short_name || company.value?.name || user.value?.username || '',
  )

  function setToken(next: string): void {
    token.value = next
    persistToken(next)
  }

  async function applyToken(response: TokenResponse): Promise<void> {
    setToken(response.access_token)
    await fetchMe()
  }

  async function fetchMe(): Promise<User> {
    const me = await getMe()
    user.value = me
    return me
  }

  /** 已有用户信息就直接返回，避免每次路由跳转都请求 /me。 */
  async function ensureUser(): Promise<User> {
    if (user.value) return user.value
    return fetchMe()
  }

  async function login(username: string, password: string): Promise<void> {
    const response = await loginApi({ username, password })
    await applyToken(response)
  }

  /** 路演演示入口：每次都换一个新 token，不依赖浏览器里存着的旧登录态 */
  async function demoLogin(key: string): Promise<void> {
    setToken('')
    user.value = null
    const response = await demoLoginApi(key)
    await applyToken(response)
  }

  async function register(username: string, password: string, agree: boolean): Promise<void> {
    // D19 / FIX-6：把注册页勾选值原样提交，不在 store 里硬编码 true
    const response = await registerApi({
      username,
      password,
      agree,
      terms_version: LEGAL_VERSION,
    })
    await applyToken(response)
  }

  /** D19：同意当前版本协议；成功后刷新 /me 的 consent 状态。 */
  async function acceptConsent(): Promise<void> {
    await acceptConsentApi(LEGAL_VERSION)
    await fetchMe()
  }

  async function saveCompany(payload: CompanyPayload): Promise<Company> {
    const saved = await saveCompanyApi(payload)
    if (user.value) {
      user.value = { ...user.value, company: saved }
    } else {
      await fetchMe()
    }
    return saved
  }

  /** 记录启动错误：保留 token，只提示后端不可用（避免被误当成登录失效踢回登录页）。 */
  function setBootError(message: string): void {
    bootError.value = message
  }

  function clearBootError(): void {
    bootError.value = ''
  }

  function logout(): void {
    setToken('')
    user.value = null
    bootError.value = ''
  }

  return {
    token,
    user,
    company,
    hasCompany,
    displayName,
    bootError,
    consent,
    consentRequired,
    agreedTermsVersion,
    agreedTermsAt,
    login,
    demoLogin,
    register,
    acceptConsent,
    fetchMe,
    ensureUser,
    saveCompany,
    setBootError,
    clearBootError,
    logout,
  }
})
