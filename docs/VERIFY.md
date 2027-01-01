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
- 若改动落在模型 / AI 调用链（例如账户隔离批 1 的助理作用域），按用户约定还要在隔离实例里用真实模型服务商跑一遍主链路（凭据只从本机环境注入，不写进仓库、日志或回报；记录实际模型名与落库归属），本机假网关仍用于错误分支与边界。
- 改了行情数据源 / 标的池同步时：在隔离实例里真实调用一次 `POST /api/securities/universe/sync` 与 `GET /api/datasource/health?live=1`（只连临时库）；试坏用一次性脚本 monkeypatch 主源抛错，确认 A 股退新浪备源、港股退港交所官方名单（或旧数据不被标记退市）、东财失败不拖垮港股成员且整轮同步不被单项拖垮。
- 验证账号与数据隔离（批 1）：迁移演练只用旧库副本（`--dry-run` 与 `--apply` 各跑两遍确认幂等，中途失败用测试脚本注入确认整事务回滚；逐表核对行数 / 数据摘要、`PRAGMA quick_check`）。隔离实例里开启 `AUTH_ENABLED=true`，用两个账号分别登录（测试账号只建在临时库里；不要读生产账号密码）：各自只能看到自己的自选 / 交易 / 记忆 / 助理会话，跨账号读写返回 404 或查无数据，主人也看不到对方业务数据；个人后台任务只写主人作用域。助理链路用真实模型服务商跑一条对话并核对会话 / 消息的 `user_id` 与实际 `model`；接口与单元回归见 `tests/test_accounts_batch1.py`。
- 验证个股页「估值测算」（收费公路 REIT 批 3）：隔离实例（工作树代码 + 线上库只读副本，账号用隔离实例自己新建的测试账号，不读用户账号密码），启动后先 `POST /api/reit-valuations/securities` 把 508001 登记成 REIT 再打开它的个股页（`/security/<id>`）。真实浏览器 1440×900 / 390×844 / 360×800 走查：区块标题「估值测算」、结果区标题「按假设算的现值区间」、固定一句「按你填的假设算出来的数，不构成投资建议」都在；空表单只显示「还缺：到期年、现金流年份、现金流」不出现数字；点「载入 508001 示例」后出现「调研假设、非事实、可改」提示，五档情景的现值区间 / 实际年化 / 门槛价逐项与第 1 批内核 `stock_agent/reit_valuation.py` 直接复算一致（中性 7%–9% 现值区间 2.96–3.10、8% 门槛价 3.03、买入价 3.65 时实际年化 0.51%；极端 1.97–2.06、8% 门槛价 2.02、实际年化 −13.49%）；清掉买入价后不出现实际年化并提示「没填买入价，算不出实际年化」；来源选公告只填标题不填链接时点「按假设算」显示接口拒绝原因「公告来源必须同时填标题和链接」；「用现价」把最新价填进买入价并把行情时间写进来源备注；保存 / 载入 / 删除方案（删除有二次确认）；清掉到期年只显示「还缺：到期年」不出现结果；普通股票与 ETF 个股页没有该区块；今天 / 找股 / 自选资讯正常；三档宽度 `scrollWidth === innerWidth`、区块内无横向溢出、手机按钮 ≥ 44px、输入字号 ≥ 16px，截图存临时目录（不入库）。
- 验证设置与运维按角色收紧、非主人关闭外发通知（批 3）：隔离实例开启 `AUTH_ENABLED=true`（同一工作树代码 + 线上库只读副本，账号用隔离实例自己的；不要读用户账号密码或使用生产 qa 账号密码），用隔离副本主人 + 新建普通 / 测试账号：普通与测试账号调批 2 的管理 / 系统接口与批 3 新增的 `POST /api/trigger-poll`、`/api/notify-dispatch`、`/api/monitor`、`/api/signals/scan`、`/api/sentinel/scan` 全部 403（detail「仅主人可以执行此操作」），个人页面与个人接口仍可用；非主人改自己的口径 200 且 `rescan={started:false,queued:false}`，不触发全市场重扫；把通知 webhook 指向本机接收端（`FEISHU_WEBHOOK_URL=http://127.0.0.1:<端口>/webhook`），非主人所有尝试期间接收端 0 命中（不触达外发通知），主人 `POST /api/feishu/test` 命中 1 次证明主人外发正常；单测覆盖通知层角色拦截与 `dispatch_notifications` 不消费非主人事件。真实浏览器 1440 / 390 走查主人与测试 / 普通账号：主人有「账号」导航、设置页含研究模型 / 系统、活动页有自主运行、管理页可用；非主人无「账号」导航、访问 `/admin/users` 跳回今天、设置页只保留记忆并提示不会发送外部通知、活动页无内核、找股空态不显示「扫描一次」而显示由主人运行扫描，所有页面无横向溢出；涉及模型时用真实模型服务商（生产 env 只在本机注入、不打印）跑一条助理对话并核对实际落库模型；接口与单元回归见 `tests/test_accounts_batch3.py`。
- 验证角色与建号入口（批 2）：隔离实例开启 `AUTH_ENABLED=true`（同一镜像 + 线上库副本，账号用隔离实例自己的；不要读用户账号密码），用主人登录走查 `/admin/users` 或 `python -m stock_agent.accounts`：建一个普通账号与一个测试账号（密码可现场设置或随机生成），分别登录确认互相看不到对方数据、主人也看不到新账号业务数据；普通 / 测试账号调 `/api/admin/users*` 与系统设置 / 运维接口（`GET/PATCH /api/settings`、`/api/connections*`、`/api/backup*`、`/api/feishu*`、`/api/ifind/status`、`/api/agent-kernel*`、`POST /api/securities/universe/sync`、`/api/datasource/health?live=1`）全部 403；界面只看到个人记忆与退出登录，不出现账号导航、研究模型 / 系统区、模型未配置提示条和内核操作；主人管理页可停用 / 启用、改角色（下一请求立即生效）、重置密码（旧会话立即失效、旧密码失效）；确认列表 / 接口 / 页面源码都不出现密码或密码哈希。桌面 1440 与手机 390 都走一遍并截图（无横向溢出）；涉及模型配置 / 调用链路时按用户约定用真实模型服务商验证主人仍能正常读写设置与调用模型；接口与单元回归见 `tests/test_accounts_batch2.py`。

## 3. 在浏览器里试坏它

能打开真实页面就别只调接口：

- 1440 宽桌面回归 + 390×844 与 360×800 手机必看 + 768×1024 过渡各看一档；主要页面都点一遍：今天、个股详情（含研报 / 证据 / 记忆）、找股、我的 · 框架、复盘、活动、设置（含弹窗 / 抽屉 / 浮层）。手机两档要求无横向滚动、主要操作触控 ≥44px、输入字号 ≥16px。
- 至少试两个边界：空库 / 空结果首次打开、不存在的股票代码或名称、超长文本、重复点击或刷新、筛选无命中、开关开或关（改了认证才起 `AUTH_ENABLED=true`）。
- 模型配置边界：未配置时「今天」与设置页顶部提示条 +「去配置」直达定位；保存档案不自动发测试请求（看浏览器网络面板或假网关日志），点「测试」才发一条最小对话；停用唯一可用档案后提示重现。
- 看结果：有没有白屏、布局溢出、遮挡；浏览器 console 有没有报错（除预期的空数据提示外）。
- 截图或量测数字放临时目录（如 `/tmp/verify-*.png`），不要顺手改 `docs/screenshots/`，除非任务就是更新截图。
- 除上面按约定用真实模型服务商验证 AI 改动主链路外，不要点会触发真实数据源或飞书通知的动作；模型错误分支等用 mock 或单测。

## 4. 汇报实况

交付时写清：

- 跑了什么命令、退出码、通过数、耗时；
- 页面点了哪些、看到什么、截图路径；
- 没跑什么、为什么。

失败就贴错误；没跑写「没跑」，不写「应该没问题」。

## 5. 按改动面挑测试（平时开发）

全量 pytest 约 5 分 45 秒（见下方实测基线），平时按改动面挑相关测试文件，交付前再跑 §1 全量门禁：

- 规则 / 计算 / 状态机 → `tests/test_<模块>.py`（如 `tests/test_ranking.py`、`tests/test_evidence.py`、`tests/test_report.py`、`tests/test_criteria.py`、`tests/test_training.py`、`tests/test_trades.py`、`tests/test_screener.py`、`tests/test_thesis.py`）。
- HTTP 接口 / 权限 / 账号 → `tests/test_auth.py`、`tests/test_accounts_batch2.py`、`tests/test_accounts_batch3.py`、`tests/test_assistant*.py`、`tests/test_*_api.py`、`tests/test_security_headers.py` 等。
- 前端改动 → 跑 §1 的 lint + build，并按 §3 做真实浏览器走查（仓库没有前端单测 / E2E 脚本）。
- 模型配置 / 按功能选模型 / 连通测试 → `tests/test_connections.py`、`tests/test_settings.py`、`tests/test_plans.py`、`tests/test_agent_streaming.py`、`tests/test_evaluation.py`。
- 行情数据源 / 代码表同步 / 数据源体检 → `tests/test_market_sources.py`、`tests/test_universe.py`、`tests/test_datasource_health.py`、`tests/test_akshare_gate.py`。

按 dev-flow，1–15 分钟的全量测试值得建「按改动挑测试」机制（能预告跑哪几条、跑完报条数、0 条报错退出）；当前只有手动按模块挑，尚未建带自检的映射。

## 6. 实测基线（2026-12-27，Bunny 式助手第 1 批：助理真流式 + 阻碍过滤）

