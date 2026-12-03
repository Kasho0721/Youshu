import type { Config } from 'tailwindcss'

import { colors, expense, income } from './src/theme/colors'

/**
 * 设计 token 来自 design/design-spec.md §1。
 * 颜色只有一个来源：src/theme/colors.ts（Tailwind 与运行时 ECharts 共用）。
 * 字体 / 字号 / 圆角 / 阴影 / 间距全部在此登记，页面里只使用 token 对应的类名。
 */
export default {
  content: ['./index.html', './src/**/*.{vue,ts,tsx}'],
  // D39：跟随系统深色模式；保留 dark: 工具类作为个别页面的逃生口
  darkMode: 'media',
  theme: {
    extend: {
      colors: {
        ...colors,
        // 收支方向别名：保留现有的 text-income / bg-expense-50 等工具类
        income,
        expense,
      },
      fontFamily: {
        sans: [
          '-apple-system',
          'BlinkMacSystemFont',
          'PingFang SC',
          'Microsoft YaHei',
          'Noto Sans SC',
          'sans-serif',
        ],
      },
      fontSize: {
        // 字号 / 行高 / 字重按 spec §1 Type
        'page-title': ['28px', { lineHeight: '36px', fontWeight: '600' }],
        'page-title-sm': ['18px', { lineHeight: '26px', fontWeight: '600' }],
        'card-title': ['18px', { lineHeight: '28px', fontWeight: '600' }],
        kpi: ['28px', { lineHeight: '36px', fontWeight: '600' }],
        'kpi-sm': ['24px', { lineHeight: '32px', fontWeight: '600' }],
        body: ['15px', { lineHeight: '22px' }],
        secondary: ['13px', { lineHeight: '20px' }],
        caption: ['12px', { lineHeight: '18px' }],
        badge: ['10px', { lineHeight: '14px', fontWeight: '600' }],
      },
      borderRadius: {
        tag: '6px',
        btn: '12px',
        card: '16px',
      },
      // D39：阴影值也是 CSS 变量（定义在 src/style.css），深色模式换成描边 + 更深投影
      boxShadow: {
        card: 'var(--shadow-card)',
        pop: 'var(--shadow-pop)',
        modal: 'var(--shadow-modal)',
      },
      spacing: {
        sidebar: '240px',
        topbar: '44px',
        tabbar: '56px',
        card: '20px',
        'card-sm': '16px',
        gutter: '16px',
      },
      maxWidth: {
        content: '1200px',
      },
    },
  },
  plugins: [],
} satisfies Config
