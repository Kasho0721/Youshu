<script setup lang="ts">
import { ChevronDown, CircleAlert } from 'lucide-vue-next'
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { getErrorMessage } from '../api/http'
import type { CityTier, EntityType, TaxpayerType, VatFilingPeriod } from '../api/auth'
import AppLogo from '../components/AppLogo.vue'
import { REGIONS, buildRegion, isMunicipality, parseRegion } from '../data/regions'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

const industries = [
  '批发零售',
  '餐饮住宿',
  '居民服务',
  '信息技术',
  '制造加工',
  '建筑装饰',
  '运输物流',
  '文化教育',
  '其他',
]

const taxpayerOptions: { value: TaxpayerType; label: string }[] = [
  { value: 'small', label: '小规模纳税人' },
  { value: 'general', label: '一般纳税人' },
]

const form = reactive({
  name: '',
  short_name: '',
  taxpayer_type: 'small' as TaxpayerType,
  entity_type: 'company' as EntityType,
  industry: '',
  region: '',
  city_tier: 'urban' as CityTier,
  vat_filing_period: 'quarter' as VatFilingPeriod,
  tax_id: '',
  // 注意：<input type="number"> 的 v-model 会被 Vue 自动转成 number，这里类型同时接受 string/number
  employee_count: '' as string | number,
  total_assets: '' as string | number,
})

const cityTierOptions: { value: CityTier; label: string; rate: string }[] = [
  { value: 'urban', label: '市区（含直辖市城区）', rate: '7%' },
  { value: 'county', label: '县城、镇', rate: '5%' },
  { value: 'other', label: '其他地区', rate: '1%' },
]
const vatPeriodOptions: { value: VatFilingPeriod; label: string }[] = [
  { value: 'quarter', label: '按季申报（默认）' },
  { value: 'month', label: '按月申报' },
]
const cityTierRate = computed(
  () => cityTierOptions.find((item) => item.value === form.city_tier)?.rate ?? '7%',
)

/** D20：省市两级选择；城市不在列表时切到手动填写。 */
const regionMode = ref<'select' | 'manual'>('select')
const regionProvince = ref('')
const regionCity = ref('')
const tierTouched = ref(false)

const cityOptions = computed(
  () => REGIONS.find((item) => item.name === regionProvince.value)?.cities ?? [],
)

function normalizeCityTier(value: string | null | undefined): CityTier {
  return value === 'county' || value === 'other' ? value : 'urban'
}

function onProvinceChange(): void {
  regionCity.value = isMunicipality(regionProvince.value) ? regionProvince.value : ''
  if (!tierTouched.value) form.city_tier = 'urban'
}

function onCityChange(): void {
  if (!tierTouched.value) form.city_tier = 'urban'
}

function markTierTouched(): void {
  tierTouched.value = true
}

function switchToManualRegion(): void {
  form.region = buildRegion(regionProvince.value, regionCity.value)
  regionMode.value = 'manual'
}

function switchToRegionList(): void {
  const parsed = parseRegion(form.region)
  regionProvince.value = parsed?.province ?? ''
  regionCity.value = parsed?.city ?? ''
  regionMode.value = 'select'
}

const entityOptions: { value: EntityType; label: string }[] = [
  { value: 'company', label: '公司（有限公司）' },
  { value: 'individual_business', label: '个体工商户' },
]

const errorMessage = ref('')
const saving = ref(false)
const isEditing = computed(() => auth.company !== null)

// FIX-4：从设置/体检报告 CTA 进入时 ?from=<来源路径>&focus=<缺失字段>，
// 自动滚动到该字段、聚焦并短暂高亮；保存成功后回到来源页。
type FocusField = 'tax_id' | 'industry' | 'employee_count' | 'total_assets'

const FOCUS_FIELD_KEYS: FocusField[] = ['tax_id', 'industry', 'employee_count', 'total_assets']

const taxIdInput = ref<HTMLInputElement | null>(null)
const industrySelect = ref<HTMLSelectElement | null>(null)
const employeeCountInput = ref<HTMLInputElement | null>(null)
const totalAssetsInput = ref<HTMLInputElement | null>(null)
const highlightedField = ref<FocusField | ''>('')
let highlightTimer = 0

