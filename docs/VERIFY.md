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

## 3. 在浏览器里试坏它

能打开真实页面就别只调接口：

- 1440 宽和 390 宽各看一档；主要页面都点一遍：今天、个股详情（含研报 / 证据 / 记忆）、找股、我的 · 框架。
- 至少试两个边界：空库 / 空结果首次打开、不存在的股票代码或名称、超长文本、重复点击或刷新、筛选无命中、开关开或关（改了认证才起 `AUTH_ENABLED=true`）。
- 看结果：有没有白屏、布局溢出、遮挡；浏览器 console 有没有报错（除预期的空数据提示外）。
- 截图或量测数字放临时目录（如 `/tmp/verify-*.png`），不要顺手改 `docs/screenshots/`，除非任务就是更新截图。
- 不要点会触发真实模型、真实数据源或飞书通知的动作；需要验证这些逻辑用 mock 或单测。

## 4. 汇报实况

交付时写清：

- 跑了什么命令、退出码、通过数、耗时；
- 页面点了哪些、看到什么、截图路径；
- 没跑什么、为什么。

失败就贴错误；没跑写「没跑」，不写「应该没问题」。
