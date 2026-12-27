# 验证检查单（verify）

改完代码、交付前照着跑一遍。目标是让 Agent 自己能证明改动能用，而不是只读代码觉得对。

## 1. 全量门禁（必跑）

与 `AGENTS.md` 的「全量门禁」一致，退出码全 0 才算过：

```bash
export FEISHU_WEBHOOK_URL='' FEISHU_SIGNING_SECRET='' FEISHU_CREDENTIAL_FILE=/tmp/nonexistent-feishu.json ARK_API_KEY=''
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
(cd frontend && corepack pnpm run lint && corepack pnpm run build)
```

只改后端且按 `dev-flow` 走 S/M 预算时，可以只跑相关的 lint / 单测；交付前仍以全量门禁为准，没跑的写「没跑」。

## 2. 起一个隔离的临时实例（接口 / 界面改动）

**不要**用 `data/stock_agent.db`、`data/connections.json` 和 `.env` 里的真实配置。在仓库根目录执行（生产模式由 FastAPI 托管 `frontend/dist`，没构建过先 `(cd frontend && corepack pnpm run build)`）：

```bash
VERIFY_DIR=$(mktemp -d)
export DATABASE_URL="sqlite:///$VERIFY_DIR/verify.db" \
  DOCUMENT_DIR="$VERIFY_DIR/documents" \
  CONNECTIONS_FILE="$VERIFY_DIR/connections.json" \
  FEISHU_CREDENTIAL_FILE="$VERIFY_DIR/feishu_credentials.json" \
  FEISHU_WEBHOOK_URL='' FEISHU_SIGNING_SECRET='' ARK_API_KEY='' \
  STOCK_PIPELINE_HEARTBEAT_URL='' \
  ENABLE_SCHEDULER=false ENABLE_KERNEL=false AUTH_ENABLED=false \
  APP_PORT=8877 APP_BASE_URL=http://127.0.0.1:8877
.venv/bin/python app.py
```

- 换一个端口（如 8877），避免和本机正在跑的 8766 冲突。
- 显式环境变量优先于 `load_dotenv()` 读进来的 `.env`（`load_dotenv` 不覆盖已有环境变量）。
- 需要空数据库时直接用新的 `mktemp -d`，不要复制真实库。
- 停止服务用 `Ctrl+C`；验证完删掉 `$VERIFY_DIR` 即可。
- 验证模型配置 / 连通测试时，另起一个本机假网关（例如 `/v1/models` 返回模型列表、`/v1/chat/completions` 返回 `choices`），在界面「模型服务」选「自定义」填 `http://127.0.0.1:<端口>/v1` 与假 Key；不要填真实服务商 Key。

## 3. 在浏览器里试坏它

能打开真实页面就别只调接口：

- 1440 宽桌面回归 + 390×844 与 360×800 手机必看 + 768×1024 过渡各看一档；主要页面都点一遍：今天、个股详情（含研报 / 证据 / 记忆）、找股、我的 · 框架、复盘、活动、设置（含弹窗 / 抽屉 / 浮层）。手机两档要求无横向滚动、主要操作触控 ≥44px、输入字号 ≥16px。
- 至少试两个边界：空库 / 空结果首次打开、不存在的股票代码或名称、超长文本、重复点击或刷新、筛选无命中、开关开或关（改了认证才起 `AUTH_ENABLED=true`）。
- 模型配置边界：未配置时「今天」与设置页顶部提示条 +「去配置」直达定位；保存档案不自动发测试请求（看浏览器网络面板或假网关日志），点「测试」才发一条最小对话；停用唯一可用档案后提示重现。
- 看结果：有没有白屏、布局溢出、遮挡；浏览器 console 有没有报错（除预期的空数据提示外）。
- 截图或量测数字放临时目录（如 `/tmp/verify-*.png`），不要顺手改 `docs/screenshots/`，除非任务就是更新截图。
- 不要点会触发真实模型、真实数据源或飞书通知的动作；需要验证这些逻辑用 mock 或单测。

## 4. 汇报实况

交付时写清：

- 跑了什么命令、退出码、通过数、耗时；
- 页面点了哪些、看到什么、截图路径；
- 没跑什么、为什么。

失败就贴错误；没跑写「没跑」，不写「应该没问题」。

## 5. 按改动面挑测试（平时开发）

全量 pytest 约 5 分 40 秒（见下方实测基线），平时按改动面挑相关测试文件，交付前再跑 §1 全量门禁：

- 规则 / 计算 / 状态机 → `tests/test_<模块>.py`（如 `tests/test_ranking.py`、`tests/test_evidence.py`、`tests/test_report.py`、`tests/test_criteria.py`、`tests/test_training.py`、`tests/test_trades.py`、`tests/test_screener.py`、`tests/test_thesis.py`）。
- HTTP 接口 / 权限 / 账号 → `tests/test_auth.py`、`tests/test_assistant*.py`、`tests/test_*_api.py`、`tests/test_security_headers.py` 等。
- 前端改动 → 跑 §1 的 lint + build，并按 §3 做真实浏览器走查（仓库没有前端单测 / E2E 脚本）。
- 模型配置 / 按功能选模型 / 连通测试 → `tests/test_connections.py`、`tests/test_settings.py`、`tests/test_plans.py`、`tests/test_agent_streaming.py`、`tests/test_evaluation.py`。

按 dev-flow，1–15 分钟的全量测试值得建「按改动挑测试」机制（能预告跑哪几条、跑完报条数、0 条报错退出）；当前只有手动按模块挑，尚未建带自检的映射。

## 6. 实测基线（2026-12-27，commit `8545de4`）

- 环境（一次性）：`python3 -m venv .venv`；后端依赖 `pip install -e '.[dev]'`（本机首次因 PyPI 连接重置失败，重试或 `uv pip install --python .venv/bin/python -e '.[dev]'` 均成功）；前端依赖 `(cd frontend && corepack pnpm install --frozen-lockfile)`（实测 5.3 秒，pnpm 10.18.3）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空）：退出码 0，`995 passed in 320.77s (0:05:20)`。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0（有 chunk >500 kB 的 Vite 提示，不阻断）。
- 全量门禁合计约 333 秒（5 分 33 秒），三个退出码全 0。
- 全量耗时记录：2026-12-27，commit `8545de4`，995 passed，约 333 秒；上次同日在 `4661971` 为 350.6 秒，未涨。
- §2 隔离实例冒烟：约 2.3 秒就绪；`/api/health` 200（`status: ok`）；`/` 200（标题 `stock-person-agent`）；`/healthz` 返回 `ok dev`。
- 试坏示例：临时探针验证 `tests/conftest.py` 的外网闸门，`1 passed in 0.16s`（探针已删除，不入库）。
- 没跑：§3 浏览器试坏（本次不是界面改动）；真实外部数据源 / 模型 / 飞书通知；真实部署。
