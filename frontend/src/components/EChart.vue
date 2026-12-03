<script setup lang="ts">
import * as echarts from 'echarts/core'
import type { ECharts } from 'echarts/core'
import type { EChartsOption } from 'echarts'
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

/**
 * ECharts 轻封装：负责 init / setOption / 容器尺寸变化时 resize / dispose。
 *
 * FIX-7：echarts 体积较大，这里做两层拆分：
 * - 报告/首页通过路由级懒加载 + defineAsyncComponent 异步引入本组件；
 * - 图表类型与组件也改为动态 import，让每个 chunk 都低于 Vite 的 500KB 警告阈值。
 *
 * 只在传入 option 变化时更新，避免父组件每次重渲染都重建图表。
 */
const props = withDefaults(
  defineProps<{
    option: EChartsOption
    /** 容器高度，默认 260px */
    height?: string
    /** 无障碍标签 */
    ariaLabel?: string
  }>(),
  { height: '260px', ariaLabel: '' },
)

const container = ref<HTMLDivElement | null>(null)
let chart: ECharts | null = null
let observer: ResizeObserver | null = null
let registration: Promise<void> | null = null

/** 按需注册柱状图/折线图/环形图与必要组件（只执行一次） */
function ensureEcharts(): Promise<void> {
  if (!registration) {
    registration = (async () => {
      const [charts, components, renderers] = await Promise.all([
        import('echarts/charts'),
        import('echarts/components'),
        import('echarts/renderers'),
      ])
      echarts.use([
        charts.BarChart,
        charts.LineChart,
        charts.PieChart,
        components.GridComponent,
        components.LegendComponent,
        components.TitleComponent,
        components.TooltipComponent,
        renderers.CanvasRenderer,
      ])
    })()
  }
  return registration
}

function render(): void {
  if (!chart) return
  chart.setOption(props.option, true)
}

onMounted(async () => {
  await ensureEcharts()
  if (!container.value) return
  chart = echarts.init(container.value)
  render()
  observer = new ResizeObserver(() => {
    chart?.resize()
  })
  observer.observe(container.value)
})

watch(
  () => props.option,
  () => {
    render()
  },
  { deep: true },
)

onBeforeUnmount(() => {
  observer?.disconnect()
  observer = null
  chart?.dispose()
  chart = null
})
</script>

<template>
  <div ref="container" :style="{ height: height }" :aria-label="ariaLabel" role="img" />
</template>
