<script setup lang="ts">
import { Search } from 'lucide-vue-next'
import { computed, ref } from 'vue'

import { findReimbursementNode, flattenReimbursementNodes } from '../api/invoice'
import type { ReimbursementNode } from '../api/invoice'

/**
 * D31：报销明细选择器。
 * - 搜索框（至少 2 个字）匹配任意层级，例如「住宿」会命中管理费用/销售费用两条住宿费路径；
 * - 无搜索词时按一级 → 二级 → 三级分组的浏览列表；
 * - 不可计入费用的末级置灰并显示原因；
 * - 选中末级后显示映射到的 ALGO-4 科目，可「清除明细」返回普通分类选择。
 */
const props = withDefaults(
  defineProps<{
    modelValue: string
    tree: ReimbursementNode[]
    placeholder?: string
  }>(),
  { placeholder: '搜索报销明细（至少 2 个字）' },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: string): void
}>()

const query = ref('')
const expandedLevel1 = ref<Set<string>>(new Set())
const expandedLevel2 = ref<Set<string>>(new Set())

const trimmedQuery = computed(() => query.value.trim())
const allNodes = computed(() => flattenReimbursementNodes(props.tree))
const selectedNode = computed(() => findReimbursementNode(props.tree, props.modelValue))

const searchResults = computed(() => {
  const text = trimmedQuery.value.toLowerCase()
  if (text.length < 2) return []
  const matches = allNodes.value.filter((node) => {
    // 分组本身不可选；排除项也展示，但置灰并附原因
    if (!node.selectable && !node.excludedReason) return false
    return (
      node.path.toLowerCase().includes(text) ||
      node.name.toLowerCase().includes(text)
    )
  })
  return matches.slice(0, 100)
})

function isLevel1Expanded(path: string): boolean {
  return expandedLevel1.value.has(path)
}

function isLevel2Expanded(path: string): boolean {
  return expandedLevel2.value.has(path)
}

function toggleLevel1(path: string): void {
  const next = new Set(expandedLevel1.value)
  if (next.has(path)) next.delete(path)
  else next.add(path)
  expandedLevel1.value = next
}

function toggleLevel2(path: string): void {
  const next = new Set(expandedLevel2.value)
  if (next.has(path)) next.delete(path)
  else next.add(path)
  expandedLevel2.value = next
}

function choose(node: ReimbursementNode): void {
  if (!node.selectable) return
  emit('update:modelValue', node.path)
  query.value = ''
}

function clearDetail(): void {
  emit('update:modelValue', '')
  query.value = ''
}
</script>

