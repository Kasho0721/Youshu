import { ref } from 'vue'

/**
 * D39：共享的系统深色模式状态。
 *
 * `matchMedia('(prefers-color-scheme: dark)')` 的读取与监听只注册一次（模块级），
 * 所有消费方共享同一个 ref；ECharts 等运行时颜色依赖它触发重算。
 * `style.css` 的 CSS 变量由浏览器按同一条媒体查询自动切换，二者天然同步。
 */
const darkQuery =
  typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-color-scheme: dark)')
    : null

const isDark = ref(darkQuery?.matches ?? false)

darkQuery?.addEventListener('change', (event) => {
  isDark.value = event.matches
})

/** 共享同一份状态（只读语义：主题由系统决定，页面不要回写） */
export function useColorScheme() {
  return { isDark }
}