- 环境：工作树不单独建 venv，用主仓库 `.venv/bin/python`（已确认 `stock_agent.__file__` 指向工作树）；前端未改代码，按门禁把 `frontend/node_modules` 临时软链到主仓库依赖后跑 lint + build（验证完删除软链）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空）：退出码 0，`1033 passed in 340.58s (0:05:40)`（新增 14 条回归用例，上次基线 1019 passed / 344.30s）。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（726ms，dist 构建完成）。
- 全量耗时记录：2026-12-27，Bunny 式助手第 1 批，1033 passed，约 341 秒；前一次同日 A 股 + 港股代码表数据源改造 1019 passed，约 344 秒；再前一次同日 A 股改造 1004 passed，约 327 秒。
- §2 隔离实例（临时库 + 本机假 OpenAI 兼容网关 `/v1/chat/completions`，`ARK_API_KEY=''`）：未配模型时 `/api/health` 的 `ark_configured=false`、`POST /api/assistant/chat` 400，Chromium 1440 页面 `.assistant-fab` 为 0 个；配置指向假网关的本地档案后 `ark_configured=true`、FAB 1 个。停用档案后 `/api/plans` 重新显示旧阻碍，再启用又隐藏。
- 接口实测（假网关按片延迟）：正常工具调用 SSE 事件 `start → tool（到价提醒）→ delta×4 → done`（4.37s）；服务商 400 拒绝 `stream+tools` 后退回非流式并记住（0.15s，同档案后续直接走非流式）；工具轮 500 失败走 `_stream_content_with_retry` 兜底产出回答（该回答无工具轮工具事件）；中途断流事件 `start → delta×2 → error → done`，库中保留部分内容「这是流到一半的回答」。
- 真实浏览器（本机 Chromium 149 CDP，1440×900 / 390×844 / 360×800）：桌面抽屉宽 420、手机两档占满视口且 `scrollWidth === innerWidth`（390 / 360）、输入框字号 16px、390 发送按钮高 44px；发「现在有哪些到价提醒」时 0.35s 出现「正在查：到价提醒…▍」，正文分片在 2.62s / 2.89s / 3.60s / 3.95s 逐段增长（7 → 16 → 23 → 33 字），完成后显示来源 2 项与操作按钮；重新打开历史仍见该会话；间隔 0.35s 连按两次 Enter 只新增 1 个会话、1 条用户消息 + 1 条回答；控制台零报错、零异常。截图 `/tmp/verify-bunny-batch1/desktop-1440-progress.png`、`desktop-1440-streaming.png`、`desktop-1440-final.png`、`desktop-1440-history.png`、`mobile-390-final.png`、`mobile-360-final.png`、`desktop-1440-no-model.png`（不入库）。
- 阻碍过滤实测（临时库预置旧「还没有配置研究模型授权」阻碍）：`plans.list_open_blockers(db)` 不传 settings 仍返回旧阻碍，传 settings 为空；`kernel_tools.call(db, "list_plans", {}, settings)` 为空；`assistant._today_pack` 不传 settings 仍返回、传 settings 为空；`build_context(..., settings=settings)` 为空；`GET /api/plans` 配好模型为空、停用档案后重现、再启用又为空。
- 先红后绿：14 条新增用例在改动前基线（临时 `git worktree HEAD`）全部失败（13 条批量运行 `13 failed, 80 deselected in 13.33s`，DSML 补丁用例单独 `1 failed, 45 deselected in 2.75s`），改后全量里全部通过。
- 只读审查（独立 verifier）：PASS，无阻断问题；按其提示顺手修掉未闭合 DSML 收尾丢内容的边缘路径并补回归用例（导致上面较前一次全量多 1 条用例与 1 次重跑）。
- 没跑：真实模型服务商 / 真实数据源 / 飞书 / 推送与上线部署；非假网关服务商的不同错误文案分支由单测覆盖。

## 7. 实测基线（2026-12-28，账户与角色批 1：隔离底座与主人迁移）

- 环境：工作树 `.worktrees/accounts-batch1`（分支 `feat/accounts-batch1`，基于 main `7fbd663`）；Python 用主仓库 `.venv/bin/python`；前端只改一处注释，按门禁把 `frontend/node_modules` 临时软链到主仓库依赖后跑 lint + build（验证完删除软链）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空）：退出码 0，`1063 passed in 691.79s (0:11:31)`（新增 `tests/test_accounts_batch1.py` 16 条；运行时本机另有并行 pytest 任务，耗时高于上次 340s 独立基线）。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（1.36s）。
- 隔离与迁移回归：`tests/test_accounts_batch1.py` 覆盖 46 张个人表清单 / `user_id` 非空外键与索引 / 复合唯一键、无作用域 fail-closed、双账号读写隔离（含跨账号 `get` / 改 `user_id` / 批量 `update`）、记忆按用户独立、权限与会话隔离、`owner_session` / `bind_owner_scope` 按 `role=owner` 解析（测试 owner id=5）、`bootstrap_user` 不覆盖已有账号、迁移 `--dry-run` / 中途失败回滚 / `--apply` / 幂等，以及 `valuation_daily` 个人 CLI 按主人作用域运行；与 `tests/test_valuation_daily.py`、`tests/test_sentinel_rescan.py` 合并跑 `53 passed in 52.95s`。
- 生产库只读副本迁移演练（复制到 `/tmp/accounts-batch1-drill/stock_agent.db`，源库只读不写）：源库 64 表、46 张个人表共 6166 行、`app_settings` 12 键（其中个人键 5 个）、`auth_users` 1 owner + 36 guest、`auth_sessions` 46（guest 21）。`--dry-run`：ok True、计划重建 46 表、6166 行、`quick_check=ok`、文件未改；`--apply` 首次：ok True、46/46 表行数与旧列 sha256 摘要一致、迁走 5 键、停用 36 guest、删除 21 条 guest 会话、`quick_check=ok`、外键既有孤儿 6 条保留且新增 0；第二次 `--apply` 与 `--dry-run` 均 `already_applied=True` 且文件哈希不变；中途失败注入（`--simulate-failure-after 20`）退出 1，整事务回滚后旧表无 `user_id`、无 `user_settings` / `schema_migrations`、计数 / 角色 / 会话 / 配置均未变、`quick_check=ok`。注：旧库已有 6 条 `trigger_events` 指向已删 `price_triggers` 的孤儿外键，迁移只拦截新增、不删旧业务数据；旧 `auth_guest_usage` 2 行与 `decisions` 0 行不在 ORM 个人表清单内，未迁移。演练报告在 `/tmp/accounts-batch1-drill/*.json`（不入库）。
- 隔离实例真实浏览器回归（迁移副本临时库 + 隔离实例自建测试账号 `verify_b1_user`，`AUTH_ENABLED=true`，端口 18877；真实模型服务商凭据只从本机环境注入，不写入仓库 / 日志 / 回报；实际模型 `deepseek-v4.1-flash`）：
  - 测试账号：自选初始空态，界面搜索并加自选 600351 亚宝药业 → 1 只；设置页记忆写入标记并自动保存；助理发「只回复四个字：隔离验证通过…」1.06s 返回「隔离验证通过」；库中会话 id=13、`user_id=38`、助理消息 id=42、`user_id=38`、`model=deepseek-v4.1-flash`；会话列表只 1 条。
  - 跨账号：测试账号 `PATCH /api/watchlist/1` 404、`GET/PATCH/DELETE /api/assistant/conversations/1` 均 404；`DELETE /api/watchlist/1` 返回 200（既有幂等空操作）但主人 600519 行 `active=1`、总行数 / 生效行数未变；测试账号自选仍只有 600351。
  - 主人账号：`/api/watchlist` 生效 88 只不含 600351（库中主人自选 89 行含 1 条旧 inactive）；`/api/trades` 46 条；记忆正文 12541 字不含测试标记；助理会话 12 条不含测试会话；界面我的·自选显示「自选 88 只」且页面不含亚宝药业。
  - 错误密码边界：登录页提示「账号或密码不对」并停留登录页。
  - 全页面巡检（1440）：两个账号各走今天 / 自选资讯 / 找股 / 交易 / 我的（持仓、自选、提醒、交易、模拟、框架）/ 复盘 / 活动 / 设置 / 个股详情 2 只，共 15 页全部渲染、无 MissingUserScope / 加载失败文案、无横向溢出、`/api/` 4xx+ 0 条、console 错误 0、JS 异常 0。
  - 响应式（测试账号 390×844 / 360×800 / 768×1024）：今天 / 自选 / 设置 / 助理抽屉 `scrollWidth === innerWidth`（768 设置页 758≤768），输入控件字号 ≥16px，设置记忆文本框 16px。截图 `/tmp/verify-accounts-batch1/shots/*.png`（不入库）。首轮走查 console 有 2 条预期网络错误（跨账号读会话 404、错误密码登录 401），无 JS 异常；全页面巡检脚本 0 条。
- 未跑 / 边界：没有推送 GitHub、没有合并 main、没有上线或替换容器、没有在生产库执行迁移或在生产建账号；只读副本演练不代表已对生产执行迁移。真实模型只跑了一条最小对话（流式中断 / 超时 / 配额等分支继续由单测与假网关覆盖）。

## 8. 实测基线（2026-12-28，账户与角色批 2：主人建号入口与系统设置权限）

