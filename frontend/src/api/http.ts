import axios from 'axios'
import type { AxiosError } from 'axios'

import router from '../router'
import { useAuthStore } from '../stores/auth'

/**
 * 统一错误类型：保留 HTTP 状态码，供路由守卫区分「登录失效（401）」与「后端暂时不可用」。
 * message 始终是可直接展示的中文文案，getErrorMessage 仍可照常使用。
 */
export class ApiError extends Error {
  status?: number

  constructor(message: string, status?: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/**
 * 所有接口统一挂在 /api 下（开发环境由 Vite 代理到 FastAPI）。
 *
 * 注意：不要在这里写死 'Content-Type': 'application/json'。axios 1.20 在 transformRequest
 * 里看到 JSON content-type 时会把 FormData 序列化成 JSON（发票 multipart 上传会因此丢失 file
 * 字段并返回 422）；JSON 请求由 axios 根据对象 body 自动补 application/json。
 */
const http = axios.create({
  baseURL: '/api',
  timeout: 20000,
})

/** 登录 / 注册接口的 401 属于业务错误，不能当成「登录态失效」处理。 */
function isAuthEndpoint(url: string | undefined): boolean {
  if (!url) return false
  return (
    url.includes('/auth/login') ||
    url.includes('/auth/register') ||
    url.includes('/auth/demo-login')
  )
}

/** 从后端统一错误结构 {"detail": "..."} 中取出可展示的中文文案。 */
function extractDetail(error: AxiosError): string {
  const data: unknown = error.response?.data
  if (data && typeof data === 'object' && 'detail' in data) {
    const detail = (data as { detail?: unknown }).detail
    if (typeof detail === 'string' && detail.trim()) return detail
    if (Array.isArray(detail) && detail.length > 0) {
      // FastAPI 原生校验错误的兜底（正常情况下后端已转换成字符串）
      const first: unknown = detail[0]
      if (first && typeof first === 'object' && 'msg' in first) {
        const msg = (first as { msg?: unknown }).msg
        if (typeof msg === 'string' && msg.trim()) return msg
      }
    }
  }
  if (!error.response) return '网络连接失败，请检查网络后重试'
  return '服务暂时不可用，请稍后重试'
}

http.interceptors.request.use((config) => {
  const auth = useAuthStore()
  if (auth.token) {
    config.headers.set('Authorization', `Bearer ${auth.token}`)
  }
  return config
})

http.interceptors.response.use(
  (response) => response,
  (error: unknown) => {
    if (axios.isAxiosError(error)) {
      const status = error.response?.status
      if (status === 401 && !isAuthEndpoint(error.config?.url)) {
        // 登录态失效：清 token 并回到登录页
        const auth = useAuthStore()
        auth.logout()
        const current = router.currentRoute.value
        if (current.name !== 'login') {
          const query =
            current.fullPath && current.fullPath !== '/'
              ? { redirect: current.fullPath }
              : undefined
          void router.replace({ name: 'login', query })
        }
      }
      return Promise.reject(new ApiError(extractDetail(error), error.response?.status))
    }
    return Promise.reject(new ApiError('操作失败，请稍后重试'))
  },
)

/** 页面里统一用这个函数取错误文案（错误已在上面的拦截器里归一化成 ApiError）。 */
export function getErrorMessage(error: unknown, fallback = '操作失败，请稍后重试'): string {
  if (error instanceof Error && error.message.trim()) return error.message
  return fallback
}

export default http
