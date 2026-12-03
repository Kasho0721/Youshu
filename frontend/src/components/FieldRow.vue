<script setup lang="ts">
import { Check } from 'lucide-vue-next'
import { ref } from 'vue'

/**
 * 识别结果字段行：标签 + 输入框 + 状态（绿色 ✓ / 橙色「请核对」，点开看原因）。
 * 设计规范 §3.3：label 左侧 ink-2，输入框 bg 背景 12px 圆角。
 */
withDefaults(
  defineProps<{
    label: string
    modelValue: string
    status?: 'ok' | 'check'
    reason?: string
    type?: 'text' | 'date'
    placeholder?: string
    maxlength?: number
    inputmode?: 'text' | 'numeric' | 'decimal'
    disabled?: boolean
  }>(),
  {
    status: 'ok',
    reason: '',
    type: 'text',
    placeholder: '',
    maxlength: undefined,
    inputmode: 'text',
    disabled: false,
  },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: string): void
}>()

const showReason = ref(false)

function onInput(event: Event): void {
  const target = event.target as HTMLInputElement
  emit('update:modelValue', target.value)
}
</script>

<template>
  <div class="flex min-w-0 flex-col gap-1">
    <div class="flex items-center justify-between gap-2">
      <span class="text-secondary text-ink-2">{{ label }}</span>
      <span v-if="status === 'ok'" class="flex items-center gap-1 text-caption text-success">
        <span
          class="flex h-4 w-4 items-center justify-center rounded-full bg-success/10"
          aria-hidden="true"
        >
          <Check :size="12" :stroke-width="3" />
        </span>
        已核对
      </span>
      <button
        v-else
        type="button"
        class="rounded-full bg-warn-50 px-2 py-0.5 text-caption font-medium text-warn transition-colors hover:bg-warn-200"
        :aria-expanded="showReason"
        @click="showReason = !showReason"
      >
        请核对
      </button>
    </div>
    <input
      :type="type"
      :value="modelValue"
      :placeholder="placeholder"
      :maxlength="maxlength"
      :inputmode="inputmode"
      :disabled="disabled"
      class="h-10 w-full rounded-btn border bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15 disabled:cursor-not-allowed disabled:opacity-60"
      :class="status === 'check' ? 'border-warn-200' : 'border-line'"
      @input="onInput"
    />
    <p
      v-if="status === 'check' && showReason"
      class="rounded-btn bg-warn-50 px-2.5 py-1.5 text-caption leading-5 text-warn"
    >
      {{ reason || '该字段来自低置信度识别或未通过校验，请确认后入账' }}
    </p>
  </div>
</template>