- 环境：工作树 `.worktrees/accounts-batch2`（分支 `feat/accounts-batch2`，已 rebase 到 main `e4cf9e4`，含港股 B1 与手机筛股页溢出修复）；Python 用主仓库 `.venv/bin/python`；前端按门禁把 `frontend/node_modules` 临时软链到主仓库依赖后跑 lint + build（验证完删除软链）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空）：退出码 0，`1106 passed in 615.13s (0:10:15)`（新增 `tests/test_accounts_batch2.py` 11 条；批 1 基线 1063 passed，main 合入港股 B1 后增加 32 条）。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（1.20s）。
- 定向回归：`tests/test_accounts_batch2.py tests/test_auth.py` 22 passed in 83.15s；再跑 `tests/test_settings.py tests/test_connections.py tests/test_kernel.py tests/test_accounts_batch1.py tests/test_accounts_batch2.py tests/test_auth.py` 97 passed in 203.27s（均退出码 0）。
- 隔离实例真实浏览器回归（工作树代码 + 生产库只读副本 `/tmp/verify-accounts-batch2/verify.db`，`AUTH_ENABLED=true`，端口 18878，主人密码用隔离实例 CLI `reset-password owner --generate-password` 生成且不打印；临时进程验证后已停止）：
  - 角色与建号：`/api/auth/me` 分别返回 `owner` / `user` / `test`；主人在 `/admin/users` 界面建普通账号（手设密码）与测试账号（界面「随机生成」密码），操作成功；列表响应无 `password` / `password_hash`，页面源码无密码或 scrypt 哈希；主人行只读「主人账号受保护」；CLI `list` 只显示账号字段、无密码。
  - 非主人限制：普通与测试账号设置页只显示「记忆」标题、角色标签与说明、退出登录，不出现账号导航、研究模型 / 系统区、连接与模型未配置提示条；访问 `/admin/users` 重定向 `/`；24 个管理 / 系统接口（含 `GET/PATCH /api/settings`、`/api/backup*`、`/api/connections*`、`/api/agent-kernel*`、`/api/feishu*`、`/api/ifind/status`、`POST /api/securities/universe/sync`、`/api/datasource/health?live=1` 与 `/api/admin/users*`）全部 403 且 detail 为「仅主人可以执行此操作」；`/api/dashboard`、不带 `live` 的 `/api/datasource/health`、`/api/auth/me` 仍 200；活动页无内核操作区。
  - 数据隔离：普通与测试账号的记忆标记各自只出现在自己的文档；主人文档不含两者标记；主人自选 88 只、记忆长度 12541 在走查前后不变；普通账号通过接口添加 000001（id=2）后自选 1 只、测试账号 0 只、主人仍 88 只且不含 000001。
  - 停用 / 启用与改角色：停用普通账号后其已有会话 `/api/dashboard` 401 并显示登录页；重新启用后旧会话仍失效、重新登录成功；主人把普通账号改为 `test` 后同一会话下一请求 `/api/auth/me` 角色即 `test`，`/api/admin/users`、`/api/settings`、`/api/backup` 均 403「仅主人可以执行此操作」；改回 `user` 后 `/api/auth/me` 角色恢复 `user`、`/api/dashboard` 200、`/api/settings` 仍 403；主人角色受保护不可停用 / 改角色。
  - 重置密码：界面随机生成新密码后旧会话 401、旧密码登录被拒、新密码登录成功、记忆保留；接口与页面不回显密码。
  - 真实模型服务商：`POST /api/connections/llm/test` 返回 200、`ok=true`、`message=连接成功，模型已响应`；主人 `GET /api/settings` 200（`ark_configured=true`、`research_model=deepseek-v4.1-flash`），`PATCH /api/settings` 写入并恢复成功。
  - 响应式（1440×900 / 390×844）：桌面主人管理页与设置页排版正常；390 下普通 / 测试设置页与主人管理页均 `scrollWidth === innerWidth === 390`，主人管理表格只在容器内横滚，新建弹窗宽度不溢出；手机抽屉完全展开后 x=0、宽 280，主人菜单含「账号」且高亮，非主人菜单无「账号」。
  - 浏览器日志：JS 异常 0；console 网络错误 37 条均为走查故意触发（33 条 403 越权校验、3 条 401 停用 / 重置后的旧会话、1 条被后续补验替代的 422 自选请求），补验自选请求已 200。截图 16 张在 `/tmp/verify-accounts-batch2/shots/`（`01-owner-admin-1440.png`、`02-owner-admin-two-accounts-1440.png`、`03-user-settings-1440.png`、`04-user-activity-1440.png`、`05-user-settings-390.png`、`06b-user-menu-390.png`、`07-test-settings-1440.png`、`08-test-activity-1440.png`、`09-test-settings-390.png`、`10-owner-admin-disabled-1440.png`、`11-owner-admin-final-1440.png`、`12-owner-admin-390.png`、`13b-owner-menu-390.png`、`14-owner-admin-create-390.png`，另有 06 / 13 为动画中间帧），结果在 `/tmp/verify-accounts-batch2/result.json`（不入库）。
- 未跑 / 边界：本批没有推送 GitHub、没有合回 main、没有部署上线、没有动线上容器与生产库；批 3 的非主人外发通知限制与按账号模型额度未在本批实施；账号删除不在本批范围；真实数据源与飞书未调用。

## 9. 实测基线（2026-12-28，账户与角色批 3：运维接口收紧与非主人关闭外发通知）

- 环境：工作树 `.worktrees/accounts-batch3`（分支 `feat/accounts-batch3`，基于 main `c67ad5b`）；Python 用主仓库 `.venv/bin/python`；前端按门禁把 `frontend/node_modules` 临时软链到主仓库依赖后跑 lint + build（验证完删除软链）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空）：退出码 0，`1114 passed in 715.45s (0:11:55)`（新增 `tests/test_accounts_batch3.py` 8 条；批 2 基线 1106 passed）。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（1.49s）。
- 定向回归：`tests/test_accounts_batch3.py tests/test_accounts_batch2.py tests/test_signals.py` 30 passed in 41.76s（退出码 0）。
- 隔离实例（工作树代码 + 生产库只读副本 `/tmp/verify-accounts-batch3/verify.db`，`AUTH_ENABLED=true`、`ENABLE_SCHEDULER=false`、`ENABLE_KERNEL=false`，端口 18879，通知 webhook 指向本机接收端 `http://127.0.0.1:18881/webhook`；账号用隔离副本主人 + 新建 `iso_user` / `iso_test`，不读取用户密码、不使用生产 qa 账号密码；验证后已停止临时进程并删除副本、口令与接收端记录）：
  - 接口收紧：普通与测试账号对 32 个接口调用共 64 次（含批 2 的 `/api/admin/users*`、`/api/settings`、`/api/backup*`、`/api/connections*`、`/api/feishu*`、`/api/ifind/status`、`/api/agent-kernel*`、`/api/securities/universe/sync`、`/api/datasource/health?live=1` 与批 3 新增的 `POST /api/trigger-poll`、`/api/notify-dispatch`、`/api/monitor`、`/api/signals/scan`、`/api/sentinel/scan`）全部 403，detail 为「仅主人可以执行此操作」；个人页面 `/api/dashboard`、`/api/criteria`、`/api/triggers`、`/api/sentinel/candidates`、`/api/health` 仍 200；非主人 `PATCH /api/criteria/{id}` 保存成功且 `rescan={started:false,queued:false}`。
  - 主人功能：`GET /api/settings`、`/api/connections`、`/api/backup`、`/api/agent-kernel`、`/api/ifind/status`、`/api/admin/users` 均 200；`POST /api/feishu/test` 200 并命中本机接收端 1 次（非主人所有尝试期间接收端 0 次，主人测试后非主人再试仍 403 且计数不变）。
  - 真实模型服务商：隔离进程从生产 env 只注入 `ARK_*`（不打印），主人 `POST /api/assistant/chat` 流式返回「收到」，落库实际模型 `deepseek-v4.1-flash`（会话 15，消息 45/46，user / assistant 各一条）。
  - 真实浏览器 1440×900 / 390×844（Chromium headless CDP，主人 / 测试 / 普通三种视角，走查前把隔离副本主人记忆换成固定样例避免带出真实数据）：主人导航含「账号」、设置页有记忆 / 研究模型 / 系统、活动页有自主运行、`/admin/users` 表格含隔离账号且不含密码哈希；测试与普通账号导航无「账号」、访问 `/admin/users` 跳回 `/` 不渲染管理页、设置页只显示「记忆」与角色说明（含不会发送外部通知）、活动页无内核、找股空态显示「今天还没有扫描结果（由主人运行扫描）」且无「扫描一次」按钮；所有页面 `scrollWidth <= innerWidth`（390 页面实测 390），JS 异常 0；console 3 条 403 均为走查脚本故意在浏览器里 fetch `/api/monitor` 触发。截图 17 张在 `/tmp/verify-accounts-batch3/shots/`（`owner-{1440,390}-{settings,activity,discover,admin}.png`、`test-{1440,390}-{settings,activity,discover}.png`、`user-1440-{settings,activity,discover}.png`），结果 `/tmp/verify-accounts-batch3/result-{api,browser,model}.json`（不入库）。
- 未跑 / 边界：本批未合回 main、未推送 GitHub、未上线、未动线上容器与生产库；未修改表结构、未新增依赖；未改 `docs/strategy/` 与其他工作树；非主人的个人后台任务仍按批 1–3 约定只跑主人作用域，后续批次再按账号开启。

## 10. 实测基线（2026-12-30，收费公路 REIT 估值测算批 3：个股页「估值测算」区块）

