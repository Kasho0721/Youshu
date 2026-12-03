<script setup lang="ts">
import { Building2, CalendarDays, ChevronRight, CircleAlert, FileText, LogOut } from 'lucide-vue-next'
import { storeToRefs } from 'pinia'
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import type { CompanyPayload, DefaultExpenseGroup } from '../api/auth'
import { employeeLabel } from '../api/employees'
import { getErrorMessage } from '../api/http'
import Card from '../components/Card.vue'
import { useEmployees } from '../composables/useEmployees'
import { LEGAL_CONTACT } from '../content/legal/config'
import { parseRegion } from '../data/regions'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const { user, company } = storeToRefs(auth)

/**
 * 体检/税额判断依赖的企业资料字段（与后端 check13 + 数据完整度口径一致）：
 * tax_id / industry / employee_count / total_assets。缺任意一项就在设置页显示 CTA 卡。
 */
const PROFILE_FIELDS = [
  { key: 'tax_id', label: '统一社会信用代码' },
  { key: 'industry', label: '所属行业' },
  { key: 'city_tier', label: '企业所在地类型' },
  { key: 'employee_count', label: '从业人数' },
  { key: 'total_assets', label: '资产总额' },
] as const

type ProfileFieldKey = (typeof PROFILE_FIELDS)[number]['key']

function isProfileFieldMissing(key: ProfileFieldKey): boolean {
  const value = company.value
  if (!value) return false
  switch (key) {
    case 'tax_id':
      return !(value.tax_id ?? '').trim()
    case 'industry':
      return !(value.industry ?? '').trim()
    case 'city_tier':
      return !(value.city_tier ?? '').trim()
    case 'employee_count':
      return value.employee_count === null || value.employee_count === undefined
    case 'total_assets':
      return value.total_assets === null || value.total_assets === undefined
    default:
      return false
  }
}

const missingProfileFields = computed(() =>
  PROFILE_FIELDS.filter((field) => isProfileFieldMissing(field.key)),
)
const missingProfileLabels = computed(() => missingProfileFields.value.map((field) => field.label))
const firstMissingProfileField = computed(() => missingProfileFields.value[0]?.key ?? null)

/** CTA 跳转：带上来源路径和第一个缺失字段，SetupView 会滚动/聚焦/高亮该字段，保存后返回来源页。 */
const setupLink = computed(() => {
  const query: Record<string, string> = { from: route.fullPath }
  if (firstMissingProfileField.value) query.focus = firstMissingProfileField.value
  return { path: '/setup', query }
})

/** FIX-7：agreed_at 是 UTC ISO 字符串；按浏览器本地时区显示日期，避免跨日显示错误。 */
function formatAgreedDate(raw: string | null | undefined): string {
  if (!raw) return ''
  const date = new Date(raw)
  if (Number.isNaN(date.getTime())) return raw.slice(0, 10)
  return (
    date.getFullYear() +
    '-' +
    String(date.getMonth() + 1).padStart(2, '0') +
    '-' +
    String(date.getDate()).padStart(2, '0')
  )
}

/** D19：已同意的协议版本与时间（来自 /api/me 的 consent） */
const consentSummary = computed(() => {
  const consent = user.value?.consent
  const version = consent?.version
  if (!version) return '尚未记录同意版本'
  const agreedDate = formatAgreedDate(consent?.agreed_at)
  return '已同意版本：' + version + (agreedDate ? '（' + agreedDate + '）' : '')
})

const taxpayerLabel = computed(() =>
  company.value?.taxpayer_type === 'general' ? '一般纳税人' : '小规模纳税人',
)

const entityLabel = computed(() =>
  company.value?.entity_type === 'individual_business' ? '个体工商户' : '公司（有限公司）',
)

const CITY_TIER_LABELS: Record<string, string> = {
  urban: '市区',
  county: '县城、镇',
  other: '其他地区',
}
const CITY_TIER_RATES: Record<string, string> = { urban: '7%', county: '5%', other: '1%' }

const VAT_PERIOD_LABELS: Record<string, string> = { quarter: '按季', month: '按月' }

/** D21：只有小规模纳税人才显示增值税申报周期。 */
const vatPeriodSummary = computed(() => {
  if (company.value?.taxpayer_type !== 'small') return ''
  return VAT_PERIOD_LABELS[company.value?.vat_filing_period ?? 'quarter'] ?? '按季'
})

const cityTierSummary = computed(() => {
  const tier = company.value?.city_tier ?? ''
  if (!tier) return '未填写'
  return `${CITY_TIER_LABELS[tier] ?? tier}（城建税率 ${CITY_TIER_RATES[tier] ?? '—'}）`
})

