<script setup lang="ts">
import {
  ArrowUp,
  BookOpen,
  Camera,
  Check,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  Copy,
  History,
  Info,
  LoaderCircle,
  MessageSquareText,
  Plus,
  Sparkles,
  Square,
  ThumbsDown,
  ThumbsUp,
  Trash2,
  X,
} from 'lucide-vue-next'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import {
  deleteConversation,
  listConversations,
  listMessages,
  streamChat,
} from '../api/chat'
import type { AnswerBasis, ChatMessage, Citation, Conversation, DataRef } from '../api/chat'
import { ApiError, getErrorMessage } from '../api/http'
import AppLogo from '../components/AppLogo.vue'
import ChatBubble from '../components/ChatBubble.vue'
import DataRefCard from '../components/DataRefCard.vue'
import PolicyCite from '../components/PolicyCite.vue'
import PolicyDrawer from '../components/PolicyDrawer.vue'
import StreamText from '../components/StreamText.vue'

/** 按政策（doc_id）合并后的引用分组：一个政策只显示一个政策框。 */
interface PolicyGroup {
  docId: string
  title: string
  /** 该政策命中的小节标题（去重） */
  sections: string[]
}

/** 本地消息模型：在服务端消息基础上加上流式/反馈等只存在于前端的 UI 状态。 */
interface UiMessage {
  key: string
  role: 'user' | 'assistant'
  content: string
  citations: Citation[]
  /** undefined 表示流式回答还未收到最终引用列表。 */
  dataRefs?: DataRef[]
  createdAt: number
  streaming: boolean
  thinking: boolean
  error: string
  stopped: boolean
  feedback: 'up' | 'down' | null
  /** 触发该回答的问题，用于失败重试 */
  question: string
  /** FIX-3：按 doc_id 分组合并后的政策依据 */
  policyGroups: PolicyGroup[]
  /** 第一个政策框默认展开，其余折叠；点「另有 N 条依据」展开 */
  policiesExpanded: boolean
  /** D4.7：回答依据类型；general 时用灰色「一般性说明」标签替代政策框 */
  basis: AnswerBasis
}

/**
 * 一次流式请求的完整状态。D4.5 起 done 先于 suggestions 到达：
 * done 时结束流式 UI，但要继续读流等 suggestions，因此单独跟踪并支持被新提问作废。
 */
interface StreamAttempt {
  controller: AbortController
  target: UiMessage
  doneReceived: boolean
  /** 被新提问取代（旧流仍在收尾）后置 true，旧流的所有事件一律忽略 */
  superseded: boolean
}

/** 按 doc_id 分组合并 citation：同一政策多个 section 只保留一个政策框。 */
function groupCitations(citations: Citation[]): PolicyGroup[] {
  const groups: PolicyGroup[] = []
  for (const citation of citations) {
    const docId = citation.doc_id
    const section = citation.section.trim()
    const existing = groups.find((group) => group.docId === docId)
    if (existing) {
      if (section && !existing.sections.includes(section)) existing.sections.push(section)
      continue
    }
    groups.push({
      docId,
      title: citation.title,
      sections: section ? [section] : [],
    })
  }
  return groups
}

const CHAT_ERROR_TEXT = 'AI 暂时繁忙，请稍后重试'
const STARTER_QUESTIONS = [
  '这个月收入多少？',
  '这季度大概要交多少税？',
  '发票丢了怎么办？',
  '小规模怎么免增值税？',
]
const WEEKDAYS = ['日', '一', '二', '三', '四', '五', '六']

const router = useRouter()

const messages = ref<UiMessage[]>([])
const conversations = ref<Conversation[]>([])
const activeConversationId = ref<number | null>(null)
const suggestions = ref<string[]>([])
const input = ref('')
const isStreaming = ref(false)
const messagesLoading = ref(false)
const messagesError = ref('')
const historyLoading = ref(false)
const historyError = ref('')
const drawerOpen = ref(false)
const activeDocId = ref<string | null>(null)
const scroller = ref<HTMLElement | null>(null)
const messageListEl = ref<HTMLElement | null>(null)
const inputEl = ref<HTMLTextAreaElement | null>(null)
const atBottom = ref(true)
const copiedKey = ref<string | null>(null)
const isDesktop = ref(true)

let messageSeq = 0
let currentAttempt: StreamAttempt | null = null
let copyTimer: number | undefined
let desktopQuery: MediaQueryList | null = null

const hasMessages = computed(() => messages.value.length > 0)
const canSend = computed(
  () => input.value.trim().length > 0 && !isStreaming.value && !messagesLoading.value,
)
const showSuggestions = computed(
  () => suggestions.value.length > 0 && !isStreaming.value && !messagesLoading.value,
)
const activeConversationTitle = computed(() => {
  if (activeConversationId.value === null) return '新的对话'
  const found = conversations.value.find(
    (conversation) => conversation.id === activeConversationId.value,
  )
  return found?.title || '历史会话'
})