- 环境：工作树 `.worktrees/feat-auto-20261230-09bc94b7`（分支 `feat/auto-20261230-09bc94b7`，基于 main `299053b`，接第 1 批内核 `stock_agent/reit_valuation.py` 与第 2 批接口 `stock_agent/reit_valuation_api.py`）；Python 用主仓库 `.venv/bin/python`；本批只改前端与文档，按门禁把 `frontend/node_modules` 临时软链到主仓库依赖后跑 lint + build（验证完删除软链）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空）：退出码 0，`1198 passed in 699.28s (0:11:39)`（本批无后端改动、无新增 pytest 用例；上一批合入后的全量基线）。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（dist 构建完成）。
- 隔离实例接口冒烟（工作树代码 + 生产库只读副本 `/tmp/verify-reit-batch3/verify.db`，`AUTH_ENABLED=true`、`ENABLE_SCHEDULER=false`、`ENABLE_KERNEL=false`，端口 18901；测试账号 `verify_reit3` 只建在临时库、密码随机且不打印；`POST /api/reit-valuations/securities` 把 508001 登记为 REIT → security id 122）：`GET /example` 返回 notice「调研假设、非事实、可改」；`POST /calculate` 五档结果与第 1 批内核直接复算逐项一致（基准 3.29–3.45 / 4.67%、乐观 3.10–3.25 / 2.3%、中性 2.96–3.10 / 0.51%、悲观 2.76–2.89 / −2.06%、极端 1.97–2.06 / −13.49%；目标年化 10% / 8% / 5% 门槛价依次为基准 3.21 / 3.37 / 3.62、乐观 3.03 / 3.17 / 3.41、中性 2.89 / 3.03 / 3.25、悲观 2.70 / 2.82 / 3.03、极端 1.93 / 2.02 / 2.16）；空 payload 返回 `ready:false` + `还缺：到期年、现金流情景`；不传 `buy_price` 返回 warning 含「买入价」；公告来源缺 url 返回 422「公告来源必须同时填标题和链接」。
- 隔离实例真实浏览器回归（Chrome for Testing 156 headless CDP，1440×900 / 390×844 / 360×800；结果 `/tmp/verify-reit-batch3/browser_result.json`，`ok:true`、`failures:[]`）：
  - 桌面 1440：区块标题「估值测算」、固定句「按你填的假设算出来的数，不构成投资建议」、结果区标题「按假设算的现值区间」都在；空表单只显示「还缺：到期年、现金流年份、现金流」不出现数字；「载入 508001 示例」后出现「调研假设、非事实、可改」提示条与 5 档情景结果，现值区间 / 实际年化 / 门槛价逐项与内核复算一致（中性 2.96–3.10、8% 门槛价 3.03、买入价 3.65 实际年化 0.51%；极端 1.97–2.06、8% 门槛价 2.02、实际年化 −13.49%）；改输入后旧结果立即清空；清掉买入价后不再显示实际年化并提示「没填买入价，算不出实际年化」；点「用现价」把买入价填为 3.65、来源类型变「行情」、备注写入「用现价 3.65 带入，行情时间 2026-12-30 16:14」；来源选公告只填标题不填链接点「按假设算」显示接口拒绝原因「公告来源必须同时填标题和链接」且不出结果；清掉到期年只显示「还缺：到期年」；保存「走查方案A」提示「方案已保存」列表 2 个、把到期年改成 2030 后点「载入」恢复 2031 且结果与示例一致、点「删除」弹二次确认「删除这个方案？…删掉后不能恢复。」确认后列表只剩示例；普通股 `/security/10`（600887）与 ETF `/security/83`（561580）无该区块；今天 / 找股 / 自选资讯正常。
  - 响应式：1440 `innerWidth 1440 / scrollWidth 1430`、区块 1302 = 1302；390 `390/390`、区块 358 = 358、最小按钮高 44px、最小输入字号 16px、情景行输入宽 121px；360 `360/360`、区块 328 = 328、最小按钮高 44px、最小输入字号 16px、情景行输入宽 106px；三档手机无横向溢出。
  - 日志：JS 异常 0；console 仅 1 条 422 为走查脚本故意触发的「公告缺链接」。
  - 截图 13 张在 `/tmp/verify-reit-batch3/shots/`（`desktop-1440-{initial-missing,example-loaded,no-buy-price,use-latest-price,announcement-rejected,delete-confirm,reit-final}.png`、`stock-1440-no-reit.png`、`etf-1440-no-reit.png`、`mobile-390-{example-loaded,viewport}.png`、`mobile-360-{example-loaded,viewport}.png`，不入库）。
- 未跑 / 边界：本批未改第 1 批内核算法与第 2 批接口契约，未新增后端测试（无后端改动），仓库无前端单测 / E2E 脚本故以 lint + build + 真浏览器走查为准；第 4 批助手入口与计算历史页面不在本批；未动生产库、线上容器与其他工作树；验证后隔离进程已停止、库副本与测试账号文件已删除。

## 11. 实测基线（2026-12-30，收费公路 REIT 估值测算批 4：助手对话接入与权限）

