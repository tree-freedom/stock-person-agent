# AGENTS.md

给在本仓库里干活的编码 Agent（MCode / Claude Code / Codex / 其它）看的操作手册。
先读本文件再动手：**README 讲「怎么用」，本文件讲「怎么算过、什么不能碰」。**

## 项目一句话

A 股 / 港股个人研究工作台：FastAPI 后端（`stock_agent/`）+ React 19 / AntD 6 / Vite 前端（`frontend/`）+ SQLite。
产品边界：只做事实整理与研究建议——**不自动下单、不预测涨跌、不写目标价、不给买卖建议**。

## 目录地图

| 路径 | 是什么 |
| --- | --- |
| `stock_agent/` | 后端：`web.py` 路由、`database.py` 模型、`services.py` 业务、`sources/` 数据源、`evaluation/` 评测、`mcp/` |
| `tests/` | pytest 回归；`conftest.py` 全局拦外网，认证相关用例在 `tests/test_auth.py` 里 monkeypatch |
| `frontend/` | 前端：`src/pages/`、`src/components/`、`api.ts`、`types.ts`、`styles.css`、`eslint.config.mjs` |
| `docs/` | 机制与评测说明（个人偏好记忆机制、评测体系 / 技术规格 / 指标目录等）；`PRODUCT.md` 产品原则、`VERIFY.md` 验证检查单 |
| `DESIGN.md` | 界面设计规范（token / 版式 / 字号） |
| `evaluation_assets/` | 冻结的 Golden 评测用例（合成数据） |
| `data/`、`.env` | 本机真实库、公告、凭据、密钥（gitignored）——不许碰 |

## 环境

- Python 3.11+，建议用仓库自带虚拟环境 `.venv/bin/python`。
- Node 20+ / pnpm：`corepack pnpm ...`。

## 测试命令

### 1）改动中的快检

```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q tests/test_<相关>.py
```

动了前端再加（在 `frontend/` 下）：

```bash
corepack pnpm run lint && corepack pnpm run build
```

### 2）交付前的全量门禁

```bash
export FEISHU_WEBHOOK_URL='' FEISHU_SIGNING_SECRET='' FEISHU_CREDENTIAL_FILE=/tmp/nonexistent-feishu.json ARK_API_KEY=''
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
(cd frontend && corepack pnpm run lint && corepack pnpm run build)
```

退出码全 0 才算过。

### 3）常踩的坑

- `tests/conftest.py` 把 `socket.connect` 锁到只准连本机：用例连外网会立刻 `RuntimeError`。别删这个闸门；需要外部数据的用例自己 mock。
- 测试用 `tmp_path` 临时库，**不要**指向 `data/stock_agent.db`。
- 测试统一置空 `FEISHU_*` 与 `ARK_API_KEY`，避免读到本机 `.env` 真的往外发消息。
- 需要固定 settings 时用 `monkeypatch.setattr(web, "settings", replace(...))`，例见 `tests/test_auth.py`。
- 模型服务测试与验证不要连真实服务商：自动化用 mock 或本机假网关；前端预设常量在 `frontend/src/components/modelPresets.ts`，改预设要同步 `README.md`「常见服务商怎么填」并通过 `tests/test_compliance_docs.py`。

## 验证闭环（verify）

改完代码先自证，完整步骤见 [`docs/VERIFY.md`](docs/VERIFY.md)；仓库内技能入口见 [`.minimax/skills/verify/SKILL.md`](.minimax/skills/verify/SKILL.md)。核心三步：

1. **跑起来**：能构建 / 启动 / 迁移就真跑；UI 改动用浏览器看真实渲染（1440 桌面回归 + 390 / 360 手机必看 + 768 过渡），别只读代码。
2. **试着弄坏它**：至少试两个边界——空态、异常 / 超大输入、重复点击、开关关掉。
3. **说实况**：写清命令、退出码、通过数、截图或量测数字；失败贴错误，没跑写「没跑」。

隔离红线：验证只用临时数据库和临时目录，用显式环境变量覆盖 `.env`（`ENABLE_SCHEDULER=false`、`ENABLE_KERNEL=false`、`AUTH_ENABLED=false`，`FEISHU_*` / `ARK_API_KEY` 置空）；不读 `data/` 真数据，不触发真实外部调用（模型配置 / 连通测试用本机假网关与假 Key）。

## 验收标准（怎么算改好了）

1. **判据可执行**：任务单必须带一条能自己跑的检查（命令 / 测试 / 断言）。写不出判据不动手。
2. **先红后绿**：行为类改动（修 bug、加规则）先有改前会红的检查，改后有变绿的证据。
3. **门禁全绿**：交付前跑一遍「全量门禁」，退出码全 0。没跑的在回报里写「没跑」，不许写「应该没问题」。
4. **测试只加不减**：新增行为配回归测试；修 bug 配一条改前会红的用例。不许删断言、不许 skip / xfail、不许放宽断言凑绿。
5. **文档同步**：用户可见用法变了同步 `README.md`；界面规范变了同步 `DESIGN.md`；产品边界变了同步 `docs/PRODUCT.md`，安全边界变了同步 `SECURITY.md`。
6. **提交**：1 个改动 = 1 个 commit，标题 `<type>(<scope>): 摘要`（type：feat / fix / refactor / test / docs / chore；摘要中英文均可）；按 dev-flow 任务单要求级别前缀时，允许用 `S: …` / `M: …` / `L: …`，正文写级别与验证结果。
7. **范围外发现**：只记下来写进回报的「顺带发现」，不顺手改。

## 禁止改动项（红线）

- **不碰密钥与真实数据**：`.env`、`data/`（`stock_agent.db`、`documents/`、`feishu_credentials.json`、`evaluation/` 产物）；不把 key / token / 密码写进代码、测试、日志或回报。
- **不弱化门禁**：`tests/conftest.py` 外网闸门、`pyproject.toml` 的 ruff 规则、`frontend/eslint.config.mjs`、pytest 配置。
- **不为凑绿改测试**：不删 / 不改断言、不 skip / xfail；允许把测试改得更确定（如固定 `web.settings`），但要说明理由。
- **不动产品边界**：不加自动下单 / 交易执行；不写预测涨跌、目标价、买卖建议。
- **不擅自动依赖与数据结构**：不手改 `frontend/pnpm-lock.yaml`，不升级依赖；不改 DB schema / 迁移（除非任务单明确要求且人已确认）。
- **不跑真实外部调用**：测试与验证不请求真实数据源 / 模型 / 飞书；验证用临时库。
- **不确定就停**：需求或范围不清先问；同一个问题改 3 轮还不过，停手重新定位。

## 回报格式（Agent → 人）

```text
改了什么：<文件:行 + 一句行为>
没改什么 / 顺带发现：<…>
怎么验的：<命令 + 退出码 + 通过数；没跑写没跑>
风险 / 要人拍板：<…>
```

