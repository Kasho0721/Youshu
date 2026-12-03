# 小企有数 · 前端

小微企业税务助手前端（Vue 3 + Vite + TypeScript + Tailwind CSS 3.4）。

## 开发

```bash
npm install
npm run dev          # http://127.0.0.1:5173
```

开发服务器会把 `/api` 代理到 `http://127.0.0.1:8000`（见 `vite.config.ts`），
所以本地联调前先启动后端：

```bash
cd ../backend && .venv/bin/uvicorn app.main:app --port 8000
```

## 构建

```bash
npm run build        # vue-tsc 类型检查 + vite build
npm run preview
```

## 目录

```
src/
├── api/          # axios 实例、认证/企业资料接口
├── stores/       # Pinia（登录态、用户与企业资料）
├── router/       # 路由与登录/企业资料守卫
├── layouts/      # AppLayout（桌面侧边栏 / 移动端顶栏+底部 TabBar）
├── components/   # AppSidebar、AppTabBar、AppTopBar、Card、IconChip、StatCard
└── views/        # 登录、企业资料、首页、问答、记账、报表、日历、设置
```

设计 token 与视觉规范见仓库根目录 `design/design-spec.md`。