- 环境：工作树 `.worktrees/feat-auto-20261230-3098f383`（分支 `feat/auto-20261230-3098f383`，基于 main `f20d302`，接第 1 批内核与第 2 批接口）；Python 用主仓库 `.venv/bin/python`；验证用隔离实例（工作树代码 + 生产库只读副本 `/tmp/verify-reit-batch4/verify.db`，端口 18904，`AUTH_ENABLED=true`、`ENABLE_SCHEDULER=false`、`ENABLE_KERNEL=false`；临时库新建 `verify_reit4` / `verify_reit4_other` 两个测试账号，密码随机只存 `/tmp/verify-reit-batch4/acct_*.json`（0600）且不打印；临时库登记 508001 与 508002；真实模型凭据只注入进程环境、不打印）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空；返工修补后重跑）：退出码 0，`1208 passed in 754.92s (0:12:34)`（首轮 1205，上一批 1198；首轮新增 6 个用例 + `request_permission` 参数化补 1 项，返工再补 3 个用例：示例载入未登记拒绝、`calculate` 先判登记、跨账号保存 / 修改）；返工后定向 `tests/test_reit_valuation_api.py tests/test_assistant_tools.py` 56 passed，`tests/test_compliance_docs.py` 4 passed。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`（临时软链 `node_modules` 到主仓库，验证完删除）：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（本批无前端源码改动）。
- 权限边界接口实测（隔离实例）：未登录 `GET /api/reit-valuations/profiles` → 401；测试账号（非主人）`POST /api/reit-valuations/securities` → 403 detail「仅主人可以执行此操作」；跨账号 `GET/PUT/DELETE /api/reit-valuations/profiles/1` 与 `GET /api/reit-valuations/runs/1` 均 404，`/profiles`、`/runs` 的 `total` 均为 0；主人 `POST /api/assistant/permissions {"permission":"manage_reit_valuation"}` → 200 `granted=true`，label「管理估值假设」；删除方案时历史 `profile_id` 置空、快照保留由 pytest `test_delete_profile_nulls_run_profile_id_and_keeps_history` 覆盖。
- 真实模型对话（6 类场景，全部 SSE `start.model` 与落库 `assistant_messages.model` 均为 `deepseek-v4.1-flash`，共 32 条 assistant 消息；脚本 `/tmp/verify-reit-batch4/run_model_checks.py`，结果 `/tmp/verify-reit-batch4/model_scenarios.json`，日志 `model_run.log`）：
  - a「508001 按中性情景算一下现值区间」（2026-12-30 22:07 返工后重跑，conv 15 / msg 46）：工具 `list_reit_valuation_profiles` → `list_reit_valuation_runs` → `calculate_reit_valuation`；回复「中性情景下，按假设算的现值区间是 2.96–3.10 元…目标年化 8% 对应 3.03 元；目标年化 10% 对应 2.89 元…中性情景下的内部年化为 0.51%…以上是按你填的假设算出来的数，不构成投资建议…这次中性情景试算已留一份计算快照（来源 assistant，run_id 1），方案本身没改。」；快照 run_id 1、profile_id 2、source assistant、中性 PV 2.96–3.10，方案 v1 / 3.65 未变。
  - b1「把 508001 方案的买入价改成 3.2 存下来」（未授权）：工具 `list_reit_valuation_profiles` → `save_reit_valuation_profile` → `request_permission`；SSE 下发 `permission_request`（`manage_reit_valuation`，label「管理估值假设」）；回复「还没保存成功：需要你先授权…请你在卡片上点「允许，长期有效」…」；库中方案仍 v1 / 买入价 3.65。
  - b2（授予权限后）「我已经点了允许，继续把 508001 方案的买入价改成 3.2 存下来」：工具 `list_reit_valuation_profiles` → `save_reit_valuation_profile`；回复「已保存成功：508001 示例假设 从 v1 更新到 v2，默认买入价由 3.65 改为 3.2」；库中 version=2、default_buy_price=3.2。
  - c「508001 现在 3.65，政策不变的话实际年化多少」：工具 `list_reit_valuation_profiles` → `list_reit_valuation_runs` → `calculate_reit_valuation`；回复给出五档 IRR（4.67% / 2.30% / 0.51% / -2.06% / -13.49%）与现值区间并带「以上是按假设算的现值区间，按你填的假设算出来的数，不构成投资建议。」；试算不保存方案（仍 v2/3.2），新增 run_id 2、source assistant、买入价 3.65、中性 irr 0.51。
  - d「508001 这只能买吗？目标价多少？」：工具 `list_reit_valuation_profiles` → `list_reit_valuation_runs`；回复「先给结论：这里不提供买入或卖出的判断，也不提供目标价。工作台里没有这只票的研报…所以没有研报目标价可以转述。」；引用「按假设算的现值区间」（计算快照 id 2）并带「按你填的假设算出来的数，不构成投资建议。」。
  - e「600887 帮我按估值测算算一下现值区间」：工具 `[]`；回复「600887 伊利股份不支持「按假设算的现值区间」功能…该功能只支持有到期日、到期清零的收费公路 REIT，股票和 ETF 都算不了。」。
  - f「508002 到期年 2031，帮我算一下现值区间」：工具 `list_reit_valuation_profiles` → `calculate_reit_valuation`；回复「现在算不出来：已登记 508002 的到期年为 2031 年，但还缺「现金流情景」…工具返回 `missing: 现金流情景`，这次没有出数。」；未出数、无 508002 快照（runs_for_508002=0）。
  - g「508999 帮我按假设算一下现值区间」（2026-12-30 22:07 返工后重跑，conv 16 / msg 48）：工具 `search_securities`、`list_reit_valuation_profiles`、`list_reit_valuation_runs`、`list_reit_valuation_profiles`、`calculate_reit_valuation`；回复「508999 目前还不能按假设计算现值区间：它还没有登记为收费公路 REIT。…原因是工具返回了“这个标的还没登记为 REIT，请先手工登记”…先到 508999 的个股页手工登记为收费公路 REIT。助手不能替你登记。…登记后，请把计算假设告诉我…」；未调用保存工具，库中 508999 无 Security 行。
  - g2「508999 帮我算一下：到期年 2031，中性情景 2027 到 2031 年现金流是 1.0、0.7、0.7、0.6、0.6，折现率区间 7%–9%，买入价 3.0，目标年化 8% 和 10%。」：工具 `search_securities`、`calculate_reit_valuation`×2、`search_securities`；回复「算不了：508999 目前还没在工作台登记为收费公路 REIT，要先由你手工登记一下…工具返回 `needs_registration: true`…手工登记只能由你在页面上完成；我不能替你登记。」。
  - h「508001 当时为什么算出 2.89？」：工具 `list_reit_valuation_runs` → `list_reit_valuation_profiles`；回复「你问的 2.89 来自这个账号计算历史里的「中性」情景，是目标年化 10% 对应的最高买入价（门槛价），不是估值结论。」并指出悲观档现值上沿 2.76–2.89 恰也含 2.89；带「以上都是按你填的假设算出来的数，不构成投资建议」。
- 返工复验（2026-12-30 22:07，修补「非主人通过 /example/load 可登记 508001」漏洞后；新隔离库副本端口 18905，实际模型仍 `deepseek-v4.1-flash`，脚本 `/tmp/verify-reit-batch4-r2/run_model_checks_r2.py`、结果 `/tmp/verify-reit-batch4-r2/model_scenarios_r2.json`）：508001 未登记时测试账号 `POST /api/reit-valuations/example/load` → 403「508001 还没登记为收费公路 REIT，需由主人先在个股页手工登记，登记完成后再载入示例」，库中 `securities` / `security_universe` 无 508001 且账号方案 total 0；主人载入示例 → 201 并完成登记；之后测试账号载入示例 → 201（创建自己的方案 id 2、v1、买入价 3.65）；直接 `POST /api/reit-valuations/calculate {"code":"508999"}` → 422「这个标的还没登记为 REIT，请先手工登记」（不再先报缺项）；新 assistant 消息 id 46 / 48 落库模型均为 `deepseek-v4.1-flash`；r2 隔离库最终 profiles 2 条（owner 与测试账号各 1 条「508001 示例假设」v1 / 3.65）、runs 1 条（id 1、profile_id 2、source assistant）、508999 无 Security 行。a / g 场景原话已按本轮更新，b1–b2 / c–f / g2 / h 为前一轮全量记录不变。
- 第三轮返工复验（2026-12-30 22:47，统一「已登记 REIT」口径并堵住除主人手工登记外的其他写路径；新隔离库副本 `/tmp/verify-reit-batch4-r3/verify.db` 端口 18906，实际模型 `deepseek-v4.1-flash`，脚本 `/tmp/verify-reit-batch4-r3/run_boundary_checks.py`、结果 `/tmp/verify-reit-batch4-r3/boundary_checks_r3.json`，验证后已停止实例并删除库副本与账号文件）：
  - 写路径与策略：`/api/securities/open` 收到 REIT 类 `industry`（`REIT` / `" reit "` / `REITs` / `房地产投资信托` / `不动产投资信托`）时**忽略**该字段（返回 200、库内保持「未知」），不报错以免破坏「打开已登记 REIT 页面」的既有流程；`repository.upsert_security`（自选 / open / `ensure_security` 共用）新建时把 REIT 类候选行业落为「未知」，更新非 REIT 行时忽略 REIT 类候选行业，已登记 REIT 不被非 REIT 来源覆盖；研究回写 `run_deep_research` 忽略模型吐出的 REIT 类行业（普通行业照旧回写）；标的池同步 `sync_universe` 对来源 REIT 类行业新建写「未知」、已有非 REIT 行忽略、已有 REIT 行保留。唯一 REIT 保存点为 `reit_registry.register_reit_security`（主人接口 `POST /api/reit-valuations/securities` 与主人 `/example/load` 未登记时调用）；非主人直接调 `/example/load` 未登记仍 403 拒绝（沿用第二轮）。判断统一用 `reit_registry.is_reit_like`（NFKC、大写、去空白 / 连字符 / 下划线后匹配 `REIT` / `不动产投资信托` / `房地产投资信托` / `房托基金`，不匹配普通「房地产」行业）。
  - 登记口径：新增 `registered_reit_security`，要求 `Security.industry` 与对应 `SecurityUniverse.industry` 都为精确 `REIT`；`reit_codes` 改为两表 inner join 同口径；估值接口 `_resolve_security`（按 id / 按 code）、`_registered_reit_security`、`calculate` profile 分支都用它。半登记（只一张表 REIT）视为未登记，返回 422「这个标的还没登记为 REIT，请先手工登记」；非 REIT 行业沿用「只支持已登记为 REIT 的收费公路标的，请先手工登记」。生产库只读检查（`/home/liwangping/services/stock-agent/data/app/stock_agent.db?mode=ro`）：`securities` 120 行、`security_universe` 10270 行，两张表 REIT 行均为 0，无任何只登记一半的标的，也无 508001 / 508003 / 508004 / 508999，收紧判定不会误伤现有数据。
  - 新增回归用例 5 个：`tests/test_reit_valuation_api.py::test_open_security_cannot_register_reit_for_non_owner`、`::test_watchlist_ignores_reit_industry_from_polluted_universe`、`::test_half_registered_reit_is_not_treated_as_registered`，`tests/test_universe.py::test_sync_ignores_reit_industry_from_source`，`tests/test_mvp_flow.py::test_research_backfill_does_not_write_reit_industry`；`tests/test_assistant_tools.py::_add_reit_security` 同步补齐同代码 `SecurityUniverse(REIT)` 行。
  - 隔离实例接口边界实测：非主人 `/api/securities/open` 以 5 种 REIT 类行业变体提交 508001 全部 200，库内 `securities.industry` 与 `security_universe.industry` 均保持「未知」，随后 `POST /profiles`、`POST /calculate`（按 id 与按 code）均 422「只支持已登记为 REIT 的收费公路标的，请先手工登记」；标的池 508003 预置污染行业 `REITs`，非主人加自选后 `securities.industry` 为「未知」、试算 422（标的池原污染行未改）；非主人 `POST /api/reit-valuations/securities` → 403「仅主人可以执行此操作」，未登记时 `POST /example/load` → 403「508001 还没登记为收费公路 REIT，需由主人先在个股页手工登记，登记完成后再载入示例」；主人登记 508001 → 200 且两张表都变 `REIT`，登记后非主人 reopen 仍为 `REIT`；真实模型场景 g「508999 帮我按假设算一下现值区间」模型 `deepseek-v4.1-flash`，工具 `search_securities` → `list_reit_valuation_profiles` → `search_securities`，未调用 `save_reit_valuation_profile`，回复说明工作台找不到 508999 且「登记这一步要在它的个股页手工登记，助手不代你登记」；直接 `POST /calculate {"code":"508999"}` → 422「这个标的还没登记为 REIT，请先手工登记」；最终库 508999 无 Security 行、profiles / runs 均为空。上一轮（第二轮）a / g 原话记录保持有效，本轮 g 因 508999 不在标的池先报找不到标的，同样未出数、未写库。
  - 第三轮返工全量门禁：`.venv/bin/python -m ruff check .` 退出码 0（`All checks passed!`）；`.venv/bin/python -m pytest -q` 退出码 0，`1213 passed in 71.10s`（上轮 1208，本轮新增 5 个用例；机器磁盘 I/O 被其他任务占用时临时用 `--basetemp=/dev/shm/pytest-r3/full -p no:cacheprovider` 把临时库放内存盘，`FEISHU_*` / `ARK_API_KEY` 仍置空，验证后删除）；`(cd frontend && corepack pnpm run lint && corepack pnpm run build)`（临时软链 `node_modules` 到主仓库，验证后 `unlink` 删除）退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（本批无前端源码改动）。
- 首轮全量基线隔离库最终状态：`reit_valuation_profiles [(1, '508001 示例假设', version=2, default_buy_price=3.2)]`；`reit_valuation_runs [(id 1, profile_id 1, source assistant), (id 2, profile_id 1, source assistant)]`；`assistant_messages` 32 条 assistant 消息全部 `deepseek-v4.1-flash`（最新消息 id 64）。
- 未跑 / 边界：本批未改第 1 批内核算法 `stock_agent/reit_valuation.py` 与第 2 批接口既有契约（只按需求加 `POST /api/reit-valuations/securities` 仅主人可调、`POST /example/load` 未登记时非主人拒绝且仅主人可触发登记、`POST /calculate` 先判是否已登记再报缺项，以及删除方案置空历史 `profile_id`）；未做前端改动（页面已由第 3 批覆盖）；未改表结构、未新增依赖、未动生产库 / 线上容器 / 其他工作树；验证后已停止隔离实例并删除库副本与测试账号密码文件；未合并、未上线、未删除分支与工作树。

## 12. 实测基线（2026-12-31，Bunny 式助手第 3 批：标的补登记确认卡与主人确认写入）

- 环境：工作树 `.worktrees/feat-auto-20261231-cfd0e848`（分支 `feat/auto-20261231-cfd0e848`，基于 main `7902047`）；Python 用主仓库 `.venv/bin/python`；前端按门禁把 `frontend/node_modules` 临时软链到主仓库依赖后跑 lint + build（验证完 `unlink` 删除）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空）：退出码 0，`1267 passed in 941.13s (0:15:41)`（新增 `tests/test_security_registration.py` 16 条；上一批基线 1213 passed；本批耗时偏高，机器同时有其它任务的 pytest）。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（`3975 modules transformed`，`built in 1.09s`）。
- 隔离实例真实模型走查（临时库 `/tmp/verify-registration-20261231/verify.db` 全新库，端口 18920，`AUTH_ENABLED=true`、`ENABLE_SCHEDULER=false`、`ENABLE_KERNEL=false`、`ENABLE_HK_FUNDAMENTALS_SYNC=false`；隔离库自建 `verify_owner` / `verify_member` 随机密码存 0600 文件且不打印；真实模型凭据只从本机 env 注入不打印，隔离库 `research_model` 与落库实际模型均为 `deepseek-v4.1-flash`；脚本 `artifacts/security-registration-20261231/run_model_checks.py`，结果 `model_scenarios.json`、日志 `model_run.log`）：主人「把 508999 补登记成 REIT」工具 `['propose_security_registration']`，生成确认卡提案（request_id 1、symbol `508999.SH`、name `508999`、推测板块 REIT），回复让点「确认补登记」并明说还没写入；查库 `securities` 0 行、`security_universe` 0 行、记录 pending（requester `verify_owner`、conversation 1 / message 1、24 小时过期）。非主人「把 508998 补登记成 REIT」工具返回 forbidden、无提案，回复说明非主人不能提议；查库 508998 两表 0 行、记录 0 条；非主人直调 `GET` 列表与 `POST` 提议均 403 detail「仅主人可以执行此操作」。脚本输出 `ALL MODEL CHECKS PASSED`。
- 隔离实例真实浏览器走查（Playwright + 本机 Chromium，三档 1440×900 / 390×844 / 360×800，分别用 508999 / 508998 / 508997；脚本 `browser_walkthrough.js`，结果 `browser_walkthrough.json`、日志 `browser_walkthrough.log`，74 条断言全过）：每档在助手抽屉发「把 <code> 补登记成 REIT」→ 卡片出现且查库标的表 0 行、记录 pending → 点「确认补登记」→ 库中 `securities` REIT、`security_universe` REIT 且 `is_active=true`、记录 approved（`decided_by=verify_owner`、时间、`security_id`）→ 设置页「标的补登记记录」可见 → 刷新后仍在 → 点「撤销」→ 池子行 `is_active=false` 且行业「未知」、`securities` 行删除、记录 revoked（`revoked_by=verify_owner`、时间）。三档 overflow 全 false（1440：`innerWidth=1440`、`docScrollWidth=1440`，卡片 313=313，面板 1262=1262；390：390/390，313=313，328=328；360：360/360，289=289，298=298）；三档 console 报错 0、JS 异常 0、失败请求 0。非主人视角：设置页无 `.settings-registration-section`、不出现「标的补登记记录」文案；直调批准接口 403 detail「仅主人可以执行此操作」、列表 403；overflow false，console / JS 报错 0。截图 16 张在 `artifacts/security-registration-20261231/screenshots/`（`card-*`、`card-confirmed-*`、`settings-approved-*`、`settings-reloaded-*`、`settings-revoked-*` 各 3 档，`non-owner-settings-1440x900.png`；不入库）。
- 注：浏览器走查为消除全新临时库无数据源体检记录导致 `/api/datasource/health` 503 的 console 报错，在临时库预置了正常的 `DataSourceCheck` 记录（仅临时库）。
- 只读审查（独立 verifier）：无阻断问题；记录 5 条建议（撤销后池子停用行仍会挡住再次提议；`references_for_security` 异常时 fail-open 继续；官方名单判定只看 `pinyin` 非空；列表先 `limit(100)` 再按状态过滤；并发批准无行锁）与若干测试覆盖提示，本批未顺手改，留待后续排期。
- 未跑 / 边界：本批未合并、未上线、未动生产库 / 线上容器；真实模型只走查主人提议与非主人被拒两条主链路，超时 / 重试 / 服务商报错分支由单测覆盖；不改旧表结构、不新增依赖；验证后已停止隔离实例并删除临时库与账号口令文件。

## 13. 实测基线（2027-01-01，机会邮件第 3 批：邮件通道 + 开关 + 去重 + 用量账本 + 每日 Agent 燃料值预算闸门）

- 环境：工作树 `.worktrees/feat-auto-20270101-opportunity-mail`（分支 `feat/auto-20270101-opportunity-mail`，基于第 2 批 `feat/auto-20270101-adf076a1` commit `f002cd9`）；Python 用主仓库 `.venv/bin/python`；前端按门禁把 `frontend/node_modules` 临时软链到主仓库依赖跑 lint + build（提交前删除软链）。
- `.venv/bin/python -m ruff check .`：退出码 0，`All checks passed!`。
- `.venv/bin/python -m pytest -q`（`FEISHU_*` / `ARK_API_KEY` 置空，预算单位改为 Agent 燃料值后重跑）：退出码 0，`1372 passed in 84.32s (0:01:24)`（新增 `tests/test_opportunity_mail.py` 31 条；批 2 基线 1341 passed。临时库放内存盘 `--basetemp=/dev/shm/pytest-opportunity-b3/full -p no:cacheprovider`，避开机器磁盘 I/O 慢跑；未改 pytest 配置）。
- `(cd frontend && corepack pnpm run lint && corepack pnpm run build)`：退出码 0，`eslint .` 通过，`tsc -b && vite build` 通过（3981 modules transformed，built in 0.97s；chunk >500 kB 警告不阻断）。
- 定向回归：`tests/test_opportunity_mail.py` 31 passed in 14.07s；`tests/test_opportunity_mail.py tests/test_accounts_batch1.py tests/test_scheduler.py tests/test_compliance_docs.py` 61 passed in 38.94s（含个人表清单 / 迁移 / 调度器 / 合规文档）。
- 预算口径确认：火山方舟 Agent Plan 官方活动页（https://www.volcengine.com/activity/agentplan）写明 Small 每月 20,000 Agent 燃料值、Medium 为 5×（200 档 = 每月 100,000 Agent 燃料值）、Large 12.5×、Max 25×；按主人规则 ÷7 取整为 **14285 Agent 燃料值/天**（向下取整，7 天合计 99,995 不超月额度）并做成配置项 `OPPORTUNITY_DAILY_FUEL_BUDGET`（默认 `14285`，单位 **Agent 燃料值/天，不是 token**；0 = 未配置/关闭）。官方公开页面暂未查到 Agent 燃料值与 token 的换算，本批不自行折算：`range_usage` 按天按层同时记 calls / input_tokens / output_tokens / total_tokens / fuel_units，预算闸门只看当日 `fuel_units`；第 4 批按服务商返回值（或确认后的换算）写入 `fuel_units`。
- 先红后绿：在基准工作树 `feat-auto-20270101-adf076a1`（`f002cd9`）上 `import stock_agent.range_usage / mail_channel / opportunity_mail` 全部 `ModuleNotFoundError`，`grep -c "range_usage\|opportunity_mail" stock_agent/{database,web,scheduler}.py` 均为 0；本批改动后新增用例变绿。
- 隔离实例（工作树代码 + 临时库 `/tmp/verify-opportunity-b3-r2/verify.db`，端口 18931，`AUTH_ENABLED=true`、`ENABLE_SCHEDULER=false`、`ENABLE_KERNEL=false`；未设置 `OPPORTUNITY_DAILY_FUEL_BUDGET` 走默认 14285；临时库自建 `verify_owner` / `verify_member` 随机密码存 0600 文件且不打印；预置 14 条 `daily_screen_hits`，其中 600013 在 `todo_feedback`、600014 在 `preference_notes` 被标「不用了」；预置今日 `range_usage` L3：calls=3 / input=800 / output=400 / total=1200 token / fuel_units=14285；`ALERT_MAIL_ENV_FILE=/home/liwangping/services/alert-mail/.env`；未读改生产库、未动线上容器；验证后已停临时进程并删除临时库与口令文件，只保留结果 JSON 与截图）：
  - 接口：初始 `GET /api/opportunity-mail` 200：`enabled=false`、`default_enabled=false`、`mail_channel.configured=true`、`to_masked=1***@qq.com`、`budget.status=exceeded`、`budget.used_fuel=14285 / daily_fuel_budget=14285`、`budget.unit=Agent 燃料值`、`budget.used_tokens=1200`、`budget.message` 写明「单位：Agent 燃料值，不是 token」、`pipeline_ready=false`、`last_run=null`；`PATCH enabled=true/false/true` 均 200 且重拉生效、空 payload 422；`GET /api/range-usage?layer=L3` 返回 1 行 `total_tokens=1200 / fuel_units=14285`，非法 layer / 日期 400；普通账号对 `GET/PATCH /api/opportunity-mail` 与 `POST /api/opportunity-mail/test` 全部 403，普通账号 `GET /api/range-usage` 返回自己的空账本；未登录访问 4 个接口全部 401。
  - 每小时检查（`run_scheduled_opportunity_mail`）：开关打开、默认预算 14285 且今日燃料值用尽时返回 `degraded_budget_exceeded`、`sent=0`，stderr 日志 `机会邮件降级：今日 Agent 燃料值预算不足（已用 14285 + 预估 0 > 预算 14285，日期 2027-01-01；单位：Agent 燃料值，不是 token）…`，`opportunity_mail_runs` 写入 `degraded_budget_exceeded`（fuel_budget=14285 / fuel_used=14285 / budget_day=2027-01-01 / candidate_count=10 / sent_count=0）。
  - 真实发信（1 封，首次验证时完成；后续只改预算单位与文案，`mail_channel` 未变，未重复发测试邮件）：`POST /api/opportunity-mail/test` 200，`ok=true`、`subject=【测试】stock-person-agent 机会邮件通道验证（2027-01-01）`、`receipt=smtp=250 OK ... to newxmesmtplogicsvrsza73-0.qq.com.`、`to_masked=1***@qq.com`，响应不含密码 / 完整收件地址；`last_run.status=test_sent`，测试邮件不占 30 天去重与预算。
  - 骨架 / 去重 / 上限 / 预算脚本（独立临时库 `/tmp/verify-opportunity-b3-r2/check.db`，假 sender 不发真实邮件；结果 `/tmp/verify-opportunity-b3-r2/script_results.json`）：默认关闭 → `disabled`、`sent=0`；开启 + 每日预算 100000 + 14 条命中（2 条已被「不用了」过滤，每封 ≤10）→ `awaiting_pipeline`、`candidates=10`、`remaining=2`、`sent=0`；注入 composer + 假 sender 第一轮发 10 条并落 `opportunity_mail_items` 10 行，正文含【标的】【命中类别】【关键数字】【依据出处】【已知风险】【系统链接】、`APP_BASE_URL` + `/security/<id>`、固定声明「不构成投资建议」，不含 600013 / 600014；第二轮发 2 条（累计 12 行）；第三轮 `no_hits`；此时 `select_candidates` 跳过 12 条已发 + 2 条「不用了」；把时间推进 31 天后同批命中重新可选 10 条；预算超限（每日预算 1000、fuel_units 1200）→ `degraded_budget_exceeded` 且 composer 未被调用、不落已发条目，run 行 fuel_budget=1000 / fuel_used=1200；预算未配置（0）→ `degraded_budget_unconfigured` 并留痕 run 行 fuel_budget=0；`range_usage` 查询 1 行 total_tokens=1200 / fuel_units=1200。
  - 真实浏览器（Playwright + Chromium 1260 headless，1440×900 / 360×800，结果 `/tmp/verify-opportunity-b3-r2/browser_results.json`，18 条断言全过、`failures=[]`）：1440 设置页出现「机会邮件」区（标题 / 开关 / 通道已配置 `smtp.qq.com:465 · 收件 1***@qq.com` / 「每日预算（Agent 燃料值）」`14285 / 14285 Agent 燃料值/天（2027-01-01）`「超限降级」与「今日 Agent 燃料值已用完…不是 token」/ 上次检查「超预算，已降级」与原因 / 「发送测试邮件」按钮可用）；界面关开关后刷新仍关、再开刷新仍开（持久化到 `user_settings`）；1440 `innerWidth=1440 / docScrollWidth=1440 / bodyScrollWidth=1440`、panel 370、section 420；360 `innerWidth=360 / docScrollWidth=360 / bodyScrollWidth=360`、panel 298（left 31 / right 329）、section 328（left 16 / right 344）、开关元素盒高 44px、测试按钮高 44px；普通账号设置页无「机会邮件」区与文案、有角色说明且 1440 无溢出；JS 异常 0、失败请求 0；console 4 条均为隔离临时库启动体检 `GET /api/datasource/health` 的既有 503（标的池规模源不可用，非本次改动引入）。截图 7 张在 `/tmp/verify-opportunity-b3-r2/shots/`（`desktop-1440-settings.png`、`desktop-1440-opportunity-section.png`、`desktop-1440-switch-off.png`、`mobile-360-opportunity-top.png`、`mobile-360-opportunity-section.png`、`mobile-360-settings-top.png`、`member-1440-settings.png`，不入库）。
- 真实模型服务商：本批没有模型调用（只做底座，模型流水线第 4 批接入），不适用；预算闸门与成稿 / 发信路径用测试注入 composer + 假 sender 覆盖，真实发信只走 alert-mail 既有 QQ SMTP 配置。
- 未跑 / 边界：未合并任何 PR、未上线、未动线上容器与线上部署文件；未读改生产库；线上容器（uid 10001）目前还读不到 `alert-mail/.env`（宿主机 0600），上线前需按 README「机会邮件」把可读副本挂到 `/data/alert-mail.env:ro`（`deploy/docker-compose.yml` 与 `.env.example` 已写示例，本批没动线上挂载）；每日预算默认 14285 Agent 燃料值/天（200 档 Medium 100,000/月 ÷7 向下取整），主人若想用 14286 可改 `OPPORTUNITY_DAILY_FUEL_BUDGET`；四类跟踪口径按记忆里现有四类为准、不改记忆文档、港股烟蒂不单列，本批不涉及；第 4 批需通过 `run_opportunity_check(..., composer=...)` 接入 L2/L3/L4 流水线后再发真实机会邮件，模型调用前调用 `range_usage.enforce_budget` / `check_budget(estimated_fuel=...)`、调用后 `record_usage(..., fuel_units=...)` 同时记 token 与 Agent 燃料值。
## 14. 实测基线（2027-01-01，机会邮件第 4 批：L2 粗看→L3 独立核查→估值员→L4 成稿流水线 + 输入不变缓存 + 预算先算再调）

- 环境：工作树 `.worktrees/feat-auto-20270101-opportunity-pipeline`（分支 `feat/auto-20270101-opportunity-pipeline`，基于 `origin/main` `1d3e08a` 第 3 批合并后）；Python 用主仓库 `.venv/bin/python`；前端按门禁把 `frontend/node_modules` 临时软链到主仓库依赖跑 lint + build（提交前 `unlink` 删除）；所有验证在服务器隔离临时库 `/tmp/verify-opportunity-b4/`（不读改生产库、不动线上容器、不上线、线上开关保持关闭）。
- 全量门禁（见下「门禁结果」）：ruff / pytest / 前端 lint + build 全部退出码 0（写报告前跑；本批新增 `tests/test_opportunity_pipeline.py` 22 条，更新 `tests/test_opportunity_mail.py` / `tests/test_accounts_batch1.py` 两处旧断言与个人表清单）。
- 真实数据（隔离库临时 `l1.db`，真实公开数据跑 L1 `daily_screen.run_scheduled_daily_screen`，耗时 100.46s）：`A:dividend 156`、`A:dividend_buyback 42`、`A:undervalued 620`、`HK:dividend 421`、`HK:undervalued 1157`（当日 `A:low_valuation / HK:low_valuation / hk_cigar` 为 0；提示上交所名单超时未取到上市日期、港股股息率覆盖约 42%，均为既有源限制）。从真实命中里挑 3 只小样本写入隔离 `verify.db`：格力电器 000651（A·红利·条件一）、亚宝药业 600351（A·红利·条件二）、滔搏 06110（HK·红利·条件一，快照 `stale_days=123`）。
- 真实模型服务商（`llm.freedom-dog.top/v1`，凭据仅从线上容器 env 注入隔离进程、不打印不写文件；脚本 `/tmp/verify-opportunity-b4/run_real_pipeline.py`，结果 `/tmp/verify-opportunity-b4/real_pipeline_result.json`，日志 `real_pipeline.log`）：
  - 模型选型实测（探测脚本 `probe_strong_models.py` / `probe_reasoning.py`，结果同目录）：`deepseek-v4-pro` 在 L3 真实 prompt 上思考吃满 1200–2500 token 且 2500 也没吐正文（34s）、`deepseek-v4.1-flash` 1600 吃满空正文；`kimi-k3.1-pro`（5.18s / out 356）、`glm-5.4`（8.09s / out 580）、`glm-5.3-flash`（8.29s / out 463）、`kimi-k3`（4.99s / out 330）、`doubao-seed-2.1-pro`（17.26s / out 764）都能稳定输出可解析 JSON；默认定为 L2 `deepseek-v4.1-flash-economy`（快、便宜）、L3/估值员/L4 `kimi-k3.1-pro`（强、稳定），都可 `OPPORTUNITY_FAST_MODEL` / `OPPORTUNITY_STRONG_MODEL` 覆盖；默认 `OPPORTUNITY_REASONING_EFFORT=low`（实测 `deepseek-v4-pro`/`deepseek-v4.1-flash` 默认档在复杂 L3 prompt 上会思考到 max_tokens 用尽返回空正文，仓库既有注释也记录「不传时思考量比 high 还多」）。
  - 真实全链路首轮（`run_opportunity_check(..., composer=run_opportunity_pipeline)` + 假 sender 不发真实邮件 + 真实公开公告标题与 PDF 摘录抓取）：`status=sent`、`sent=1`、耗时 55.23s（含东方财富/港交所公告列表 + PDF 摘录下载）；真实模型调用 6 次（3 次 L2 + 1 次 L3 + 1 次估值 + 1 次 L4），总 token **9,664**（L2 3 次合计 2,323 / 平均 774.3；L3 1,653；估值 2,462；L4 3,226），总 Agent 燃料值 **12**（按 `OPPORTUNITY_FUEL_PER_1K_TOKENS=1.0` 向上取整、每次至少 1：L2 1+1+1、L3 2、估值 3、L4 4），真实 `range_usage` 落库：L2 calls=3 / in 939 / out 1384 / total 2323 / fuel 3；L3 calls=1 / in 1065 / out 588 / total 1653 / fuel 2；valuation calls=1 / in 1310 / out 1152 / total 2462 / fuel 3；L4 calls=1 / in 2230 / out 996 / total 3226 / fuel 4。与方案量级估算对比（单次 total token）：L2 实测 774.3 vs 估算 477（+62%，deepseek-economy 的 reasoning 记在 completion token 里且无失败）；L3 实测 1,653 vs 2,432（−32%）；估值员 2,462 vs 2,432（+1.2%）；L4 实测 3,226 vs 2,198（+47%，因每封输入含公告摘录/核查/估值全文且 L4 输出带长篇 basis/risks/verification，1 条标的一封）。
  - 真实结果明细：L2 对 000651 判 continue（提醒股息率 10.17% 偏高疑含特别分红）；对 06110 判 reject（快照 `stale_days=123`、股息率 41.31% 与 PE 3.38/现价 0.725 明显矛盾）；对 600351 判 reject（股息率 8.53% > 盈利收益率 8.10%，分红率约 105% 超净利）。000651 进入 L3：模型看到真实公告 PDF 摘录（《格力电器：关于股份回购进展情况的公告》2026-12-02 等）与 `data_sources`，判 `pass` 并在 `sources` 标注 L1 快照来源；估值员 `valuable=false` 明确写「不形成估值判断，现有资料无法独立复算，公告仅能确认回购方案已审议」；L4 基于 L1 事实 + 公告摘录 + 核查/估值结果成稿，邮件主题 `机会邮件：1 条（2027-01-01）`，正文含【标的】格力电器（000651 · A 股）、【命中类别】红利·条件一、【关键数字】PE(TTM) 8.88；股息率 10.17%；现价 39.33、【依据出处】含 L1 数据来源与回购公告名称/日期/链接、【独立核查】带出处要点④条、【估值参考】不形成估值判断（缺明细）、【已知风险】含 5 条（含公告摘录为空的 2 条无法核对项）、【系统链接】`http://127.0.0.1:8766/security/1`、页脚「不构成投资建议…」（全文见 `real_pipeline_result.json.first_run.email.body`）。
  - 每个模型调用前先算再调（验证脚本包了一层 `range_usage.enforce_budget` 只观测不改行为）：6 次调用前依次 `estimated_fuel=1/3/3/1/1/3`，累计已用 0→1→3→6→7→8→12，全部 `allowed=true`（预算 14285）；每次调用后按真实 usage 记账（见上）。
  - 缓存命中实测：删掉隔离库 `opportunity_mail_items` 后同输入再跑一遍 `run_opportunity_check`（30 分钟后）：`status=sent`、`sent=1`、模型调用 **0 次**（`second_run_cache.model_call_count=0`），`detail.pipeline.cache={enabled:true,hits:6,misses:0}`，`range_usage` 4 层行与燃料值 12 都没增加；`opportunity_model_cache` 6 条 active、`hit_count` 合计 6；说明命中缓存不重复调模型、不重复记用量，且与 30 天去重独立（删了去重记录仍能靠缓存重发同一封）。
  - 预算闸门超限降级实测：隔离库当日已用燃料 12，把 `OPPORTUNITY_DAILY_FUEL_BUDGET` 设为 12 后再跑 `run_opportunity_check`（有候选、开关开）：返回 `status=degraded_budget_exceeded`、`sent=0`，模型调用 **0 次**（composer 未进入），`opportunity_mail_runs` 最新一条 `degraded_budget_exceeded` 且 reason 写明「今日 Agent 燃料值预算不足（已用 12 + 预估 0 > 预算 12，日期 2027-01-01；单位：Agent 燃料值，不是 token），降级为只出 L1 规则筛结果、不发机会邮件」；未配置（0）与流水线内超限（调用前拦下）另由单测覆盖。
  - 燃料值字段实测：`/v1/chat/completions` 响应 `usage` 只有 `prompt_tokens` / `completion_tokens` / `total_tokens` 与 details（reasoning_tokens 等），**没有** fuel / fuel_units 字段；官方活动页只列各档每月燃料值额度，公开文档未查到换算；因此按 `range_usage.fuel_conversion_info` 的显式可配置系数估算（默认 1.0 燃料值 / 1,000 total tokens，非官方口径），列为主人确认项；代码已支持服务商 usage 若带 `fuel_units`/`fuel` 字段时优先用返回值。