// ---------------------------------------------------------------------------
// 时间格式化：后端 UTC 时间可能不带时区后缀（SQLite），统一按 UTC 解析
// ---------------------------------------------------------------------------

function parseServerDate(value: string): number {
  if (!value) return Date.now()
  const hasZone = /[zZ]$|[+-]\d{2}:?\d{2}$/.test(value)
  const timestamp = Date.parse(hasZone ? value : value + 'Z')
  return Number.isNaN(timestamp) ? Date.now() : timestamp
}

function startOfDay(date: Date): number {
  const copy = new Date(date)
  copy.setHours(0, 0, 0, 0)
  return copy.getTime()
}

function formatTime(timestamp: number): string {
  const date = new Date(timestamp)
  return (
    String(date.getHours()).padStart(2, '0') +
    ':' +
    String(date.getMinutes()).padStart(2, '0')
  )
}

function dayLabel(timestamp: number): string {
  const date = new Date(timestamp)
  const diff = Math.round((startOfDay(new Date()) - startOfDay(date)) / 86400000)
  if (diff === 0) return '今天'
  if (diff === 1) return '昨天'
  if (diff > 1 && diff < 7) return '周' + WEEKDAYS[date.getDay()]
  if (date.getFullYear() === new Date().getFullYear()) {
    return date.getMonth() + 1 + '月' + date.getDate() + '日'
  }
  return date.getFullYear() + '-' + (date.getMonth() + 1) + '-' + date.getDate()
}

/** 消息时间分隔：今天 09:41 / 昨天 18:20 / 10月12日 09:41 */
function formatSeparator(timestamp: number): string {
  return dayLabel(timestamp) + ' ' + formatTime(timestamp)
}

/** 历史会话列表里的相对时间 */
function formatConversationTime(value: string): string {
  const timestamp = parseServerDate(value)
  const date = new Date(timestamp)
  const diff = Math.round((startOfDay(new Date()) - startOfDay(date)) / 86400000)
  if (diff === 0) return formatTime(timestamp)
  if (diff === 1) return '昨天'
  if (diff > 1 && diff < 7) return '周' + WEEKDAYS[date.getDay()]
  if (date.getFullYear() === new Date().getFullYear()) {
    return date.getMonth() + 1 + '月' + date.getDate() + '日'
  }
  return date.getFullYear() + '/' + (date.getMonth() + 1) + '/' + date.getDate()
}

// ---------------------------------------------------------------------------
// 滚动
// ---------------------------------------------------------------------------

function onScroll(): void {
  const element = scroller.value
  if (!element) return
  atBottom.value = element.scrollHeight - element.scrollTop - element.clientHeight < 80
}

/** D11-fix4：只允许消息列表滚动；文档被 iOS 滚走时立即复位。 */
function resetDocumentScrollIfNeeded(): void {
  if (window.scrollY === 0 && (document.scrollingElement?.scrollTop ?? 0) === 0) return
  window.scrollTo(0, 0)
  if (document.scrollingElement) document.scrollingElement.scrollTop = 0
}

/** 用户没有往上翻时才自动跟随到底部，避免流式输出时抢滚动条。 */
async function scrollToBottom(force = false): Promise<void> {
  if (!force && !atBottom.value) return
  await nextTick()
  const element = scroller.value
  if (!element) return
  element.scrollTop = element.scrollHeight
  atBottom.value = true
}

// ---------------------------------------------------------------------------
// 消息构造与流式问答
// ---------------------------------------------------------------------------

function createMessage(init: {
  role: 'user' | 'assistant'
  content?: string
  question?: string
  createdAt?: number
  thinking?: boolean
  streaming?: boolean
  basis?: AnswerBasis
}): UiMessage {
  messageSeq += 1
  return {
    key: 'local-' + messageSeq,
    role: init.role,
    content: init.content ?? '',
    citations: [],
    createdAt: init.createdAt ?? Date.now(),
    streaming: init.streaming ?? false,
    thinking: init.thinking ?? false,
    error: '',
    stopped: false,
    feedback: null,
    question: init.question ?? '',
    policyGroups: [],
    policiesExpanded: false,
    basis: init.basis ?? 'policy',
  }
}

function toUiMessage(message: ChatMessage): UiMessage {
  messageSeq += 1
  return {
    key: 'server-' + message.id + '-' + messageSeq,
    role: message.role === 'assistant' ? 'assistant' : 'user',
    content: message.content,
    citations: message.citations,
    dataRefs: message.data_refs,
    createdAt: parseServerDate(message.created_at),
    streaming: false,
    thinking: false,
    error: '',
    stopped: false,
    feedback: null,
    question: '',
    policyGroups: groupCitations(message.citations),
    policiesExpanded: false,
    basis: message.basis,
  }
}