/** D20：设置页分开展示已存的省份 / 城市；手动填写的地区无法拆分时显示原文。 */
const regionRows = computed(() => {
  const parsed = parseRegion(company.value?.region ?? '')
  if (parsed) {
    return [
      { label: '所在省份', value: parsed.province },
      { label: '所在城市', value: parsed.city },
    ]
  }
  return [{ label: '所在地区', value: company.value?.region || '未填写' }]
})

function formatAssets(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '未填写'
  return (
    '¥' +
    value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

const infoRows = computed(() => [
  { label: '用户名', value: user.value?.username ?? '—' },
  { label: '企业全称', value: company.value?.name ?? '—' },
  { label: '企业简称', value: company.value?.short_name ?? '—' },
  { label: '纳税人类型', value: company.value ? taxpayerLabel.value : '—' },
  { label: '经营主体类型', value: company.value ? entityLabel.value : '—' },
  { label: '所属行业', value: company.value?.industry || '未填写' },
  ...regionRows.value,
  { label: '企业所在地类型', value: company.value ? cityTierSummary.value : '—' },
  ...(company.value?.taxpayer_type === 'small'
    ? [{ label: '增值税申报周期', value: vatPeriodSummary.value }]
    : []),
  { label: '统一社会信用代码', value: company.value?.tax_id || '未填写' },
  {
    label: '从业人数',
    value:
      company.value?.employee_count !== null && company.value?.employee_count !== undefined
        ? company.value.employee_count + ' 人'
        : '未填写',
  },
  {
    label: '资产总额',
    value: formatAssets(company.value?.total_assets),
  },
])

function logout(): void {
  auth.logout()
  void router.replace({ name: 'login' })
}

/** 报销人名单：发票按一叠分人报销时，从这里选人；也可在上传、记账时当场新增 */
const { employees, load: loadEmployees, add: addEmployee } = useEmployees()
const employeeName = ref('')
const employeeNo = ref('')
const employeeSaving = ref(false)
const employeeError = ref('')
const employeeLoadError = ref('')

// ---------------------------------------------------------------------------
// D31：报销明细设置（企业开关 + 默认费用大类）
// ---------------------------------------------------------------------------
const reimbursementEnabled = computed(
  () => company.value?.reimbursement_detail_enabled === true,
)
const defaultExpenseGroup = computed<DefaultExpenseGroup>(() =>
  company.value?.default_expense_group === '销售费用' ? '销售费用' : '管理费用',
)
const reimbursementSaving = ref(false)
const reimbursementError = ref('')
const reimbursementNotice = ref('')

/** PUT /api/company 需要完整企业资料：用 /api/me 里的当前值组装，只改两个报销明细字段。 */
async function saveReimbursementSettings(
  enabled: boolean,
  group: DefaultExpenseGroup,
): Promise<void> {
  const current = company.value
  if (!current || reimbursementSaving.value) return
  reimbursementSaving.value = true
  reimbursementError.value = ''
  reimbursementNotice.value = ''
  try {
    const payload: CompanyPayload = {
      name: current.name,
      short_name: current.short_name,
      taxpayer_type: current.taxpayer_type,
      industry: current.industry,
      region: current.region,
      tax_id: current.tax_id ?? '',
      city_tier: current.city_tier ?? '',
      vat_filing_period: current.vat_filing_period ?? undefined,
      entity_type: current.entity_type ?? 'company',
      employee_count: current.employee_count ?? null,
      total_assets: current.total_assets ?? null,
      reimbursement_detail_enabled: enabled,
      default_expense_group: group,
    }
    await auth.saveCompany(payload)
    reimbursementNotice.value = '已保存'
  } catch (error) {
    reimbursementError.value = getErrorMessage(error, '保存失败，请稍后重试')
  } finally {
    reimbursementSaving.value = false
  }
}

function toggleReimbursement(event: Event): void {
  const checked = (event.target as HTMLInputElement).checked
  void saveReimbursementSettings(checked, defaultExpenseGroup.value)
}

function changeDefaultExpenseGroup(event: Event): void {
  const value = (event.target as HTMLSelectElement).value as DefaultExpenseGroup
  void saveReimbursementSettings(reimbursementEnabled.value, value)
}

async function submitEmployee(): Promise<void> {
  if (employeeSaving.value) return
  if (!employeeName.value.trim()) {
    employeeError.value = '请填写姓名'
    return
  }
  employeeSaving.value = true
  employeeError.value = ''
  try {
    await addEmployee(employeeName.value, employeeNo.value)
    employeeName.value = ''
    employeeNo.value = ''
  } catch (error) {
    employeeError.value = getErrorMessage(error, '添加失败，请稍后重试')
  } finally {
    employeeSaving.value = false
  }
}

onMounted(() => {
  void loadEmployees(true).catch(() => {
    employeeLoadError.value = '报销人名单加载失败，请稍后刷新'
  })
})
</script>

<template>
  <div class="grid gap-4 md:grid-cols-2 md:gap-5">
    <!-- 当前用户 / 企业信息 -->
    <Card title="账号与企业信息">
      <dl class="flex flex-col">
        <div
          v-for="row in infoRows"
          :key="row.label"
          class="flex items-start justify-between gap-4 border-b border-line py-3 first:pt-0 last:border-b-0 last:pb-0"
        >
          <dt class="shrink-0 text-secondary text-ink-2">{{ row.label }}</dt>
          <dd class="min-w-0 break-all text-right text-secondary font-medium text-ink">
            {{ row.value }}
          </dd>
        </div>
      </dl>
      <!-- FIX-4：资料缺失时显示明确的 CTA 卡（整卡可点，移动端按钮整行） -->
      <RouterLink
        v-if="missingProfileFields.length > 0"
        :to="setupLink"
        class="group mt-3 flex flex-col gap-3 rounded-btn border border-warn-200 bg-warn-50 p-4 transition-colors hover:border-warn-500/70 hover:bg-warn-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-warn-500/50 md:flex-row md:items-center md:gap-4"
        aria-label="完善企业资料，前往企业设置"
      >
        <span
          class="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-card text-warn"
        >
          <CircleAlert :size="20" aria-hidden="true" />
        </span>
        <span class="min-w-0 flex-1">
          <span class="block text-body font-semibold text-ink">补全企业资料，税额估算更准</span>
          <span class="mt-0.5 block text-secondary leading-5 text-ink-2">
            还差：{{ missingProfileLabels.join('、') }}
          </span>
        </span>
        <span
          class="flex w-full shrink-0 items-center justify-center gap-1 rounded-btn bg-warn-700 px-4 py-2 text-secondary font-medium text-white transition-colors group-hover:bg-warn-800 md:w-auto"
        >
          点击这里完善
          <ChevronRight :size="15" aria-hidden="true" />
        </span>
      </RouterLink>
    </Card>

    <div class="flex flex-col gap-4 md:gap-5">
      <!-- 移动端「我的」页入口 -->
      <Card title="快捷入口">
        <div class="flex flex-col gap-2">
          <RouterLink
            to="/calendar"
            class="flex items-center gap-3 rounded-btn border border-line bg-bg px-4 py-3 transition-colors hover:border-warn-200 hover:bg-warn-50"
          >
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-warn-50 text-warn">
              <CalendarDays :size="18" />
            </span>
            <span class="min-w-0 flex-1">
              <span class="block text-body text-ink">申报日历</span>
              <span class="block text-caption text-ink-3">申报截止日</span>
            </span>
            <ChevronRight :size="18" class="shrink-0 text-ink-3" />
          </RouterLink>

          <RouterLink
            to="/setup"
            class="flex items-center gap-3 rounded-btn border border-line bg-bg px-4 py-3 transition-colors hover:border-primary/40 hover:bg-primary-50/60"
          >
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-primary-50 text-primary">
              <Building2 :size="18" />
            </span>
            <span class="min-w-0 flex-1">
              <span class="block text-body text-ink">修改企业资料</span>
              <span class="block text-caption text-ink-3">名称、纳税人类型等</span>
            </span>
            <ChevronRight :size="18" class="shrink-0 text-ink-3" />
          </RouterLink>
        </div>
      </Card>

      <!-- D19：协议与隐私（链接新标签打开，保留当前设置页） -->
      <Card title="报销人名单">
        <p class="text-caption leading-5 text-ink-3">
          上传发票前选好报销人，台账里就能看到每个人报了多少。
        </p>
        <ul v-if="employees.length > 0" class="mt-3 flex flex-wrap gap-2" aria-label="报销人">
          <li
            v-for="employee in employees"
            :key="employee.id"
            class="rounded-full bg-bg px-3 py-1 text-secondary text-ink"
          >
            {{ employeeLabel(employee) }}
          </li>
        </ul>
        <p v-else class="mt-3 text-secondary text-ink-3">{{ employeeLoadError || '还没有报销人' }}</p>
        <form class="mt-3 grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]" @submit.prevent="submitEmployee">
          <input
            id="settings-employee-name"
            v-model="employeeName"
            type="text"
            maxlength="32"
            placeholder="姓名"
            aria-label="报销人姓名"
            class="h-10 min-w-0 rounded-btn border border-line bg-bg px-3 text-body text-ink focus:border-primary focus:outline-none"
          />
          <input
            id="settings-employee-no"
            v-model="employeeNo"
            type="text"
            maxlength="32"
            placeholder="工号（可不填）"
            aria-label="报销人工号"
            class="h-10 min-w-0 rounded-btn border border-line bg-bg px-3 text-body text-ink focus:border-primary focus:outline-none"
          />
          <button
            type="submit"
            class="h-10 rounded-btn bg-primary-500 px-4 text-body font-medium text-white disabled:opacity-60"
            :disabled="employeeSaving"
          >
            {{ employeeSaving ? '添加中…' : '添加' }}
          </button>
        </form>
        <p v-if="employeeError" class="mt-2 text-caption text-warn" role="alert">{{ employeeError }}</p>
      </Card>

      <!-- D31：报销明细开关与默认费用大类 -->
      <Card title="报销明细">
        <div class="flex items-start justify-between gap-3">
          <div class="min-w-0">
            <p class="text-body font-medium text-ink">启用报销明细</p>
            <p class="mt-1 text-caption leading-5 text-ink-3">
              开启后，支出可以细分到差旅费、住宿费等，台账里也能按明细筛选。
            </p>
          </div>
          <input
            type="checkbox"
            role="switch"
            :checked="reimbursementEnabled"
            :disabled="reimbursementSaving"
            aria-label="启用报销明细"
            data-reimbursement-switch
            class="mt-0.5 h-5 w-5 shrink-0 accent-primary disabled:cursor-not-allowed disabled:opacity-60"
            @change="toggleReimbursement"
          />
        </div>

        <label class="mt-3 flex flex-col gap-1">
          <span class="text-secondary text-ink-2">默认费用大类</span>
          <select
            :value="defaultExpenseGroup"
            :disabled="reimbursementSaving"
            aria-label="默认费用大类"
            class="h-10 w-full rounded-btn border border-line bg-bg px-2 text-secondary text-ink disabled:cursor-not-allowed disabled:opacity-60"
            @change="changeDefaultExpenseGroup"
          >
            <option value="管理费用">管理费用</option>
            <option value="销售费用">销售费用</option>
          </select>
        </label>

        <p
          v-if="reimbursementError"
          class="mt-2 rounded-btn bg-warn-50 px-3 py-2 text-caption text-warn"
          role="alert"
        >
          {{ reimbursementError }}
        </p>
        <p v-else-if="reimbursementNotice" class="mt-2 text-caption text-success" role="status">
          {{ reimbursementNotice }}
        </p>
      </Card>

      <Card title="协议与隐私">
        <div class="flex flex-col gap-2">
          <a
            href="/legal/terms"
            target="_blank"
            rel="noopener noreferrer"
            class="flex items-center gap-3 rounded-btn border border-line bg-bg px-4 py-3 transition-colors hover:border-primary/40 hover:bg-primary-50/60"
          >
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-primary-50 text-primary">
              <FileText :size="18" />
            </span>
            <span class="min-w-0 flex-1 text-body text-ink">用户协议</span>
            <ChevronRight :size="18" class="shrink-0 text-ink-3" />
          </a>
          <a
            href="/legal/privacy"
            target="_blank"
            rel="noopener noreferrer"
            class="flex items-center gap-3 rounded-btn border border-line bg-bg px-4 py-3 transition-colors hover:border-primary/40 hover:bg-primary-50/60"
          >
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-primary-50 text-primary">
              <FileText :size="18" />
            </span>
            <span class="min-w-0 flex-1 text-body text-ink">隐私政策</span>
            <ChevronRight :size="18" class="shrink-0 text-ink-3" />
          </a>
        </div>
        <p class="mt-3 text-caption leading-5 text-ink-3">{{ consentSummary }}</p>
        <p class="mt-1 text-caption leading-5 text-ink-3">
          如需导出或注销账号，请联系：{{ LEGAL_CONTACT }}
        </p>
      </Card>

      <Card title="账号操作">
        <button
          type="button"
          class="flex w-full items-center justify-center gap-2 rounded-btn border border-line px-4 py-3 text-body text-ink-2 transition-colors hover:border-warn-200 hover:bg-warn-50 hover:text-warn"
          @click="logout"
        >
          <LogOut :size="18" />
          退出登录
        </button>
        <p class="mt-3 text-center text-caption text-ink-3">
          退出后需要重新登录才能查看企业数据
        </p>
      </Card>
    </div>
  </div>
</template>