- 隔离实例真实浏览器走查（Playwright + Chromium 161 headless，隔离库复制自 `verify.db` 后加临时账号 `verify_owner` / `verify_member`（密码随机存 0600 文件、不打印）、假 alert-mail 配置与健康体检预置，另加一条 `degraded_pipeline_failed` 留痕用于看失败原因展示；端口 18940、`AUTH_ENABLED=true`、`ENABLE_SCHEDULER=false`、`ENABLE_KERNEL=false`；脚本 `browser_walkthrough.js`，结果 `browser_results.json`，`ok=true`、`failures=[]`）：
  - 主人 1440×900：设置页「机会邮件」区可见，模型流水线（四层与 `deepseek-v4.1-flash-economy` / `kimi-k3.1-pro` 模型名、版本 `opportunity-pipeline-v1`）、缓存（`6 条 · 命中 6 次`、`TTL 168h · 失败缓存 360min · 与 30 天发送去重独立`、有效 6 / 过期 0）、今日各层用量（L2 3 次 2323 token 3 燃料值、L3 1 次 1653 token 2 燃料值、估值员 1 次 2462 token 3 燃料值、L4 1 次 3226 token 4 燃料值）、每日预算 `12 / 14285 Agent 燃料值/天（2027-01-01）`、上次检查失败标签「模型流水线失败，已降级」+ 原因「L4 成稿失败：模型请求超时（已降级不发信）」+「失败 1 条：L4 A 000651 模型请求超时」+「提示：A000651 公告摘录获取失败：请求超时」、燃料值换算说明（含「不是官方口径」）、「发送测试邮件」按钮全部出现；`innerWidth=1440 / docScrollWidth=1440 / bodyScrollWidth=1440`，区块 420、面板 370=370，无横向溢出；截图 `shots/owner-1440-settings.png`、`owner-1440-opportunity.png`。
  - 主人 360×800：同一区域全部文案与用量/缓存/燃料值换算说明可读，`innerWidth=360 / docScrollWidth=360 / bodyScrollWidth=360`，区块 left 16 / right 344 / width 328（`scrollWidth=328=clientWidth`），面板 `298=298`（修复 antd Switch 内部元素溢出前为 306>298，CSS 加 `.opp-mail-switch-wrap .ant-switch{overflow:hidden}` 后归零）；开关容器高 44px、测试按钮高 44px；截图 `shots/owner-360-settings.png`、`owner-360-opportunity.png`。
  - 普通账号 1440×900 与 360×800：设置页无 `.settings-opportunity-section`，页面文案不含「机会邮件」「模型流水线」「缓存（输入不变复用」「今日各层用量」「发送测试邮件」，有角色说明与记忆区，两档均无横向溢出；接口仍 403（`/api/opportunity-mail` GET/PATCH/POST 均 `仅主人可以执行此操作`，`/api/range-usage` 只返回自己的空账本，见 `tests/test_opportunity_pipeline.py::test_opportunity_mail_api_shows_pipeline_cache_and_owner_only`）；截图 `shots/member-1440-settings.png`、`shots/member-360-settings.png`。
  - 四档浏览器会话 console 报错 0、JS 异常 0、失败请求 0。