/** 查询参数可能是 string | string[] | null，这里统一取字符串（取第一个）。 */
function queryValue(value: unknown): string {
  const raw = Array.isArray(value) ? value[0] : value
  return typeof raw === 'string' ? raw.trim() : ''
}

/** 只接受站内路径作为保存后的返回地址；外部 URL、协议相对路径、/setup 自身都忽略。 */
const redirectFrom = computed<string>(() => {
  const raw = queryValue(route.query.from)
  if (!raw || !raw.startsWith('/') || raw.startsWith('//')) return ''
  const path = raw.split('?')[0]
  if (path === '/setup') return ''
  return raw
})

function fieldElement(field: FocusField): HTMLElement | null {
  switch (field) {
    case 'tax_id':
      return taxIdInput.value
    case 'industry':
      return industrySelect.value
    case 'employee_count':
      return employeeCountInput.value
    case 'total_assets':
      return totalAssetsInput.value
    default:
      return null
  }
}

function fieldHighlightClass(field: FocusField): string {
  return highlightedField.value === field ? 'setup-field-highlight' : ''
}

/** 读取 ?focus=，滚动 + 聚焦 + 短暂高亮；无效字段直接忽略。 */
function focusRequestedField(): void {
  const requested = queryValue(route.query.focus) as FocusField
  if (FOCUS_FIELD_KEYS.indexOf(requested) === -1) return
  const element = fieldElement(requested)
  if (!element) return
  element.scrollIntoView({ behavior: 'smooth', block: 'center' })
  element.focus({ preventScroll: true })
  highlightedField.value = requested
  window.clearTimeout(highlightTimer)
  highlightTimer = window.setTimeout(() => {
    if (highlightedField.value === requested) highlightedField.value = ''
  }, 2400)
}

onBeforeUnmount(() => {
  window.clearTimeout(highlightTimer)
})

onMounted(() => {
  const company = auth.company
  if (company) {
    form.name = company.name
    form.short_name = company.short_name
    form.taxpayer_type = company.taxpayer_type
    form.industry = company.industry
    form.region = company.region
    form.city_tier = normalizeCityTier(company.city_tier)
    form.vat_filing_period = company.vat_filing_period === 'month' ? 'month' : 'quarter'
    const parsed = parseRegion(company.region)
    if (parsed) {
      regionProvince.value = parsed.province
      regionCity.value = parsed.city
      regionMode.value = 'select'
    } else {
      regionMode.value = company.region.trim() ? 'manual' : 'select'
    }
    form.tax_id = company.tax_id ?? ''
    form.entity_type = company.entity_type ?? 'company'
    form.employee_count =
      company.employee_count !== null && company.employee_count !== undefined
        ? String(company.employee_count)
        : ''
    form.total_assets =
      company.total_assets !== null && company.total_assets !== undefined
        ? String(company.total_assets)
        : ''
  }
  // 等 v-model 回填后再滚动/聚焦，保证目标输入框已渲染
  void nextTick(focusRequestedField)
})

function validate(): boolean {
  if (!form.name.trim()) {
    errorMessage.value = '请填写企业全称'
    return false
  }
  if (!form.short_name.trim()) {
    errorMessage.value = '请填写企业简称（用于首页问候）'
    return false
  }
  // 统一社会信用代码选填；填了就必须是 18 位数字/大写字母
  const taxId = form.tax_id.trim().toUpperCase()
  if (taxId && !/^[0-9A-Z]{18}$/.test(taxId)) {
    errorMessage.value = '统一社会信用代码需为 18 位数字或大写字母'
    return false
  }
  if (regionMode.value === 'select' && regionProvince.value && !regionCity.value) {
    errorMessage.value = '请选择所在城市'
    return false
  }
  // Vue 会把 <input type="number"> 的值自动转成 number，这里统一按字符串处理
  const employeeCountText = String(form.employee_count).trim()
  if (employeeCountText) {
    const count = Number(employeeCountText)
    if (!Number.isInteger(count) || count < 0) {
      errorMessage.value = '从业人数需为 0 或正整数'
      return false
    }
  }
  const totalAssetsText = String(form.total_assets).trim()
  if (totalAssetsText) {
    const assets = Number(totalAssetsText)
    if (!Number.isFinite(assets) || assets < 0) {
      errorMessage.value = '资产总额需为 0 或正数（单位：元）'
      return false
    }
  }
  return true
}

