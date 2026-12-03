import http, { ApiError } from './http'
import router from '../router'
import { useAuthStore } from '../stores/auth'

/** 政策引用（SSE meta 事件与历史消息里的一致）。 */
export interface Citation {
  doc_id: string
  title: string
  section: string
  source: string
}

/**
 * 回答依据类型（D4.7 起后端 LLM 路由）：
 * - policy：检索到政策原文，meta.citations 非空，前端显示政策框；
 * - data：没有命中政策原文，回答依据本企业台账；
 * - general：未检索到政策原文，回答来自一般性说明，前端显示灰色提示标签。
 */
export type AnswerBasis = 'policy' | 'data' | 'general'

/** 回答引用的台账条目（SSE data_refs 事件与历史消息共用）。 */
export interface DataRef {
  ref: string
  date: string
  direction: 'income' | 'expense'
  counterparty: string
  summary: string
  category: string
  total: number
  has_attachment: boolean
}

/** GET /api/chat/conversations 的会话摘要。 */
export interface Conversation {
  id: number
  title: string
  created_at: string
  updated_at: string
}

export type ChatRole = 'user' | 'assistant'

/** GET /api/chat/conversations/{id}/messages 的单条消息。 */
export interface ChatMessage {
  id: number
  role: ChatRole
  content: string
  citations: Citation[]
  data_refs: DataRef[]
  /** D4.7：该条回答的依据类型（历史消息也带，用于重新打开会话时展示标签） */
  basis: AnswerBasis
  created_at: string
}

export interface KnowledgeSection {
  heading: string
  body: string
}

/** GET /api/knowledge/{doc_id} 的政策原文。 */
export interface KnowledgeDoc {
  id: string
  title: string
  source: string
  effective: string | null
  expires: string | null
  sections: KnowledgeSection[]
}

export interface StreamChatPayload {
  conversation_id?: number
  message: string
}

export interface MetaPayload {
  conversation_id: number
  citations: Citation[]
  basis: AnswerBasis
}

/**
 * 流式回调：meta → delta* → (reset → delta*)? → data_refs? → done → suggestions。
 * reset 表示「之前已推送的文本作废」，后端会随后重新流式输出最终答案。
 * data_refs 携带最终答案引用的账目；没有引用时不发送。
 * done 在 assistant 消息落库后立即到达（前端可立刻解锁输入框），suggestions 可能稍晚到达。
 */
export interface StreamChatHandlers {
  onMeta?: (payload: MetaPayload) => void
  onDelta?: (text: string) => void
  /** D4.9：清空当前回答已显示的文本，等待重新流式输出 */
  onReset?: () => void
  onDataRefs?: (items: DataRef[]) => void
  onDone?: (payload: { message_id: number }) => void
  onSuggestions?: (items: string[]) => void
  onError?: (detail: string) => void
}

interface ParsedFrame {
  event: string
  data: string
}

const CHAT_ERROR_TEXT = 'AI 暂时繁忙，请稍后重试'

/** 与 axios 拦截器保持一致的 401 处理：清 token 并回到登录页（带回跳地址）。 */
function handleUnauthorized(): void {
  const auth = useAuthStore()
  auth.logout()
  const current = router.currentRoute.value
  if (current.name === 'login') return
  const query =
    current.fullPath && current.fullPath !== '/' ? { redirect: current.fullPath } : undefined
  void router.replace({ name: 'login', query })
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError'
}

/** 解析一帧 SSE：支持 event / data 字段，data 多行时用换行拼接。 */
function parseFrame(raw: string): ParsedFrame | null {
  let event = 'message'
  const dataLines: string[] = []
  for (const line of raw.split('\n')) {
    if (!line || line.startsWith(':')) continue
    const colon = line.indexOf(':')
    const field = colon === -1 ? line : line.slice(0, colon)
    let value = colon === -1 ? '' : line.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'event') {
      event = value
    } else if (field === 'data') {
      dataLines.push(value)
    }
  }
  if (dataLines.length === 0) return null
  return { event, data: dataLines.join('\n') }
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

function normalizeCitations(value: unknown): Citation[] {
  if (!Array.isArray(value)) return []
  const citations: Citation[] = []
  for (const item of value) {
    const record = asRecord(item)
    citations.push({
      doc_id: String(record.doc_id ?? ''),
      title: String(record.title ?? ''),
      section: String(record.section ?? ''),
      source: String(record.source ?? ''),
    })
  }
  return citations
}

function normalizeBasis(value: unknown): AnswerBasis {
  return value === 'general' || value === 'data' ? value : 'policy'
}

function normalizeDataRefs(value: unknown): DataRef[] {
  if (!Array.isArray(value)) return []
  const refs: DataRef[] = []
  for (const item of value) {
    const { ref, date, direction, counterparty, summary, category, total, has_attachment } = asRecord(item)
    if (
      typeof ref !== 'string' || !/^L\d+$/.test(ref) ||
      typeof date !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(date) ||
      (direction !== 'income' && direction !== 'expense') ||
      typeof counterparty !== 'string' || typeof summary !== 'string' ||
      typeof category !== 'string' || typeof total !== 'number' || !Number.isFinite(total) ||
      typeof has_attachment !== 'boolean'
    ) continue
    refs.push({ ref, date, direction, counterparty, summary, category, total, has_attachment })
  }
  return refs
}

