<script setup lang="ts">
import MarkdownIt from 'markdown-it'
import cjkFriendly from 'markdown-it-cjk-friendly'
import { computed } from 'vue'

/**
 * 流式 Markdown 渲染：
 * - html: false，防止模型输出注入 HTML / XSS；
 * - linkify: true，自动识别链接；
 * - markdown-it-cjk-friendly：修复 CommonMark 在中文语境下「**减按1%**征收」「按**1%**」
 *   等收尾标记不生效、把裸 ** 原样显示的问题（提示词要求模型加粗金额/税率，场景很常见）；
 * - streaming 时在正文末尾显示闪烁光标。
 */
const props = withDefaults(
  defineProps<{
    content: string
    streaming?: boolean
    /** 按卡片顺序排列的有效引用；undefined 表示还未收到引用列表。 */
    refs?: string[]
    /** 抽屉等紧凑场景使用小一号字号 */
    compact?: boolean
  }>(),
  { streaming: false, compact: false },
)

const md = new MarkdownIt({ html: false, linkify: true }).use(cjkFriendly)

// 在 Markdown 行内解析时识别引用，避免把模型文本当作 HTML。
const dataRefMarker = /\[(L\d+)\]/y
md.inline.ruler.before('link', 'data_ref', (state, silent) => {
  if (state.src[state.pos] !== '[') return false
  dataRefMarker.lastIndex = state.pos
  const match = dataRefMarker.exec(state.src)
  if (!match?.[1] || dataRefMarker.lastIndex > state.posMax) return false

  if (!silent) {
    const refs = props.refs
    const index = refs?.indexOf(match[1]) ?? -1
    if (refs === undefined || index >= 0) {
      state.push('data_ref', 'sup', 0).content = refs === undefined ? '·' : String(index + 1)
    }
  }
  state.pos = dataRefMarker.lastIndex
  return true
})
md.renderer.rules.data_ref = (tokens, index) =>
  `<sup class="d4-ref">${md.utils.escapeHtml(tokens[index]?.content ?? '')}</sup>`

// 外链新窗口打开，避免离开当前问答页
md.renderer.rules.link_open = (tokens, index, options, _env, self) => {
  const token = tokens[index]
  if (token) {
    token.attrSet('target', '_blank')
    token.attrSet('rel', 'noopener noreferrer')
  }
  return self.renderToken(tokens, index, options)
}

// FIX-2：宽表格在气泡内部横向滚动，不能把整个聊天页撑宽。
// markdown-it 直接输出 <table>，这里在渲染阶段包一层 d4-md-table-wrap。
const defaultTableOpen = md.renderer.rules.table_open
md.renderer.rules.table_open = (tokens, index, options, env, self) => {
  const openHtml = defaultTableOpen
    ? defaultTableOpen(tokens, index, options, env, self)
    : self.renderToken(tokens, index, options)
  return '<div class="d4-md-table-wrap">' + openHtml
}

const defaultTableClose = md.renderer.rules.table_close
md.renderer.rules.table_close = (tokens, index, options, env, self) => {
  const closeHtml = defaultTableClose
    ? defaultTableClose(tokens, index, options, env, self)
    : self.renderToken(tokens, index, options)
  return closeHtml + '</div>'
}

const CURSOR_HTML = '<span class="d4-cursor" aria-hidden="true"></span>'

const rendered = computed(() => {
  const html = md.render(props.content)
  if (!props.streaming) return html
  // 把光标插进最后一个段落内部，保证它紧跟在文字末尾而不是另起一行
  const lastParagraph = html.lastIndexOf('</p>')
  if (lastParagraph !== -1) {
    return `${html.slice(0, lastParagraph)}${CURSOR_HTML}${html.slice(lastParagraph)}`
  }
  return html + CURSOR_HTML
})
</script>

<template>
  <div class="d4-md-body" :class="{ 'd4-md-body--compact': compact }">
    <div v-html="rendered" />
  </div>
</template>

<style>
/* v-html 内容没有 scoped 标记，这里用全局的 d4- 前缀类名统一维护回答区的 markdown 样式。 */
.d4-md-body {
  min-width: 0;
  max-width: 100%;
  overflow-wrap: anywhere;
  word-break: break-word;
  font-size: 15px;
  line-height: 22px;
  color: rgb(var(--c-ink));
}

.d4-md-body > div {
  min-width: 0;
  max-width: 100%;
}

.d4-md-body--compact {
  font-size: 14px;
  line-height: 22px;
}

.d4-md-body > div > :first-child {
  margin-top: 0;
}

.d4-md-body > div > :last-child {
  margin-bottom: 0;
}

.d4-md-body p {
  margin: 8px 0;
}

.d4-md-body h1,
.d4-md-body h2,
.d4-md-body h3,
.d4-md-body h4 {
  margin: 14px 0 6px;
  font-weight: 600;
  line-height: 1.4;
  color: rgb(var(--c-ink));
}

.d4-md-body h1 {
  font-size: 17px;
}

.d4-md-body h2 {
  font-size: 16px;
}

.d4-md-body h3,
.d4-md-body h4 {
  font-size: 15px;
}

.d4-md-body strong {
  font-weight: 600;
  color: rgb(var(--c-primary));
}

.d4-md-body ul,
.d4-md-body ol {
  margin: 8px 0;
  padding-left: 1.3em;
}

.d4-md-body ul {
  list-style: disc;
}

.d4-md-body ol {
  list-style: decimal;
}

.d4-md-body li {
  margin: 2px 0;
}

.d4-md-body code {
  border-radius: 6px;
  background: rgb(var(--c-bg));
  padding: 1px 4px;
  font-size: 0.92em;
}

.d4-md-body pre {
  margin: 8px 0;
  max-width: 100%;
  overflow-x: auto;
  border-radius: 12px;
  background: rgb(var(--c-bg));
  padding: 10px 12px;
  -webkit-overflow-scrolling: touch;
}

.d4-md-body pre code {
  background: transparent;
  padding: 0;
}

.d4-md-body blockquote {
  margin: 8px 0;
  border-left: 3px solid rgb(var(--c-line));
  padding-left: 12px;
  color: rgb(var(--c-ink-2));
}

.d4-md-body a {
  color: rgb(var(--c-primary));
  text-decoration: underline;
  text-underline-offset: 2px;
}

.d4-md-body hr {
  margin: 12px 0;
  border: 0;
  border-top: 1px solid rgb(var(--c-line));
}

/* 表格外层容器：宽度不超过气泡，内容更宽时在容器内横向滚动 */
.d4-md-table-wrap {
  margin: 8px 0;
  max-width: 100%;
  overflow-x: auto;
  overscroll-behavior-x: contain;
  -webkit-overflow-scrolling: touch;
}

.d4-md-table-wrap table {
  margin: 0;
  width: max-content;
  min-width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.d4-md-body th,
.d4-md-body td {
  border: 1px solid rgb(var(--c-line));
  padding: 4px 8px;
  text-align: left;
}

.d4-ref {
  @apply ml-0.5 inline-block min-w-[1em] rounded bg-primary-50 px-0.5 text-center font-semibold text-primary;
  font-size: 0.7em;
  line-height: 1.2;
}

.d4-cursor {
  display: inline-block;
  width: 2px;
  height: 15px;
  margin-left: 2px;
  vertical-align: -2px;
  background: rgb(var(--c-primary));
  animation: d4-blink 1s step-end infinite;
}

@keyframes d4-blink {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0;
  }
}
</style>