<template>
  <div class="flex min-w-0 flex-col gap-2" data-reimbursement-picker>
    <!-- 已选末级：只读展示映射科目 + 清除明细 -->
    <div
      v-if="selectedNode"
      class="rounded-btn border border-primary/30 bg-primary-50/50 px-3 py-2.5"
      data-reimbursement-selected
    >
      <div class="flex items-start justify-between gap-2">
        <div class="min-w-0">
          <p class="text-caption text-ink-3">已选报销明细</p>
          <p class="mt-0.5 break-words text-secondary font-medium text-ink" :title="selectedNode.path">
            {{ selectedNode.path }}
          </p>
          <p class="mt-1 text-caption text-ink-2">
            科目：<span class="font-medium text-primary">{{ selectedNode.category || '—' }}</span>
          </p>
        </div>
        <button
          type="button"
          class="shrink-0 rounded-full border border-line bg-card px-2.5 py-1 text-caption text-ink-2 transition-colors hover:border-primary/40 hover:text-primary"
          @click="clearDetail"
        >
          清除明细
        </button>
      </div>
    </div>

    <template v-else>
      <div class="relative">
        <Search
          :size="15"
          class="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-ink-3"
          aria-hidden="true"
        />
        <input
          v-model="query"
          type="search"
          :placeholder="placeholder"
          aria-label="搜索报销明细"
          class="h-9 w-full min-w-0 rounded-btn border border-line bg-bg pl-8 pr-3 text-secondary text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"
        />
      </div>
      <p v-if="trimmedQuery.length === 1" class="text-caption text-ink-3">
        再输入至少 1 个字开始搜索
      </p>

      <!-- 搜索结果：匹配任意层级，显示完整路径 -->
      <div
        v-if="trimmedQuery.length >= 2"
        class="flex max-h-56 min-w-0 flex-col overflow-y-auto rounded-btn border border-line bg-bg"
        role="listbox"
        aria-label="报销明细搜索结果"
      >
        <button
          v-for="node in searchResults"
          :key="node.path"
          type="button"
          role="option"
          :disabled="!node.selectable"
          class="min-w-0 border-b border-line px-3 py-2 text-left last:border-b-0"
          :class="
            node.selectable
              ? 'transition-colors hover:bg-primary-50/60'
              : 'cursor-not-allowed bg-bg opacity-70'
          "
          :title="node.selectable ? node.path : node.excludedReason"
          @click="choose(node)"
        >
          <span class="block break-words text-secondary text-ink">{{ node.path }}</span>
          <span v-if="!node.selectable && node.excludedReason" class="mt-0.5 block text-caption text-warn">
            {{ node.excludedReason }}
          </span>
        </button>
        <p v-if="searchResults.length === 0" class="px-3 py-4 text-caption text-ink-3">
          没有匹配的报销明细
        </p>
      </div>

      <!-- 无搜索词：一级 → 二级 → 三级分组浏览 -->
      <div v-else class="max-h-60 min-w-0 overflow-y-auto rounded-btn border border-line bg-bg" role="tree" aria-label="报销明细分类">
        <div v-for="level1 in tree" :key="level1.path" class="border-b border-line last:border-b-0">
          <!-- 单层一级类目（固定资产 / 货品采购 / 随手记费用） -->
          <button
            v-if="level1.children.length === 0"
            type="button"
            :disabled="!level1.selectable"
            class="flex w-full min-w-0 items-center justify-between gap-2 px-3 py-2 text-left"
            :class="level1.selectable ? 'hover:bg-primary-50/60' : 'cursor-not-allowed opacity-70'"
            :title="level1.selectable ? level1.path : level1.excludedReason"
            @click="choose(level1)"
          >
            <span class="min-w-0 break-words text-secondary text-ink">{{ level1.name }}</span>
            <span v-if="level1.category" class="shrink-0 text-caption text-ink-3">{{ level1.category }}</span>
            <span v-else-if="level1.excludedReason" class="shrink-0 text-caption text-warn">
              {{ level1.excludedReason }}
            </span>
          </button>

          <template v-else>
            <button
              type="button"
              class="flex w-full min-w-0 items-center justify-between gap-2 px-3 py-2 text-left transition-colors hover:bg-primary-50/60"
              :aria-expanded="isLevel1Expanded(level1.path)"
              @click="toggleLevel1(level1.path)"
            >
              <span class="min-w-0 truncate text-secondary font-medium text-ink" :title="level1.name">
                {{ level1.name }}
              </span>
              <span class="shrink-0 text-caption text-ink-3">
                {{ isLevel1Expanded(level1.path) ? '收起' : '展开' }}
              </span>
            </button>

            <div v-if="isLevel1Expanded(level1.path)" class="bg-bg pb-1">
              <div v-for="level2 in level1.children" :key="level2.path" class="min-w-0">
                <!-- 二级本身就是末级 -->
                <button
                  v-if="level2.children.length === 0"
                  type="button"
                  :disabled="!level2.selectable"
                  class="flex w-full min-w-0 items-center justify-between gap-2 py-2 pl-6 pr-3 text-left"
                  :class="level2.selectable ? 'hover:bg-primary-50/60' : 'cursor-not-allowed opacity-70'"
                  :title="level2.selectable ? level2.path : level2.excludedReason"
                  @click="choose(level2)"
                >
                  <span class="min-w-0 break-words text-caption text-ink">{{ level2.name }}</span>
                  <span v-if="level2.category" class="shrink-0 text-caption text-ink-3">{{ level2.category }}</span>
                  <span v-else-if="level2.excludedReason" class="shrink-0 text-caption text-warn">
                    {{ level2.excludedReason }}
                  </span>
                </button>

                <template v-else>
                  <button
                    type="button"
                    class="flex w-full min-w-0 items-center justify-between gap-2 py-2 pl-6 pr-3 text-left transition-colors hover:bg-primary-50/60"
                    :aria-expanded="isLevel2Expanded(level2.path)"
                    @click="toggleLevel2(level2.path)"
                  >
                    <span class="min-w-0 truncate text-caption text-ink" :title="level2.path">
                      {{ level2.name }}
                    </span>
                    <span class="shrink-0 text-caption text-ink-3">
                      {{ isLevel2Expanded(level2.path) ? '收起' : '展开' }}
                    </span>
                  </button>
                  <div v-if="isLevel2Expanded(level2.path)" class="bg-card/60">
                    <button
                      v-for="level3 in level2.children"
                      :key="level3.path"
                      type="button"
                      :disabled="!level3.selectable"
                      class="flex w-full min-w-0 items-center justify-between gap-2 py-2 pl-10 pr-3 text-left"
                      :class="level3.selectable ? 'hover:bg-primary-50/60' : 'cursor-not-allowed opacity-70'"
                      :title="level3.selectable ? level3.path : level3.excludedReason"
                      @click="choose(level3)"
                    >
                      <span class="min-w-0 break-words text-caption text-ink">{{ level3.name }}</span>
                      <span v-if="level3.category" class="shrink-0 text-caption text-ink-3">{{ level3.category }}</span>
                      <span v-else-if="level3.excludedReason" class="shrink-0 text-caption text-warn">
                        {{ level3.excludedReason }}
                      </span>
                    </button>
                  </div>
                </template>
              </div>
            </div>
          </template>
        </div>

        <p v-if="tree.length === 0" class="px-3 py-4 text-caption text-ink-3">暂无可选报销明细</p>
      </div>
    </template>
  </div>
</template>