function dispatchFrame(frame: ParsedFrame, handlers: StreamChatHandlers): void {
  let data: unknown
  try {
    data = JSON.parse(frame.data)
  } catch {
    return
  }
  const payload = asRecord(data)
  switch (frame.event) {
    case 'meta':
      handlers.onMeta?.({
        conversation_id: Number(payload.conversation_id),
        citations: normalizeCitations(payload.citations),
        // 兼容旧后端：缺省按 policy 处理
        basis: normalizeBasis(payload.basis),
      })
      break
    case 'delta':
      if (typeof payload.text === 'string' && payload.text) handlers.onDelta?.(payload.text)
      break
    case 'reset':
      // D4.9：工具轮之前的文本作废，data 固定为 {}
      handlers.onReset?.()
      break
    case 'data_refs':
      handlers.onDataRefs?.(normalizeDataRefs(payload.items))
      break
    case 'suggestions':
      handlers.onSuggestions?.(
        Array.isArray(payload.items)
          ? payload.items.filter((item): item is string => typeof item === 'string')
          : [],
      )
      break
    case 'done':
      handlers.onDone?.({ message_id: Number(payload.message_id) })
      break
    case 'error':
      handlers.onError?.(
        typeof payload.detail === 'string' && payload.detail.trim()
          ? payload.detail
          : CHAT_ERROR_TEXT,
      )
      break
    default:
      break
  }
}

/** 从非 2xx 响应中读取后端统一错误结构 {"detail": "..."}。 */
async function readErrorDetail(response: Response): Promise<string> {
  if (response.status === 401) return '登录已失效，请重新登录'
  try {
    const data: unknown = await response.json()
    const detail = asRecord(data).detail
    if (typeof detail === 'string' && detail.trim()) return detail
  } catch {
    // 非 JSON 响应走兜底文案
  }
  return '服务暂时不可用，请稍后重试'
}

/**
 * 财税问答流式接口。
 *
 * EventSource 不支持 POST / 自定义 Authorization，所以这里用 fetch + ReadableStream
 * 手写 SSE 解析：按空行分帧，event/data 由 parseFrame 解释，跨 chunk 的残帧会保留到下一轮。
 * 取消通过 AbortController.signal 传入；中止时静默返回（不抛错），由调用方收尾。
 *
 * 注意：本函数在 SSE 流真正结束（最后一条 suggestions 或连接关闭）后才 resolve。
 * 前端应在 onDone 里立即结束流式 UI（解锁输入），并继续让本函数读完流等 suggestions；
 * done 后若用户已开始新提问（旧流被 abort / 标记作废），旧事件的回调需自行忽略。
 */
export async function streamChat(
  payload: StreamChatPayload,
  handlers: StreamChatHandlers = {},
  options: { signal?: AbortSignal } = {},
): Promise<void> {
  const auth = useAuthStore()
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    Accept: 'text/event-stream',
  }
  if (auth.token) headers.Authorization = `Bearer ${auth.token}`

  let response: Response
  try {
    response = await fetch('/api/chat/stream', {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      signal: options.signal,
    })
  } catch (error) {
    if (isAbortError(error)) return
    throw new ApiError('网络连接失败，请检查网络后重试')
  }

  if (response.status === 401) {
    handleUnauthorized()
    throw new ApiError('登录已失效，请重新登录', 401)
  }
  if (!response.ok) {
    throw new ApiError(await readErrorDetail(response), response.status)
  }
  if (!response.body) {
    throw new ApiError('服务暂时不可用，请稍后重试')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  const handleBuffer = (flush: boolean): void => {
    buffer = buffer.replace(/\r\n/g, '\n')
    let boundary = buffer.indexOf('\n\n')
    while (boundary !== -1) {
      const frame = parseFrame(buffer.slice(0, boundary))
      buffer = buffer.slice(boundary + 2)
      if (frame) dispatchFrame(frame, handlers)
      boundary = buffer.indexOf('\n\n')
    }
    if (flush && buffer.trim()) {
      const frame = parseFrame(buffer)
      if (frame) dispatchFrame(frame, handlers)
      buffer = ''
    }
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      handleBuffer(false)
    }
    buffer += decoder.decode()
    handleBuffer(true)
  } catch (error) {
    if (isAbortError(error) || options.signal?.aborted) return
    throw new ApiError('网络连接中断，请稍后重试')
  } finally {
    reader.releaseLock()
  }
}

/** GET /api/chat/conversations：当前企业最新 50 条会话。 */
export async function listConversations(): Promise<Conversation[]> {
  const { data } = await http.get<Conversation[]>('/chat/conversations')
  return data
}

/** GET /api/chat/conversations/{id}/messages：按时间正序。 */
export async function listMessages(conversationId: number): Promise<ChatMessage[]> {
  const { data } = await http.get<ChatMessage[]>(
    `/chat/conversations/${encodeURIComponent(conversationId)}/messages`,
  )
  return data.map((message) => ({
    ...message,
    basis: normalizeBasis(message.basis),
    data_refs: normalizeDataRefs(message.data_refs),
  }))
}

/** DELETE /api/chat/conversations/{id}：删除会话及其消息。 */
export async function deleteConversation(conversationId: number): Promise<void> {
  await http.delete(`/chat/conversations/${encodeURIComponent(conversationId)}`)
}

/** GET /api/knowledge/{doc_id}：政策原文，供「查看政策原文」抽屉使用。 */
export async function getKnowledgeDoc(docId: string): Promise<KnowledgeDoc> {
  const { data } = await http.get<KnowledgeDoc>(`/knowledge/${encodeURIComponent(docId)}`)
  return data
}