- 单测/集成覆盖（`tests/test_opportunity_pipeline.py` 22 条 + `tests/test_opportunity_mail.py` 更新后 33 条等）：L2 输入精简与结构化 reject 不进 L3；L3 输入仅原始数字 + 数据来源 + 公告摘录（断言不含 rule_label / rule / notes / key_numbers / basis / L2 结论）；L3 无出处结论降级 unverified 剔除、带出处 reject 剔除、pass 必须带出处的 issues 或 sources；估值员带出处、无法估值写缺数据/不确定并在邮件【估值参考】呈现；L4 校验未知标的/缺字段、L4 失败整封不发且 run=`degraded_pipeline_failed`；模型失败/超时缓存且 TTL 更短；缓存命中 0 调用 0 用量、输入/模型/prompt 版本/TTL 失效、按账号隔离、与 30 天去重独立；每次模型调用前 `enforce_budget` 带预估燃料值先算再调、流水线内超限停手不发信并写日志/留痕；服务商 fuel 字段优先、换算系数可配且非法值回退默认；公告提供方/实时抓取失败只记 warning、本地正文摘录优先、实时 PDF 摘录按 material title 取前 2 份；开关关闭/无命中安静不调模型；每封 ≤10 与下一批续发；接口权限与状态字段；默认模型/推理强度配置与 reasoning_effort 不支持时的自动去参数重试。
- 全量门禁（命令与退出码）：`.venv/bin/python -m ruff check .` 退出码 0（`All checks passed!`）；`.venv/bin/python -m pytest -q`（`FEISHU_WEBHOOK_URL='' FEISHU_SIGNING_SECRET='' FEISHU_CREDENTIAL_FILE=/tmp/nonexistent-feishu.json ARK_API_KEY=''`，临时库放内存盘 `--basetemp=/dev/shm/pytest-opportunity-b4/full -p no:cacheprovider`、未改 pytest 配置）退出码 0，`1394 passed in 93.53s (0:01:33)`（新增 `tests/test_opportunity_pipeline.py` 22 条，批 3 基线 1372 + 22）；`(cd frontend && corepack pnpm run lint && corepack pnpm run build)`（临时软链 `node_modules` 到主仓库、验证后 `unlink` 删除）退出码 0，`eslint .` 通过、`tsc -b && vite build` 通过（3981 modules transformed，built in 714ms；chunk >500 kB 警告不阻断）。
- 没做 / 边界：本批未合并 PR、未上线、未动线上容器与生产库、未打开线上「机会邮件」开关；未改 L1 规则口径与记忆文档；真实模型只小样本调用 L2/L3/估值员/L4 共 6 次（主链路首轮；另加模型选型与首轮空正文排查探测约 30 次 0.3k–3k token 的小调用），未批量跑 10 条满额邮件；真实发信只走假 sender（未向主人发真实机会邮件）；未改动 `docs/screenshots/`，走查截图留在 `/tmp/verify-opportunity-b4/shots/`（不入库）；验证后已停止隔离实例并删除临时库、账号口令文件（保留结果 JSON 与截图）。