function removeMessage(key: string): void {
  const index = messages.value.findIndex((message) => message.key === key)
  if (index !== -1) messages.value.splice(index, 1)
}

async function refreshConversations(showLoading = false): Promise<void> {
  if (showLoading) historyLoading.value = true
  try {
    conversations.value = await listConversations()
    historyError.value = ''
  } catch (error) {
    historyError.value = getErrorMessage(error, '会话列表加载失败，请稍后重试')
  } finally {
    if (showLoading) historyLoading.value = false
  }
}

/**
 * 作废当前仍在收尾的流（done 之后还在等 suggestions）：中止请求并标记 superseded，
 * 之后旧流迟到的 meta/delta/suggestions 全部忽略，避免覆盖新提问的状态与 chips。
 */
function supersedeCurrentAttempt(): void {
  const previous = currentAttempt
  if (!previous) return
  previous.superseded = true
  currentAttempt = null
  previous.controller.abort()
}

async function runStream(
  question: string,
  target: UiMessage,
  conversationId: number | null,
): Promise<void> {
  supersedeCurrentAttempt()
  const attempt: StreamAttempt = {
    controller: new AbortController(),
    target,
    doneReceived: false,
    superseded: false,
  }
  currentAttempt = attempt
  isStreaming.value = true
  target.question = question
  // 事件回调先验证 attempt 仍是「当前」的，防止旧流迟到事件污染新消息
  const isCurrent = (): boolean => !attempt.superseded && currentAttempt === attempt
  try {
    await streamChat(
      conversationId === null
        ? { message: question }
        : { conversation_id: conversationId, message: question },
      {
        onMeta: (payload) => {
          if (!isCurrent()) return
          activeConversationId.value = payload.conversation_id
          target.citations = payload.citations
          target.policyGroups = groupCitations(payload.citations)
          // D4.7：general 时无政策框，改为「一般性说明」灰色标签
          target.basis = payload.basis
          target.thinking = false
          void scrollToBottom()
        },
        onDelta: (text) => {
          if (!isCurrent()) return
          target.thinking = false
          target.content += text
          void scrollToBottom()
        },
        // D4.9：工具轮后模型会重写答案，reset 清空已显示文本并重新显示跳动点，
        // 直到下一个 delta 到达；streaming（光标/停止按钮）状态保持不变。
        onReset: () => {
          if (!isCurrent()) return
          target.content = ''
          target.thinking = true
          void scrollToBottom()
        },
        onDataRefs: (items) => {
          if (!isCurrent()) return
          target.dataRefs = items
          void scrollToBottom()
        },
        // FIX-2.2：新协议 done 先于 suggestions。done 到达即结束流式 UI
        // （光标停止、停止按钮变回发送、免责声明/操作行出现），但继续读流等 suggestions。
        onDone: () => {
          if (!isCurrent()) return
          attempt.doneReceived = true
          target.dataRefs ??= []
          target.streaming = false
          target.thinking = false
          isStreaming.value = false
          // done 时 assistant 已落库，顺手刷新历史列表（标题/时间）
          void refreshConversations()
          void scrollToBottom()
        },
        onSuggestions: (items) => {
          // 旧流被新提问取代后，迟到的 suggestions 直接丢弃，不覆盖新消息的 chips
          if (!isCurrent()) return
          suggestions.value = items
        },
        onError: () => {
          if (!isCurrent()) return
          target.error = CHAT_ERROR_TEXT
          target.streaming = false
          isStreaming.value = false
        },
      },
      { signal: attempt.controller.signal },
    )
  } catch (error) {
    if (!isCurrent()) return
    if (error instanceof ApiError && error.status === 401) {
      // 拦截器口径一致：401 已清 token 并跳登录页，这里只把占位气泡收掉
      target.error = ''
      removeMessage(target.key)
      return
    }
    target.error = CHAT_ERROR_TEXT
    target.streaming = false
  } finally {
    if (currentAttempt === attempt) currentAttempt = null
    // 已被新提问取代：不再改任何全局状态或消息状态（新流/新消息在接管）
    if (attempt.superseded) return
    target.dataRefs ??= []
    target.thinking = false
    target.streaming = false
    if (attempt.controller.signal.aborted && !attempt.doneReceived) {
      target.stopped = true
      // 一个字都没生成就点了停止：不留下空白 AI 卡
      if (!target.content && target.citations.length === 0) removeMessage(target.key)
    }
    isStreaming.value = false
    // done 时已刷新过；只有没收到 done 的结束（异常/停止）才补一次
    if (!target.error && !attempt.doneReceived) void refreshConversations()
    void scrollToBottom()
  }
}

