<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { employeeLabel } from '../api/employees'
import { getErrorMessage } from '../api/http'
import { useEmployees } from '../composables/useEmployees'

/**
 * 报销人下拉：从名单里选；最后一项「+ 新增报销人」在原地展开姓名 / 工号输入，
 * 添加成功后自动选中新的人。modelValue 为 null 表示未指定。
 */
const props = withDefaults(
  defineProps<{
    modelValue: number | null
    label?: string
    placeholder?: string
    selectId?: string
  }>(),
  { label: '报销人', placeholder: '未指定', selectId: undefined },
)
const emit = defineEmits<{ (event: 'update:modelValue', value: number | null): void }>()

const { employees, load, add } = useEmployees()
const NEW_OPTION = '__new__'

const adding = ref(false)
const newName = ref('')
const newNo = ref('')
const saving = ref(false)
const error = ref('')

const selectValue = computed(() => (props.modelValue === null ? '' : String(props.modelValue)))

function onSelect(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  if (value === NEW_OPTION) {
    adding.value = true
    error.value = ''
    ;(event.target as HTMLSelectElement).value = selectValue.value
    return
  }
  emit('update:modelValue', value ? Number(value) : null)
}

function cancelAdd(): void {
  adding.value = false
  newName.value = ''
  newNo.value = ''
  error.value = ''
}

async function confirmAdd(): Promise<void> {
  if (saving.value) return
  if (!newName.value.trim()) {
    error.value = '请填写姓名'
    return
  }
  saving.value = true
  error.value = ''
  try {
    const created = await add(newName.value, newNo.value)
    emit('update:modelValue', created.id)
    cancelAdd()
  } catch (caught) {
    error.value = getErrorMessage(caught, '添加失败，请稍后重试')
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void load().catch(() => {
    error.value = '报销人名单加载失败'
  })
})
</script>

<template>
  <div class="flex min-w-0 flex-col gap-1">
    <label v-if="label" :for="selectId" class="text-secondary text-ink-2">{{ label }}</label>
    <select
      :id="selectId"
      :value="selectValue"
      class="h-10 w-full rounded-btn border border-line bg-bg px-3 text-body text-ink focus:border-primary focus:outline-none"
      :aria-label="label || '报销人'"
      @change="onSelect"
    >
      <option value="">{{ placeholder }}</option>
      <option v-for="employee in employees" :key="employee.id" :value="String(employee.id)">
        {{ employeeLabel(employee) }}
      </option>
      <option :value="NEW_OPTION">+ 新增报销人…</option>
    </select>
    <div
      v-if="adding"
      class="mt-1 grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-2 rounded-btn border border-line bg-card p-2"
    >
      <input
        v-model="newName"
        type="text"
        maxlength="32"
        placeholder="姓名"
        aria-label="新报销人姓名"
        class="h-9 min-w-0 rounded-btn border border-line bg-bg px-2 text-secondary text-ink focus:border-primary focus:outline-none"
        @keydown.enter.prevent="confirmAdd"
      />
      <input
        v-model="newNo"
        type="text"
        maxlength="32"
        placeholder="工号（可不填）"
        aria-label="新报销人工号"
        class="h-9 min-w-0 rounded-btn border border-line bg-bg px-2 text-secondary text-ink focus:border-primary focus:outline-none"
        @keydown.enter.prevent="confirmAdd"
      />
      <div class="col-span-2 flex justify-end gap-2">
        <button
          type="button"
          class="rounded-full px-3 py-1 text-caption text-ink-3 hover:text-ink"
          @click="cancelAdd"
        >
          取消
        </button>
        <button
          type="button"
          class="rounded-full bg-primary-500 px-3 py-1 text-caption font-medium text-white disabled:opacity-60"
          :disabled="saving"
          @click="confirmAdd"
        >
          {{ saving ? '添加中…' : '添加并选中' }}
        </button>
      </div>
    </div>
    <p v-if="error" class="text-caption text-warn" role="alert">{{ error }}</p>
  </div>
</template>
