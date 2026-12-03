# 小企有数（Youshu）

面向小微企业经营者的财税自查辅助工具，提供发票识别记账、经营报表、税额估算、财税提醒、有据问答和申报日历。

> [!NOTE]
> 本项目提供的税额估算、财税提醒与 AI 问答仅作自查参考，不构成会计、税务或法律意见；实际申报与应纳税额请以主管税务机关规定及专业人士意见为准。

## 核心功能

- **发票识别与记账**：支持图片、PDF、OFD、XML 格式发票及铁路/航空客票，优先本地二维码与结构化文本解析，结合大模型补全分类与摘要，支持批量上传与重复发票检测。
- **经营报表与税额估算**：按月度收支、支出科目、对方单位汇总统计，并按确定性规则估算增值税及附加、企业所得税等税负。
- **财税体检提醒**：围绕起征点、招待费、申报期限与待核对账目等规则逐项检查，给出评分与待办事项。
- **有据财税问答**：基于本地政策知识库（BM25 检索）与企业台账按需查询，先给出政策依据原文，再生成回答与测算过程。
- **申报日历**：跟踪增值税、企业所得税、个税申报截止日，支持标记已申报与导出 `.ics` 日历提醒。

## 目录结构

```text
Youshu/
├── backend/          # FastAPI + SQLModel 后端服务、政策知识库、脚本与测试
│   ├── app/          # API 路由、数据模型与核心服务
│   ├── knowledge/    # 税收政策原文知识库与申报日历数据
│   ├── scripts/      # 评测、数据初始化与运维脚本
│   └── tests/        # 后端单元测试与接口测试
├── frontend/         # Vue 3 + TypeScript + Vite + Tailwind CSS 前端应用
├── deploy/           # Nginx、systemd unit 与自动化部署/备份脚本
├── docs/             # 设计文档（design/）与用户协议/隐私政策正文（legal/）
└── site/             # 产品宣传静态页
```

## 快速开始

### 1. 启动后端

建议使用 Python 3.11+（生产环境默认基于 `uv` 与 Python 3.15 锁文件）：

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.in
pip install -r requirements-dev.in

cp .env.example .env
# 编辑 .env，至少填写 JWT_SECRET（可用 python -c "import secrets;print(secrets.token_hex(32))" 生成）
# 如需启用发票 AI 识别、财税问答或夜间复核，请填写 QWEN_BASE_URL / QWEN_API_KEY / QWEN_MODEL

uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 2. 启动前端

```bash
cd frontend
npm install
npm run dev
```

前端默认通过 Vite 开发服务器启动；如需构建生产静态资源：

```bash
npm run build
```

### 3. 运行测试

```bash
cd backend
.venv/bin/pytest -q
```

## 部署说明

生产环境部署方案（Nginx 反向代理、systemd 服务托管、SQLite 热备与夜间复核定时器）请参见 [deploy/README.md](deploy/README.md)。部署前请先复制 `deploy/deploy.env.example` 为 `deploy/deploy.env` 并填入服务器配置（该文件已被 `.gitignore` 忽略）。

## 开源协议

本项目基于 GNU General Public License v3.0（`GPL-3.0`）协议开源，详情请参阅 [LICENSE](LICENSE)。