async function send(question?: string): Promise<void> {
  if (isStreaming.value || messagesLoading.value) return
  const content = (question ?? input.value).trim()
  if (!content) return
  // done 后旧流可能还在等 suggestions：先中止并作废它，避免迟到事件覆盖新消息
  supersedeCurrentAttempt()
  if (question === undefined) {
    input.value = ''
    void nextTick(resizeInput)
  }
  suggestions.value = []
  messagesError.value = ''
  messages.value.push(createMessage({ role: 'user', content }))
  messages.value.push(createMessage({ role: 'assistant', thinking: true, streaming: true }))
  // 数组被 reactive 深包装后，通过下标取回的对象才是响应式代理：流式回调必须改它
  const assistant = messages.value[messages.value.length - 1] as UiMessage
  await scrollToBottom(true)
  await runStream(content, assistant, activeConversationId.value)
}

function stop(): void {
  currentAttempt?.controller.abort()
}

function retry(target: UiMessage): void {
  if (isStreaming.value || !target.question) return
  const question = target.question
  removeMessage(target.key)
  const assistant = createMessage({
    role: 'assistant',
    thinking: true,
    streaming: true,
    question,
  })
  messages.value.push(assistant)
  const proxy = messages.value[messages.value.length - 1] as UiMessage
  void scrollToBottom(true)
  void runStream(question, proxy, activeConversationId.value)
}

// ---------------------------------------------------------------------------
// 历史会话
// ---------------------------------------------------------------------------

async function openConversation(conversationId: number): Promise<void> {
  if (isStreaming.value || messagesLoading.value) return
  drawerOpen.value = false
  activeConversationId.value = conversationId
  messagesLoading.value = true
  messagesError.value = ''
  suggestions.value = []
  try {
    const history = await listMessages(conversationId)
    messages.value = history.map(toUiMessage)
  } catch (error) {
    messagesError.value = getErrorMessage(error, '历史消息加载失败，请稍后重试')
  } finally {
    messagesLoading.value = false
  }
  await scrollToBottom(true)
}

function startNewConversation(): void {
  if (isStreaming.value) return
  activeConversationId.value = null
  messages.value = []
  messagesError.value = ''
  messagesLoading.value = false
  suggestions.value = []
  drawerOpen.value = false
  // D11-fix3：手机（coarse pointer）上自动 focus 会无缘无故拉起键盘，只在鼠标/触控板设备上聚焦
  if (window.matchMedia('(pointer: fine)').matches) {
    void nextTick(() => inputEl.value?.focus())
  }
}

async function removeConversation(conversation: Conversation): Promise<void> {
  if (isStreaming.value) return
  if (!window.confirm('确定删除会话「' + (conversation.title || '未命名会话') + '」吗？')) return
  try {
    await deleteConversation(conversation.id)
    conversations.value = conversations.value.filter((item) => item.id !== conversation.id)
    if (activeConversationId.value === conversation.id) startNewConversation()
  } catch (error) {
    historyError.value = getErrorMessage(error, '删除失败，请稍后重试')
  }
}

// ---------------------------------------------------------------------------
// 消息操作：复制 / 点赞点踩 / 政策抽屉 / 输入框
// ---------------------------------------------------------------------------

function fallbackCopy(text: string): void {
  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.setAttribute('readonly', '')
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  document.body.appendChild(textarea)
  textarea.select()
  try {
    document.execCommand('copy')
  } catch {
    // 复制失败不阻塞页面
  }
  document.body.removeChild(textarea)
}

async function copyMessage(message: UiMessage): Promise<void> {
  if (!message.content) return
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(message.content)
    } else {
      fallbackCopy(message.content)
    }
  } catch {
    // 无剪贴板权限 / 非安全上下文：退回 textarea + execCommand
    fallbackCopy(message.content)
  }
  copiedKey.value = message.key
  window.clearTimeout(copyTimer)
  copyTimer = window.setTimeout(() => {
    copiedKey.value = null
  }, 1600)
}

function toggleFeedback(message: UiMessage, value: 'up' | 'down'): void {
  message.feedback = message.feedback === value ? null : value
}

function openPolicy(docId: string): void {
  activeDocId.value = docId
}

function goInvoice(): void {
  void router.push('/invoice')
}

function resizeInput(): void {
  const element = inputEl.value
  if (!element) return
  element.style.height = 'auto'
  element.style.height = Math.min(element.scrollHeight, 96) + 'px'
}

/**
 * D11-fix3：iOS Safari 关闭键盘后可能仍保留页面上移，focusout/blur 时兜底把文档滚回顶部。
 * AppLayout 也会在 visualViewport 恢复时做同样的事，这里覆盖「键盘关闭但 vv 高度事件没触发」的情况。
 */
function onInputBlur(): void {
  resetDocumentScrollIfNeeded()
}