function nullableNumber(value: string | number): number | null {
  const text = String(value).trim()
  if (!text) return null
  const numeric = Number(text)
  return Number.isFinite(numeric) ? numeric : null
}

function selectedRegion(): string {
  if (regionMode.value === 'manual') return form.region.trim()
  return buildRegion(regionProvince.value, regionCity.value)
}

async function submit(): Promise<void> {
  if (saving.value) return
  errorMessage.value = ''
  if (!validate()) return
  saving.value = true
  try {
    await auth.saveCompany({
      name: form.name.trim(),
      short_name: form.short_name.trim(),
      taxpayer_type: form.taxpayer_type,
      industry: form.industry,
      region: selectedRegion(),
      city_tier: form.city_tier,
      vat_filing_period: form.vat_filing_period,
      tax_id: form.tax_id.trim().toUpperCase(),
      entity_type: form.entity_type,
      employee_count: nullableNumber(form.employee_count),
      total_assets: nullableNumber(form.total_assets),
    })
    // 从设置页 / 体检报告 CTA 来的，保存后回到来源页；否则保持原来的回首页逻辑
    if (redirectFrom.value) {
      try {
        await router.replace(redirectFrom.value)
      } catch {
        await router.replace({ name: 'home' })
      }
    } else {
      await router.replace({ name: 'home' })
    }
  } catch (error) {
    errorMessage.value = getErrorMessage(error)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <main class="flex min-h-screen items-center justify-center bg-bg px-4 py-10">
    <div class="w-full max-w-[400px] rounded-card bg-card p-6 shadow-card md:p-8">
      <div class="flex flex-col items-center text-center">
        <AppLogo :size="44" />
        <h1 class="mt-4 text-2xl font-semibold text-ink">
          {{ isEditing ? '编辑企业资料' : '完善企业资料' }}
        </h1>
        <p class="mt-1 text-secondary text-ink-3">
          {{ isEditing ? '修改后将同步更新经营数据口径' : '填写后即可开始记账与申报' }}
        </p>
      </div>

      <form class="mt-6 flex flex-col gap-4" @submit.prevent="submit">
        <label class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">
            企业全称 <span class="text-warn">*</span>
          </span>
          <input
            v-model="form.name"
            type="text"
            maxlength="100"
            placeholder="如：杭州小企科技有限公司"
            class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
          />
        </label>

        <label class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">
            企业简称 <span class="text-warn">*</span>
          </span>
          <input
            v-model="form.short_name"
            type="text"
            maxlength="50"
            placeholder="用于首页问候，如：小企科技"
            class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
          />
        </label>

        <fieldset class="flex flex-col gap-1.5">
          <legend class="text-secondary text-ink-2">纳税人类型</legend>
          <div class="mt-1.5 flex gap-2">
            <label
              v-for="option in taxpayerOptions"
              :key="option.value"
              class="flex flex-1 cursor-pointer items-center justify-center gap-2 rounded-btn border px-2 py-2.5 text-secondary transition-colors"
              :class="
                form.taxpayer_type === option.value
                  ? 'border-primary bg-primary-50 font-medium text-primary'
                  : 'border-line bg-bg text-ink-2 hover:border-primary/40'
              "
            >
              <input
                v-model="form.taxpayer_type"
                type="radio"
                name="taxpayer_type"
                :value="option.value"
                :aria-label="option.label"
                class="h-4 w-4 accent-primary"
              />
              {{ option.label }}
            </label>
          </div>
        </fieldset>

        <fieldset v-if="form.taxpayer_type === 'small'" class="flex flex-col gap-1.5">
          <legend class="text-secondary text-ink-2">增值税申报周期</legend>
          <div class="mt-1.5 flex gap-2">
            <label
              v-for="option in vatPeriodOptions"
              :key="option.value"
              class="flex flex-1 cursor-pointer items-center justify-center gap-2 rounded-btn border px-2 py-2.5 text-secondary transition-colors"
              :class="
                form.vat_filing_period === option.value
                  ? 'border-primary bg-primary-50 font-medium text-primary'
                  : 'border-line bg-bg text-ink-2 hover:border-primary/40'
              "
            >
              <input
                :id="'field-vat-period-' + option.value"
                v-model="form.vat_filing_period"
                type="radio"
                name="vat_filing_period"
                :value="option.value"
                :aria-label="option.label"
                class="h-4 w-4 accent-primary"
              />
              {{ option.label }}
            </label>
          </div>
          <span class="text-caption leading-5 text-ink-3">
            小规模纳税人可选择按月或按季申报，请以你在税务局登记的为准。按月：月销售额 10
            万元以下免征；按季：季度销售额 30 万元以下免征。
          </span>
        </fieldset>

        <fieldset class="flex flex-col gap-1.5">
          <legend class="text-secondary text-ink-2">经营主体类型</legend>
          <div class="mt-1.5 flex gap-2">
            <label
              v-for="option in entityOptions"
              :key="option.value"
              class="flex flex-1 cursor-pointer items-center justify-center gap-2 rounded-btn border px-2 py-2.5 text-secondary transition-colors"
              :class="
                form.entity_type === option.value
                  ? 'border-primary bg-primary-50 font-medium text-primary'
                  : 'border-line bg-bg text-ink-2 hover:border-primary/40'
              "
            >
              <input
                v-model="form.entity_type"
                type="radio"
                name="entity_type"
                :value="option.value"
                :aria-label="option.label"
                class="h-4 w-4 accent-primary"
              />
              {{ option.label }}
            </label>
          </div>
          <span class="text-caption text-ink-3">
            个体工商户按经营所得税率计税，公司按企业所得税计税
          </span>
        </fieldset>

        <label class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">统一社会信用代码（选填）</span>
          <input
            id="field-tax_id"
            ref="taxIdInput"
            v-model="form.tax_id"
            type="text"
            maxlength="18"
            autocapitalize="characters"
            placeholder="18 位统一社会信用代码"
            class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
            :class="fieldHighlightClass('tax_id')"
          />
          <span class="text-caption text-ink-3">
            填写后可自动判断发票的购买方/销售方，识别收支方向
          </span>
        </label>

        <div class="grid grid-cols-2 gap-3">
          <label class="flex min-w-0 flex-col gap-1.5">
            <span class="text-secondary text-ink-2">从业人数（选填）</span>
            <input
              id="field-employee_count"
              ref="employeeCountInput"
              v-model="form.employee_count"
              type="number"
              min="0"
              step="1"
              placeholder="如：12"
              class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
              :class="fieldHighlightClass('employee_count')"
            />
          </label>
          <label class="flex min-w-0 flex-col gap-1.5">
            <span class="text-secondary text-ink-2">资产总额（元，选填）</span>
            <input
              id="field-total_assets"
              ref="totalAssetsInput"
              v-model="form.total_assets"
              type="number"
              min="0"
              step="0.01"
              placeholder="如：2000000"
              class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
              :class="fieldHighlightClass('total_assets')"
            />
          </label>
        </div>
        <p class="-mt-2 text-caption leading-5 text-ink-3">
          用于判断是否符合小型微利企业（从业人数 ≤ 300 人、资产总额 ≤ 5000 万元），不填也不影响记账。
        </p>

        <label class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">所属行业</span>
          <span class="relative">
            <select
              id="field-industry"
              ref="industrySelect"
              v-model="form.industry"
              class="h-11 w-full appearance-none rounded-btn border border-line bg-bg px-3.5 pr-10 text-body focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
              :class="[form.industry ? 'text-ink' : 'text-ink-3', fieldHighlightClass('industry')]"
            >
              <option value="">请选择行业</option>
              <option v-for="industry in industries" :key="industry" :value="industry">
                {{ industry }}
              </option>
            </select>
            <ChevronDown
              :size="18"
              class="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-ink-3"
            />
          </span>
        </label>

        <div v-if="regionMode === 'select'" class="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <label class="flex min-w-0 flex-col gap-1.5">
            <span class="text-secondary text-ink-2">所在省份</span>
            <span class="relative">
              <select
                id="field-province"
                v-model="regionProvince"
                class="h-11 w-full appearance-none rounded-btn border border-line bg-bg px-3.5 pr-10 text-body focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
                :class="regionProvince ? 'text-ink' : 'text-ink-3'"
                @change="onProvinceChange"
              >
                <option value="">请选择省份</option>
                <option v-for="province in REGIONS" :key="province.name" :value="province.name">
                  {{ province.name }}
                </option>
              </select>
              <ChevronDown
                :size="18"
                class="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-ink-3"
              />
            </span>
          </label>
          <label class="flex min-w-0 flex-col gap-1.5">
            <span class="text-secondary text-ink-2">所在城市</span>
            <span class="relative">
              <select
                id="field-city"
                v-model="regionCity"
                :disabled="!regionProvince"
                class="h-11 w-full appearance-none rounded-btn border border-line bg-bg px-3.5 pr-10 text-body focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15 disabled:cursor-not-allowed disabled:opacity-60"
                :class="regionCity ? 'text-ink' : 'text-ink-3'"
                @change="onCityChange"
              >
                <option value="">请选择城市</option>
                <option v-for="city in cityOptions" :key="city" :value="city">
                  {{ city }}
                </option>
              </select>
              <ChevronDown
                :size="18"
                class="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-ink-3"
              />
            </span>
          </label>
        </div>
        <div v-else class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">所在地区（手动填写）</span>
          <input
            id="field-region"
            v-model="form.region"
            type="text"
            maxlength="50"
            placeholder="如：浙江省杭州市"
            class="h-11 rounded-btn border border-line bg-bg px-3.5 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
          />
        </div>

        <label class="flex flex-col gap-1.5">
          <span class="text-secondary text-ink-2">企业所在地类型</span>
          <span class="relative">
            <select
              id="field-city_tier"
              v-model="form.city_tier"
              class="h-11 w-full appearance-none rounded-btn border border-line bg-bg px-3.5 pr-10 text-body text-ink focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
              @change="markTierTouched"
            >
              <option v-for="option in cityTierOptions" :key="option.value" :value="option.value">
                {{ option.label }}
              </option>
            </select>
            <ChevronDown
              :size="18"
              class="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-ink-3"
            />
          </span>
          <span class="text-caption font-medium text-primary">城建税率：{{ cityTierRate }}</span>
          <span class="text-caption leading-5 text-ink-3">
            城建税按企业所在地确定；其余主要税收政策全国统一，具体以主管税务机关为准。
          </span>
        </label>

        <button
          type="button"
          class="self-start text-secondary text-primary transition-colors dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300 hover:underline"
          @click="regionMode === 'select' ? switchToManualRegion() : switchToRegionList()"
        >
          {{ regionMode === 'select' ? '我的城市不在列表里' : '从列表选择城市' }}
        </button>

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
          :disabled="saving"
          class="mt-1 flex h-11 items-center justify-center gap-2 rounded-btn bg-primary-500 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
        >
          <span
            v-if="saving"
            class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
            aria-hidden="true"
          />
          {{ saving ? '保存中…' : isEditing ? '保存修改' : '保存并进入首页' }}
        </button>
      </form>

      <div v-if="isEditing" class="mt-4 text-center">
        <RouterLink to="/settings" class="text-secondary text-ink-3 hover:text-ink">
          取消，返回企业设置
        </RouterLink>
      </div>
    </div>
  </main>
</template>

<style scoped>
/* FIX-4：从 CTA 跳进来时短暂高亮目标字段（边框 + 背景 + 呼吸光环） */
.setup-field-highlight {
  border-color: rgb(var(--c-warn-500)) !important;
  background-color: rgb(var(--c-warn-50)) !important;
  box-shadow: 0 0 0 4px rgb(var(--c-warn-500) / 0.22);
  animation: setup-field-pulse 0.9s ease-in-out 2;
}

@keyframes setup-field-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 4px rgb(var(--c-warn-500) / 0.22);
  }
  50% {
    box-shadow: 0 0 0 8px rgb(var(--c-warn-500) / 0.08);
  }
}
</style>
