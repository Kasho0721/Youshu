import http from './http'

/** 纳税人类型：small = 小规模纳税人，general = 一般纳税人 */
export type TaxpayerType = 'small' | 'general'

/** 经营主体类型：company = 公司（有限公司），individual_business = 个体工商户 */
export type EntityType = 'company' | 'individual_business'

/** D20：城建税档次（企业所在地类型） */
export type CityTier = 'urban' | 'county' | 'other'

/** D21：小规模纳税人增值税申报周期 */
export type VatFilingPeriod = 'quarter' | 'month'

/** D31：报销明细默认费用大类 */
export type DefaultExpenseGroup = '管理费用' | '销售费用'

export interface Credentials {
  username: string
  password: string
}

export interface TokenResponse {
  access_token: string
  token_type: string
}

export interface Company {
  id: number
  user_id: number
  name: string
  short_name: string
  taxpayer_type: TaxpayerType
  industry: string
  region: string
  /** D20：城建税档次；旧数据可能为空，后端按地区文本回退 */
  city_tier?: CityTier | '' | null
  /** D21：增值税申报周期（仅小规模纳税人可选，默认按季） */
  vat_filing_period?: VatFilingPeriod | null
  /** 统一社会信用代码（18 位 [0-9A-Z]），用于判断发票收支方向；可为空 */
  tax_id: string | null
  /** D8：经营主体类型（后端旧数据/旧接口可能没有，前端按 company 兜底） */
  entity_type?: EntityType | null
  /** D8：从业人数（选填，用于小型微利企业判断） */
  employee_count?: number | null
  /** D8：资产总额（元，选填，用于小型微利企业判断） */
  total_assets?: number | null
  /** D31：是否启用报销明细（旧后端可能没有，按关闭处理） */
  reimbursement_detail_enabled?: boolean
  /** D31：报销明细默认费用大类 */
  default_expense_group?: DefaultExpenseGroup | null
  created_at: string
  updated_at: string
}

/** D19：协议同意状态（后端 /api/me 的 consent 字段） */
export interface ConsentInfo {
  /** 当前版本与用户已同意版本不一致（含旧用户 null）→ true */
  required: boolean
  version: string | null
  agreed_at: string | null
}

export interface User {
  id: number
  username: string
  company: Company | null
  /** D19：旧后端可能没有该字段；缺省按无需再次同意处理 */
  consent?: ConsentInfo | null
}

/** PUT /api/company 请求体 */
export interface CompanyPayload {
  name: string
  short_name: string
  taxpayer_type: TaxpayerType
  industry: string
  region: string
  /** D20：城建税档次；空字符串表示未知 */
  city_tier?: CityTier | ''
  /** D21：增值税申报周期（小规模纳税人按季/按月） */
  vat_filing_period?: VatFilingPeriod
  /** 统一社会信用代码（选填，18 位 [0-9A-Z]） */
  tax_id?: string
  /** D8：经营主体类型（选填，默认 company） */
  entity_type?: EntityType
  /** D8：从业人数（选填） */
  employee_count?: number | null
  /** D8：资产总额（元，选填） */
  total_assets?: number | null
  /** D31：报销明细开关与默认费用大类 */
  reimbursement_detail_enabled?: boolean
  default_expense_group?: DefaultExpenseGroup
}

export interface RegisterPayload extends Credentials {
  agree: boolean
  terms_version: string
}

/** POST /api/auth/register（D19：必须同意当前版本协议，前端随注册请求提交） */
export async function register(payload: RegisterPayload): Promise<TokenResponse> {
  const { data } = await http.post<TokenResponse>('/auth/register', payload)
  return data
}

/** POST /api/auth/login */
export async function login(payload: Credentials): Promise<TokenResponse> {
  const { data } = await http.post<TokenResponse>('/auth/login', payload)
  return data
}

/** POST /api/auth/demo-login：路演演示入口，凭密钥登录演示账号 */
export async function demoLogin(key: string): Promise<TokenResponse> {
  const { data } = await http.post<TokenResponse>('/auth/demo-login', { key })
  return data
}

/** GET /api/me */
export async function getMe(): Promise<User> {
  const { data } = await http.get<User>('/me')
  return data
}

/** POST /api/me/consent：同意当前版本的协议（幂等）。 */
export async function acceptConsent(termsVersion: string): Promise<void> {
  await http.post('/me/consent', { terms_version: termsVersion })
}

/** PUT /api/company（没有则创建，已存在则更新） */
export async function saveCompany(payload: CompanyPayload): Promise<Company> {
  const { data } = await http.put<Company>('/company', payload)
  return data
}