// ---------------------------------------------------------------------------
// 生命周期
// ---------------------------------------------------------------------------

function handleDesktopChange(event: MediaQueryListEvent): void {
  isDesktop.value = event.matches
  if (event.matches) drawerOpen.value = false
}

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') drawerOpen.value = false
}

let contentResizeObserver: ResizeObserver | null = null

// 流式回答让消息列表高度变化时，iOS 可能趁机滚 document；观察消息容器高度并复位。
watch(messageListEl, (element, previous) => {
  if (!contentResizeObserver) return
  if (previous) contentResizeObserver.unobserve(previous)
  if (element) contentResizeObserver.observe(element)
})

onMounted(() => {
  desktopQuery = window.matchMedia('(min-width: 768px)')
  isDesktop.value = desktopQuery.matches
  desktopQuery.addEventListener('change', handleDesktopChange)
  document.addEventListener('keydown', handleKeydown)
  if (typeof ResizeObserver !== 'undefined') {
    contentResizeObserver = new ResizeObserver(() => {
      resetDocumentScrollIfNeeded()
    })
    if (messageListEl.value) contentResizeObserver.observe(messageListEl.value)
  }
  void refreshConversations(true)
  void nextTick(resizeInput)
})

onBeforeUnmount(() => {
  supersedeCurrentAttempt()
  contentResizeObserver?.disconnect()
  contentResizeObserver = null
  desktopQuery?.removeEventListener('change', handleDesktopChange)
  document.removeEventListener('keydown', handleKeydown)
  window.clearTimeout(copyTimer)
})
</script>

