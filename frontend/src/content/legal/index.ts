import privacyRaw from './privacy.md?raw'
import termsRaw from './terms.md?raw'
import {
  LEGAL_CONTACT,
  LEGAL_OPERATOR,
  LEGAL_UPDATED,
  LEGAL_VERSION,
} from './config'

/**
 * D19：用户协议 / 隐私政策文本。
 *
 * - terms.md / privacy.md 与 docs/legal/*.zh.md 逐字节一致（不要改写、不要缩短）；
 * - 这里只替换 {{version}} / {{updated}} / {{operator}} / {{contact}} 占位符；
 * - 渲染由 LegalView 复用现有 markdown-it（html:false）的 StreamText 完成。
 */
export type LegalDocKey = 'terms' | 'privacy'

export interface LegalDocument {
  key: LegalDocKey
  title: string
  version: string
  updated: string
  operator: string
  contact: string
  /** 已替换占位符的 Markdown 原文 */
  markdown: string
}

const TITLES: Record<LegalDocKey, string> = {
  terms: '用户协议',
  privacy: '隐私政策',
}

const CACHE = new Map<LegalDocKey, LegalDocument>()

function replacePlaceholders(text: string): string {
  return text
    .split('{{version}}')
    .join(LEGAL_VERSION)
    .split('{{updated}}')
    .join(LEGAL_UPDATED)
    .split('{{operator}}')
    .join(LEGAL_OPERATOR)
    .split('{{contact}}')
    .join(LEGAL_CONTACT)
}

export function getLegalDocument(key: LegalDocKey): LegalDocument {
  const cached = CACHE.get(key)
  if (cached) return cached
  const raw = key === 'terms' ? termsRaw : privacyRaw
  const document: LegalDocument = {
    key,
    title: TITLES[key],
    version: LEGAL_VERSION,
    updated: LEGAL_UPDATED,
    operator: LEGAL_OPERATOR,
    contact: LEGAL_CONTACT,
    markdown: replacePlaceholders(raw),
  }
  CACHE.set(key, document)
  return document
}