<template>
  <div
    class="chat-panel flex flex-col gap-3 overflow-x-clip md:flex-row md:gap-5"
  >
    <!-- 移动端历史抽屉遮罩 -->
    <div
      v-if="drawerOpen"
      class="fixed inset-0 z-40 bg-scrim/40 md:hidden"
      aria-hidden="true"
      @click="drawerOpen = false"
    />

    <!-- 会话历史：桌面固定 260px 侧栏；移动端从左侧滑出 -->
    <aside
      class="fixed inset-y-0 left-0 z-50 flex w-[80%] max-w-[320px] flex-col rounded-r-card bg-pop shadow-modal transition-transform duration-200 md:static md:z-auto md:w-[260px] md:max-w-none md:translate-x-0 md:rounded-card md:bg-card md:shadow-card"
      :class="drawerOpen ? 'translate-x-0' : '-translate-x-full shadow-none md:translate-x-0 md:shadow-card'"
      :inert="!isDesktop && !drawerOpen"
      :aria-hidden="!isDesktop && !drawerOpen ? 'true' : undefined"
      aria-label="历史会话"
    >
      <div class="flex items-center justify-between gap-2 px-4 pb-2 pt-4">
        <h2 class="text-body font-semibold text-ink">历史会话</h2>
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded-full text-primary transition-colors hover:bg-primary-50"
            aria-label="新建对话"
            title="新建对话"
            @click="startNewConversation"
          >
            <Plus :size="18" />
          </button>
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded-full text-ink-3 transition-colors hover:bg-bg hover:text-ink md:hidden"
            aria-label="关闭历史会话"
            @click="drawerOpen = false"
          >
            <X :size="18" />
          </button>
        </div>
      </div>

      <div class="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
        <div
          v-if="historyLoading"
          class="flex items-center gap-2 px-3 py-4 text-secondary text-ink-3"
        >
          <LoaderCircle :size="16" class="animate-spin" aria-hidden="true" />
          加载中…
        </div>

        <div v-else-if="historyError" class="px-3 py-3">
          <p class="text-caption leading-5 text-ink-3">{{ historyError }}</p>
          <button
            type="button"
            class="mt-2 rounded-full border border-line px-3 py-1 text-caption text-ink-2 hover:bg-bg"
            @click="refreshConversations(true)"
          >
            重试
          </button>
        </div>

        <div
          v-else-if="conversations.length === 0"
          class="flex flex-col items-center gap-2 px-3 py-10 text-center"
        >
          <MessageSquareText :size="22" class="text-ink-3" aria-hidden="true" />
          <p class="text-caption leading-5 text-ink-3">还没有历史会话<br />问第一个问题就会自动保存</p>
        </div>

        <div v-else class="flex flex-col gap-0.5">
          <div v-for="conversation in conversations" :key="conversation.id" class="group relative">
            <button
              type="button"
              class="flex w-full flex-col items-start gap-0.5 rounded-btn px-3 py-2.5 pr-8 text-left transition-colors"
              :class="
                activeConversationId === conversation.id
                  ? 'bg-primary-50'
                  : 'hover:bg-bg focus-visible:bg-bg'
              "
              :disabled="isStreaming"
              @click="openConversation(conversation.id)"
            >
              <span
                class="w-full truncate text-secondary font-medium"
                :class="activeConversationId === conversation.id ? 'text-primary' : 'text-ink'"
              >
                {{ conversation.title || '未命名会话' }}
              </span>
              <span class="text-caption text-ink-3">
                {{ formatConversationTime(conversation.updated_at) }}
              </span>
            </button>
            <button
              type="button"
              class="absolute right-1.5 top-1.5 flex h-7 w-7 items-center justify-center rounded-full text-ink-3 opacity-100 transition-colors hover:bg-card hover:text-warn focus-visible:opacity-100 md:opacity-0 md:group-hover:opacity-100"
              aria-label="删除会话"
              title="删除会话"
              @click.stop="removeConversation(conversation)"
            >
              <Trash2 :size="15" />
            </button>
          </div>
        </div>
      </div>

      <p class="border-t border-line px-4 py-3 text-caption leading-5 text-ink-3">
        仅显示本企业的历史会话
      </p>
    </aside>

    <!-- 对话区 -->
    <section class="flex min-h-0 min-w-0 flex-1 flex-col">
      <!-- 移动端：右上角历史图标（打开抽屉）+ 当前会话标题 -->
      <div class="flex shrink-0 items-center justify-between gap-3 pt-4 md:hidden">
        <p v-if="activeConversationId !== null" class="min-w-0 truncate text-secondary text-ink-2">
          {{ activeConversationTitle }}
        </p>
        <button
          type="button"
          class="-mr-2 ml-auto flex shrink-0 items-center gap-1.5 rounded-full px-3 py-2 text-secondary text-ink-2 transition-colors hover:bg-card hover:text-ink"
          aria-label="历史会话"
          @click="drawerOpen = true"
        >
          <History :size="15" aria-hidden="true" />
          历史
        </button>
      </div>

      <!-- 消息滚动区 -->
      <div
        ref="scroller"
        class="min-h-0 flex-1 overflow-y-auto overflow-x-hidden overscroll-contain px-0.5"
        @scroll.passive="onScroll"
      >
        <div
          v-if="messagesLoading"
          class="flex h-full items-center justify-center gap-2 text-secondary text-ink-3"
        >
          <LoaderCircle :size="18" class="animate-spin" aria-hidden="true" />
          正在加载历史消息…
        </div>

        <div
          v-else-if="messagesError"
          class="flex h-full flex-col items-center justify-center gap-3 px-4 text-center"
        >
          <CircleAlert :size="22" class="text-warn" aria-hidden="true" />
          <p class="text-secondary leading-5 text-ink-2">{{ messagesError }}</p>
          <button
            type="button"
            class="rounded-full border border-line bg-card px-4 py-1.5 text-caption text-ink-2 hover:bg-primary-50 hover:text-primary"
            @click="activeConversationId !== null && openConversation(activeConversationId)"
          >
            重试
          </button>
        </div>

        <!-- 空会话：欢迎语 + 4 个 starter chips -->
        <div
          v-else-if="!hasMessages"
          class="flex min-h-full flex-col items-center justify-center px-1 py-10 text-center"
        >
          <AppLogo :size="48" />
          <h2 class="mt-5 text-card-title text-ink">问问财税问题，或者问问自己的账</h2>
          <div class="mt-10 grid w-full max-w-xl grid-cols-1 gap-3 sm:grid-cols-2">
            <button
              v-for="question in STARTER_QUESTIONS"
              :key="question"
              type="button"
              class="flex items-start gap-3 rounded-btn border border-line bg-card px-4 py-3.5 text-left text-secondary text-ink transition-colors hover:border-primary/40 hover:bg-primary-50 focus-visible:border-primary/40 focus-visible:bg-primary-50"
              @click="send(question)"
            >
              <Sparkles :size="16" class="mt-0.5 shrink-0 text-primary" aria-hidden="true" />
              <span>{{ question }}</span>
            </button>
          </div>
        </div>

        <!-- 消息列表 -->
        <div v-else ref="messageListEl" class="mx-auto w-full min-w-0 max-w-3xl pb-2">
          <template v-for="message in messages" :key="message.key">
            <p
              v-if="message.role === 'user'"
              class="mb-2 mt-5 text-center text-caption text-ink-3"
            >
              {{ formatSeparator(message.createdAt) }}
            </p>
            <div class="mb-3">
              <ChatBubble :role="message.role">
                <template v-if="message.role === 'user'">{{ message.content }}</template>
                <template v-else>
                  <!-- 失败态：友好文案 + 重试 -->
                  <div v-if="message.error" class="rounded-btn bg-warn-50 p-3">
                    <p class="flex items-start gap-2 text-body text-ink">
                      <CircleAlert
                        :size="18"
                        class="mt-0.5 shrink-0 text-warn"
                        aria-hidden="true"
                      />
                      <span>{{ CHAT_ERROR_TEXT }}</span>
                    </p>
                    <button
                      type="button"
                      class="mt-2.5 rounded-full border border-warn-200 bg-card px-3 py-1 text-caption font-medium text-warn transition-colors hover:bg-warn-50"
                      @click="retry(message)"
                    >
                      重试
                    </button>
                  </div>

                  <template v-else>
                    <!-- D4.7：未检索到政策原文时，用灰色「一般性说明」标签替代政策框 -->
                    <div
                      v-if="message.basis === 'general'"
                      class="mb-3 flex items-start gap-1.5 rounded-btn bg-bg px-3 py-2 text-caption leading-5 text-ink-3"
                    >
                      <Info :size="14" class="mt-0.5 shrink-0" aria-hidden="true" />
                      <span>没有找到对应的政策原文，以下是一般做法</span>
                    </div>

                    <div
                      v-else-if="message.basis === 'data'"
                      class="mb-3 flex items-start gap-1.5 rounded-btn bg-primary-50 px-3 py-2 text-caption leading-5 text-primary"
                    >
                      <BookOpen :size="14" class="mt-0.5 shrink-0" aria-hidden="true" />
                      <span>依据：本企业已录入台账（估算数据）</span>
                    </div>

                    <!-- 政策依据：按 doc_id 合并；默认只展开第一个政策，其余折叠成一行 -->
                    <div
                      v-else-if="message.policyGroups.length > 0"
                      class="mb-3 flex flex-col gap-2"
                    >
                      <PolicyCite
                        v-if="message.policyGroups[0]"
                        :title="message.policyGroups[0].title"
                        :sections="message.policyGroups[0].sections"
                        @open="openPolicy(message.policyGroups[0].docId)"
                      />
                      <template v-if="message.policiesExpanded">
                        <PolicyCite
                          v-for="group in message.policyGroups.slice(1)"
                          :key="group.docId"
                          :title="group.title"
                          :sections="group.sections"
                          @open="openPolicy(group.docId)"
                        />
                      </template>
                      <button
                        v-if="message.policyGroups.length > 1"
                        type="button"
                        class="flex items-center gap-1 self-start rounded-full py-0.5 text-caption text-primary transition-colors dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
                        :aria-expanded="message.policiesExpanded"
                        @click="message.policiesExpanded = !message.policiesExpanded"
                      >
                        {{
                          message.policiesExpanded
                            ? '收起依据'
                            : '另有 ' + (message.policyGroups.length - 1) + ' 条依据'
                        }}
                        <ChevronUp v-if="message.policiesExpanded" :size="14" aria-hidden="true" />
                        <ChevronDown v-else :size="14" aria-hidden="true" />
                      </button>
                    </div>

                    <!-- 首 token 之前：3 个跳动点 -->
                    <div
                      v-if="message.thinking"
                      class="flex items-center gap-1.5 py-1.5"
                      role="status"
                      aria-label="AI 正在输入"
                    >
                      <span
                        v-for="dot in 3"
                        :key="dot"
                        class="h-2 w-2 animate-bounce rounded-full bg-ink-3"
                        :style="{ animationDelay: (dot - 1) * 0.16 + 's' }"
                      />
                    </div>

                    <template v-else>
                      <StreamText
                        v-if="message.content"
                        :content="message.content"
                        :streaming="message.streaming"
                        :refs="message.dataRefs?.map((item) => item.ref)"
                      />
                      <DataRefCard v-if="message.dataRefs?.length" :items="message.dataRefs" />
                      <p v-if="message.stopped" class="mt-1 text-caption text-ink-3">
                        已停止生成
                      </p>
                    </template>

                    <!-- 免责声明 + 操作行：生成结束后出现 -->
                    <div
                      v-if="!message.streaming && !message.thinking"
                      class="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-2.5"
                    >
                      <p class="text-caption text-ink-3">仅供参考，以主管税务机关为准</p>
                      <div class="flex items-center gap-0.5">
                        <button
                          type="button"
                          class="flex h-7 w-7 items-center justify-center rounded-full transition-colors hover:bg-bg"
                          :class="copiedKey === message.key ? 'text-primary' : 'text-ink-3'"
                          aria-label="复制回答"
                          :title="copiedKey === message.key ? '已复制' : '复制回答'"
                          @click="copyMessage(message)"
                        >
                          <Check v-if="copiedKey === message.key" :size="16" />
                          <Copy v-else :size="16" />
                        </button>
                        <button
                          type="button"
                          class="flex h-7 w-7 items-center justify-center rounded-full transition-colors hover:bg-bg"
                          :class="
                            message.feedback === 'up'
                              ? 'text-primary'
                              : 'text-ink-3 hover:text-ink-2'
                          "
                          aria-label="回答有帮助"
                          :aria-pressed="message.feedback === 'up'"
                          @click="toggleFeedback(message, 'up')"
                        >
                          <ThumbsUp :size="16" />
                        </button>
                        <button
                          type="button"
                          class="flex h-7 w-7 items-center justify-center rounded-full transition-colors hover:bg-bg"
                          :class="
                            message.feedback === 'down'
                              ? 'text-primary'
                              : 'text-ink-3 hover:text-ink-2'
                          "
                          aria-label="回答没帮助"
                          :aria-pressed="message.feedback === 'down'"
                          @click="toggleFeedback(message, 'down')"
                        >
                          <ThumbsDown :size="16" />
                        </button>
                      </div>
                    </div>
                  </template>
                </template>
              </ChatBubble>
            </div>
          </template>
        </div>
      </div>

      <!-- 输入区 -->
      <div class="chat-input shrink-0 pt-3">
        <!-- 追问 chips：「你还可以问」+ 3 个问题 -->
        <div v-if="showSuggestions" class="mx-auto mb-2 w-full max-w-3xl">
          <div class="flex flex-wrap items-center gap-2">
            <span class="shrink-0 text-caption text-ink-3">你还可以问</span>
            <button
              v-for="item in suggestions"
              :key="item"
              type="button"
              class="rounded-full border border-primary/40 bg-card px-3 py-1.5 text-secondary text-primary transition-colors hover:bg-primary-50 focus-visible:bg-primary-50"
              @click="send(item)"
            >
              {{ item }}
            </button>
          </div>
        </div>

        <form class="mx-auto flex w-full min-w-0 max-w-3xl items-end gap-2" @submit.prevent="send()">
          <div
            class="flex min-w-0 flex-1 items-end gap-1 rounded-btn border border-line bg-card px-2 py-1.5 transition-colors focus-within:border-primary"
          >
            <textarea
              ref="inputEl"
              v-model="input"
              rows="1"
              class="max-h-24 min-h-[24px] w-full flex-1 resize-none bg-transparent px-1.5 py-1 text-body text-ink placeholder:text-ink-4 focus:outline-none"
              placeholder="说说你的财税问题…"
              aria-label="财税问题输入框"
              @keydown.enter.exact.prevent="send()"
              @input="resizeInput"
              @blur="onInputBlur"
            />
            <button
              type="button"
              class="flex h-9 w-9 shrink-0 items-center justify-center rounded-btn text-ink-3 transition-colors hover:bg-bg hover:text-primary"
              aria-label="拍照识别发票"
              title="拍照识别发票"
              @click="goInvoice"
            >
              <Camera :size="20" />
            </button>
          </div>

          <button
            v-if="isStreaming"
            type="button"
            class="flex h-12 w-12 shrink-0 items-center justify-center rounded-btn bg-primary-500 text-white transition-colors hover:bg-primary-600"
            aria-label="停止"
            title="停止"
            @click="stop"
          >
            <Square :size="16" fill="currentColor" aria-hidden="true" />
          </button>
          <button
            v-else
            type="submit"
            class="flex h-12 w-12 shrink-0 items-center justify-center rounded-btn bg-primary-500 text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:bg-line disabled:text-ink-4"
            aria-label="发送"
            :disabled="!canSend"
          >
            <ArrowUp :size="20" aria-hidden="true" />
          </button>
        </form>
      </div>
    </section>

    <!-- 政策原文抽屉 -->
    <PolicyDrawer :doc-id="activeDocId" @close="activeDocId = null" />
  </div>
</template>

<style scoped>
/*
 * D11-fix3：手机端聊天页高度 = 可见视口 - 移动端顶栏(44px) - TabBar（键盘打开时为 0，
 * 由 AppLayout 写入 --app-tabbar）。只有消息列表内部滚动，输入区贴在面板底部，
 * 键盘打开时正好位于键盘上方；桌面端保持原来的 calc(100dvh - 128px)。
 */
.chat-panel {
  height: calc(var(--app-vh, 100dvh) - var(--app-topbar, 44px) - var(--app-tabbar, 0px));
  min-height: 0;
  overflow: hidden;
}

/*
 * D41：手机端输入区下方留出空间——底栏中间的「记账」圆按钮高出底栏 24px（AppTabBar -mt-6），
 * 不留空会压住输入框。底栏显示时（--app-tabbar > 0）留 32px，键盘打开底栏隐藏时只留 12px。
 */
.chat-input {
  padding-bottom: clamp(12px, var(--app-tabbar, 0px), 32px);
}

@media (min-width: 768px) {
  .chat-input {
    padding-bottom: 0;
  }

  .chat-panel {
    height: calc(100dvh - 128px);
    overflow: visible;
  }
}
</style>
