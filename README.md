# stock-person-agent

[![CI](https://github.com/tree-freedom/stock-person-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/tree-freedom/stock-person-agent/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/tree-freedom/stock-person-agent)](https://github.com/tree-freedom/stock-person-agent/releases/latest)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Node](https://img.shields.io/badge/node-20%2B-green)

面向个人使用的 A 股、港股研究工作台。它自动收集公开披露材料，生成带证据的 1～3 年价值研究，维护催化剂与三种情景，并持续监控自选股，通过通知渠道推送重要变化。

仓库地址：<https://github.com/tree-freedom/stock-person-agent>。命令行入口为 `stock-agent` / `stock-agent-eval`。

English overview: an evidence-first A-share and Hong Kong stock research workbench built with FastAPI, SQLite and React. It collects public disclosures, produces evidence-backed research with catalysts and bull/base/bear scenarios, and monitors watchlists with multi-channel alerts. For research and education only — not investment advice. See the sections below (Chinese) for setup and usage; MIT licensed.

## 目录

- [界面](#界面)
- [已实现](#已实现)
- [本机启动](#本机启动)
- [使用流程](#使用流程)
- [连接](#连接)
- [飞书机器人](#飞书机器人)
- [数据和隐私](#数据和隐私)
- [导入 508001 自助研究包（命令行）](#导入-508001-自助研究包命令行)
- [行情数据源](#行情数据源)
- [数据源体检](#数据源体检)
- [Docker](#docker)
- [测试](#测试)
- [评测](#评测)
- [当前限制](#当前限制)
- [数据来源与使用声明](#数据来源与使用声明)
- [合规定位与免责声明](#合规定位与免责声明)
- [许可](#许可)

## 界面

以下截图由临时数据库与合成示例数据生成（行情为公开历史数据），不含任何真实持仓、交易或凭据。

| 今天 | 个股 |
| --- | --- |
| ![今天页：今日推荐、待处理阻碍与当前计划](docs/screenshots/today.png) | ![个股页：K 线、行情数据与估值回报](docs/screenshots/security.png) |
| **找股** | **我的 · 框架** |
| ![找股页：口径命中候选卡片](docs/screenshots/discover.png) | ![我的框架：四层规则只读快照](docs/screenshots/framework.png) |

## 已实现

- A 股、港股代码或名称识别
- 自选股、个人关注备注和研究历史
- 巨潮资讯 / HKEXnews 免费公告适配器
- AkShare 免费行情与估值快照
- 最近三年年报、最新财报与重大公告的自动下载和本地缓存
- 通用、银行、保险、券商、地产行业分析模板
- 多家模型服务商 OpenAI 兼容接口，支持多模型档案与按功能选模型（内置火山方舟 / DeepSeek / 通义千问 / Moonshot / OpenRouter / 本地 Ollama 预设）
- JSON Schema 提示、Pydantic 校验和失败修复
- 年报页码引用与来源清单校验
- 价值低估、价值陷阱、催化剂和 bull/base/bear 情景
- 工作日定时监控、休眠后补查、公告去重
- 多渠道通知（飞书 / 企业微信群机器人 / 通用 Webhook）推送重要告警和每周摘要
- 目标价区间、失效条件与到价触发器
- 固定节拍的后台任务：公告监控、哨兵口径扫描、估值与证据刷新、分钟级价格轮询、秒级通知分发
- 研究工作台（批 3 前端）：左侧导航「研究」（`/study`）列出研究项目；个股页「研究资料」按钮与「找股」/「今天」里的「深入研究」按钮进入同一个项目页（`/study/:securityId`），后两者点一下就直接发起资料收集（不再二次确认）；项目页显示收集阶段与逐份进度、可暂停、可看步骤与资料库、「还没查到」清单，资料可点开在抽屉里阅读原文或正文；项目页还有「笔记」「要盯的事」两个子块：笔记点进去就写、停手自动保存并留改动历史，上方「插入步骤表」把当前项目步骤清单生成 Markdown 表格插到光标处（表格只在自己的容器里横向滚动）；要盯的事一行一条、可填到期日，还能一键「转成判断点」进个股页判断清单并参加自动复核。研报生成会带上当前账号该项目已收集的资料与笔记摘要（只读本账号自己的数据）；到期要盯的事、到了下次复核日与被触发的失效条件会在今天页生成「研究复核」卡片（点「知道了」「不用了」走统一待办反馈），非主人账号不发外部通知；今天页计划区与复盘页能读到研究项目。笔记与要盯的事按账号存，只有自己看，别的账号和主人都读不到。
- 找股页支持自定义筛选、口径命中、市场榜单（涨幅 / 跌幅 / 成交额 / 换手率 / 市值 / 股息）与「每日筛选」——每天 18:15 的 0 模型规则筛（红利·条件一、红利·条件二、破净、低估值、港股烟蒂），每条件每市场默认前 20、可展开全部；缺数据明确标注「缺数据」而不是 0，已在自选 / 已持仓 / 金融只标注不排除；结果落 `daily_screen_hits` 表，与红利每日筛选共用一张表、同一个页面；只做事实整理，不调模型、不发外部消息、不自动加自选或建研究项目（点「研究」才建）；港股筛选提供可编辑的烟蒂研究口径预置（严格净净资产、净现金>市值、宽口径深价值、风险观察）
- 机会邮件（第 3 批底座 + 第 4 批模型流水线与缓存 + 关注股票更新）：设置页「机会邮件」开关（存 `user_settings`，默认关闭＝最安全档）与只主人接口 `GET/PATCH /api/opportunity-mail`、`POST /api/opportunity-mail/test`；每天 **08:00、17:00（Asia/Shanghai）** 各一次「机会检查」（不再每小时 :25），邮件分「一、新筛出的机会」与「二、关注中的股票更新」两板块：关注池只读合并主人自选 / 最新持仓 / 股票分析员关注清单 JSON（`OPPORTUNITY_WATCHLIST_FILE`，默认 `/data/opportunity_watchlist.json`），按 market+code 去重并记录来源标签；触发包括新命中 L1 规则（同走模型流水线、同股同规则 30 天去重）、进入关注区间（分析员结构化 trigger 或 PE/PB 三年分位从 >20% 降到 ≤20% 的固定规则）、新变化（新公告 / 估值分位变动 ≥10 个百分点 / 价格变动 ≥10% / 新增关注，7 天冷却）；首次建池只记基线不整池群发；已通知事件与基线持久化在个人表 `opportunity_watch_events`（按账号隔离），每封合计 ≤10 条、新机会优先、剩余位置给关注更新、超出留待下一轮；第 4 批起按 **L2 粗看硬伤 → L3 独立核查 → 估值员 → L4 成稿发信** 四层漏斗运行（`stock_agent/opportunity_pipeline.py`，通过 `run_opportunity_check(..., composer=...)` 注入）：L2 用便宜快模型只看精简命中信息并输出继续/硬伤；L3 只拿原始数字与公告摘录（不含筛选结论）挑错、结论必须带可核对出处，无出处不得作为依据、不合格剔除、无法核实标 unverified 剔除；估值员独立给估值判断/关键假设/依据，无法估值明确写缺数据/不确定，不写目标价/买卖建议；L4 只基于已核实事实成稿，邮件模板固定含标的、命中类别与关键数字、依据出处、已知风险、`APP_BASE_URL` 指向的个股页链接与固定声明「不构成投资建议」（另附【独立核查】【估值参考】）；模型名可配（`OPPORTUNITY_FAST_MODEL` 默认 `deepseek-v4.1-flash-economy`、`OPPORTUNITY_STRONG_MODEL` 默认 `kimi-k3.1-pro`，复用现有 `ARK_*` / 模型档案的地址与 Key）；任何模型失败/超时/解析失败优雅降级并留痕，不把半成品当成品发信；新增个人表 `opportunity_model_cache`（按账号隔离的模型结果缓存：层/模型/prompt 版本/事实摘要/公告摘录不变则命中，不重复调用、不重复记用量；成功默认 7 天、调用失败默认 6 小时、解析/校验失败最长 30 分钟失效（L4 按条数给 max_tokens，截断时提高上限重试一次，不把截断内容当成功）；与 30 天发送去重分开）、`range_usage`（按天按层 L1/L2/L3/L4/valuation 累计 calls、输入/输出/合计 token 与 Agent 燃料值 `fuel_units`，配 `GET /api/range-usage`）、`opportunity_mail_items`（同股同规则 30 天去重）与 `opportunity_mail_runs`（检查/降级/测试邮件留痕，`detail.pipeline` 记流水线 trace）；每次模型调用前 `check_budget` / `enforce_budget` 先算再调，超限或未配置降级为只出 L1 规则筛结果、不调模型、不发机会邮件并写日志与留痕；每日预算用 `OPPORTUNITY_DAILY_FUEL_BUDGET`（单位 **Agent 燃料值/天，不是 token**，默认 `14285`＝200 档 Medium 100,000/月 ÷7 向下取整，0＝未配置）；官方未公开 Agent 燃料值↔token 换算且服务商响应无燃料值字段，换算做成显式可配置项 `OPPORTUNITY_FUEL_PER_1K_TOKENS`（默认 `1.0` 燃料值/1,000 total tokens，向上取整、总量 >0 至少 1；非官方口径需主人确认，服务商返回 fuel 字段时优先用返回值）；每封最多 10 条（新机会 + 关注更新合计）、主人点过「不用了」不再发、开关默认关闭、未开启或无新机会也无关注更新时安静不动作
- 找股页顶部「官方指数对照」（自定义指数 A 批）：A 股 / 港股切换，六条官方指数（上证指数、沪深300、中证500、恒生指数、恒生中国企业指数、恒生综合指数）显示最新点位、当日涨跌、近 1 月 / 年初至今 / 近 1 年涨跌，以及带截至日期和官网来源链接的银行 / 四大行权重；卡片写明「官方指数含四大行，仅作对照」「点位为第三方转发，以指数公司公布为准」，取不到就显示「暂不可用」，不显示 0 或旧值冒充
- 技术派 / 基本面派 / 风控三路并行判断 + 交叉对账
- React + Ant Design + Vite 研究工作台，FastAPI 提供 JSON API
- Docker 容器化部署（非 root 运行、健康检查）
- 可选的应用内账号登录与按账号数据隔离（默认关闭，本机直接使用；公网部署时开启账号密码保护）
- 公募 REIT 个股页的「估值测算」：所有沪深公募 REIT 通用，按你填的逐年现金流、每档可选的最后一年额外回收（残值／退出价）、折现率区间、买入价与目标年化算「按假设算的现值区间」、实际年化与门槛价；到期年可选，留空按情景年份算（最多 50 年）；可保存 / 载入 / 删除自己的假设方案，可一键载入 508001 示例（调研假设、非事实、可改）；缺项只提示「还缺：…」，不编现金流、到期年或买入价
- 助手对话里的「估值测算」：可查当前账号保存的假设方案与最近计算历史，可路口头假设或按已保存方案试算（试算不保存方案，但留来源为 assistant 的计算快照）；保存、修改或删除假设方案需先授权「管理估值假设」（manage_reit_valuation），未授权先出权限申请卡；回复统一用「按假设算的现值区间」并带「按你填的假设算出来的数，不构成投资建议」，不给目标价和买卖建议，缺项只列缺什么不出数；只支持公募 REIT（到期年可选、可填期末残值），股票和 ETF 不支持；补登记标的改为「助手提议 → 主人在确认卡上点确认」：助手只能生成确认卡和待批准记录，不能直接登记，批准 / 拒绝 / 撤销与设置页「标的补登记记录」仅主人可用

## 本机启动

需要 Python 3.11+ 和 Node.js 20+。首次启动先构建前端：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
cd frontend
corepack pnpm install
corepack pnpm run build
cd ..
```

编辑 `.env`（模型服务也可以在启动后到界面里配置；下面的 `ARK_*` 只在没有可用模型档案时兜底）：

```dotenv
# 可选：模型服务环境变量（没有模型档案时兜底）
ARK_API_KEY=你的Key
ARK_BASE_URL=https://ark.cn-beijing.volces.com/api/coding/v3
ARK_MODEL=ark-code-latest

# 可选：旧版群自定义机器人；推荐在「设置 → 系统 → 连接」里配置
FEISHU_WEBHOOK_URL=
FEISHU_SIGNING_SECRET=
```

不想先改 `.env` 也可以：启动后到「设置 → 系统 → 连接」里配模型服务、通知渠道与 iFinD，连接中心优先于环境变量。没有可用模型时，「今天」页与设置页顶部会固定提示「还没有可用的模型服务」，点「去配置」直达「设置 → 连接 → 模型服务」。

启动：

```bash
python app.py
```

打开 [http://127.0.0.1:8766](http://127.0.0.1:8766)。也可以运行 `stock-agent`（命令行入口保留旧名兼容）。

前端开发时可另开终端运行 `cd frontend && corepack pnpm dev`，`/api` 默认代理到本地后端 `http://127.0.0.1:8766`（先运行 `python app.py`）；后端地址用 `VITE_API_TARGET` 覆盖，前端端口用 `STOCK_AGENT_DEV_PORT` 覆盖。生产模式由 FastAPI 直接托管 `frontend/dist`。

## 使用流程

1. 输入 `600519`、`00700` 或公司名称加入自选股。
2. 打开股票详情并点击“开始首次研究”。
3. 等待后台完成资料收集、PDF 解析、行情获取和模型分析。
4. 刷新详情页查看报告、原始证据和历史版本。
5. 「今天」看智能体按记忆挑的今日推荐、待处理阻碍、当前计划与原有待办（每条可「问助理」）；「找股」按口径卡、自定义筛选、市场榜单或每日筛选挑票；「我的」管理持仓 / 自选 / 提醒 / 交易；「复盘」看差距卡、记忆摘要与实盘复盘；AI 助理能自己调只读工具查行情 / 财务 / 提醒 / 判断点 / 公告原文，用户要设到价提醒时它只出「建议卡」，点确认才创建；你在对话里纠正它（例如「以后别这样」「记错了」）时它只出带日期和你原话的「记忆纠正确认卡」，点「确认写入」才写进记忆的「偏好与纠正」；用户明确要求时它还能在授权后移出自选 / 改关注理由 / 发起或停止研究 / 暂停、恢复、删到价提醒 / 处理估值信号 / 对今日推荐与阻碍表态 / 判定判断点 / 往记忆追加一句 / 保存、修改或删除公募 REIT 的估值假设方案 / 往某只票的研究笔记追加一段 / 给某只票加一条要盯的事（读研究项目与读资料是只读工具，不需要授权；研究笔记只追加不覆盖、留改动历史；回答的来源列表会写清用了哪份资料和哪段笔记），遇到没权限的操作会先出「权限申请卡」，点「允许，长期有效」后同类操作长期可用（下单、记交易、改设置不开放，仍需到对应页面手动操作）。要补登记标的（例如「把 508999 补登记成 REIT」）时，助理只会生成「补登记确认卡」，点「确认补登记」才写入标的表；这份操作不申请长期权限，记录持久保存在设置页「标的补登记记录」（只主人可见）里，可批准 / 忽略 / 撤销，非主人调用相关接口返回 403；旧的直接登记接口不再可用。
6. 公告监控、哨兵扫描、估值刷新、记忆整理、计划与今日推荐、价格提醒按后台节拍自动运行；提醒在个股页或「我的 → 提醒」设置，重要告警和周报通过已配置的通知渠道推送。

默认节拍（Asia/Shanghai）：记忆整理每小时 :05 / :35；计划与阻碍每小时 :10 / :40；今日推荐每小时 :20 / :50；机会检查每天 08:00、17:00（开关默认关闭；第 4 批起按 L2 粗看→L3 独立核查→估值员→L4 成稿，预算内且通过核查才发机会邮件；邮件含新筛出的机会与关注中的股票更新两个板块）；公告监控工作日 08:30、12:30、18:30、22:30；哨兵口径扫描每日 18:10；每日规则筛 18:15（0 模型，只落表与页面展示）；证据刷新 18:20；判断点复核 18:40；研究复核提醒 18:45（按账号逐个跑）；估值刷新 17:00；信号扫描 19:05；标的池同步 08:40（行业同步 08:45 / 08:50）；数据源体检每小时第 7 分；价格轮询每 5 分钟；通知分发每 30 秒；数据库备份每日 03:00；周日 20:00 推送周报。

后台任务相关环境变量：`ENABLE_SCHEDULER=true`、`PRICE_POLL_MINUTES=5`、`NOTIFICATION_DISPATCH_SECONDS=30`、`UNDERVALUED_THRESHOLD_PCT=20`、`MULTI_ROLE_ENABLED=true`、`ENABLE_HK_FUNDAMENTALS_SYNC=false`、`ENABLE_B_SHARE_AUTO_RESEARCH=false`。机会邮件相关：`ALERT_MAIL_ENV_FILE`（容器内默认 `/data/alert-mail.env`，复用 alert-mail 的 QQ SMTP 配置，只读 `SMTP_*` 键）、`OPPORTUNITY_DAILY_FUEL_BUDGET`（每日预算，单位 **Agent 燃料值/天，不是 token**；默认 `14285`：火山方舟 Agent Plan 官方活动页 200 档 Medium 每月 100,000 Agent 燃料值（Small 20,000 × 5），按主人规则 ÷7 向下取整、7 天合计 99,995 不超月额度；设为 `0`＝未配置，行为固定为只出 L1 规则筛结果、不调模型、不发机会邮件）。第 4 批流水线 / 缓存相关：`OPPORTUNITY_FAST_MODEL`（默认 `deepseek-v4.1-flash-economy`）、`OPPORTUNITY_STRONG_MODEL`（默认 `kimi-k3.1-pro`）、`OPPORTUNITY_REASONING_EFFORT`（默认 `low`）、`OPPORTUNITY_LLM_TIMEOUT_SECONDS`（默认 180）、`OPPORTUNITY_CACHE_ENABLED`（默认 true）、`OPPORTUNITY_CACHE_TTL_HOURS`（默认 168）、`OPPORTUNITY_CACHE_FAILURE_TTL_MINUTES`（默认 360）、`OPPORTUNITY_FUEL_PER_1K_TOKENS`（默认 1.0，非官方换算估算，需主人确认）、`OPPORTUNITY_LIVE_ANNOUNCEMENTS`（默认 true）、`OPPORTUNITY_LIVE_ANNOUNCEMENT_EXCERPTS`（默认 true）、`OPPORTUNITY_ANNOUNCEMENT_LOOKBACK_DAYS`（默认 120）、`OPPORTUNITY_WATCHLIST_FILE`（分析员关注清单 JSON 路径，默认与 `DOCUMENT_DIR` 同级的 `/data/opportunity_watchlist.json`；文件缺失或格式错只降级为空清单，不影响发信）。`ENABLE_B_SHARE_AUTO_RESEARCH` 默认关闭：B 股缺可解析的财报/重大公告源，自动排队深研会每天白失败；关闭后 A 股自动深研不受影响，个股页手动发起研究不受影响，设为 `true` 并重启即可恢复 B 股自动深研。港股烟蒂股数据底座默认关闭；设 `ENABLE_HK_FUNDAMENTALS_SYNC=true` 后每日 09:00 刷新港股证券/公司元数据、17:40 写入财报与行情快照（Asia/Shanghai）。首次可先运行 `.venv/bin/python -m stock_agent.hk_fundamentals bootstrap` 建库并核对，再打开开关。A 股全市场行情由交易所官方名单定成员，新浪全表做备源；港股代码表仍由新浪港股全表定成员（中文名与行情），港交所官方名单做备源/交叉校验；东财完整时当加速层，不可用时 A 股退回腾讯批量估值（不提供 60 日涨跌幅），港股 PB 继续缺省。

## 连接

打开「设置 → 系统 → 连接」，可以直接在界面里配置所有外部服务，不用改 `.env`：

- **通知渠道**：飞书（扫码连接应用机器人，或填群自定义机器人 Webhook）、企业微信群机器人、通用 Webhook（通知时 POST `{source, title, body, link}` 的 JSON）。可以同时配多个，通知会一起发，任意一个成功即算发出。
- **模型服务**：任意 OpenAI 兼容接口，可保存多条模型档案（名称、接口地址、默认模型、API Key、启停）。弹窗内置服务商预设，选中自动填地址与模型名；本机地址（`localhost` / `127.0.0.1`）可留空 Key。保存不会自动发请求，点该档案的「测试」才发一条最小对话确认能通（同一档案 5 秒冷却）。默认档案会显示在「连接」主行的「当前默认」摘要里。
- **按功能选模型与运行参数**：在「设置 → 模型设置」里，默认所有功能（研究 / 助理 / 后台整理 / 复盘草案 / 评测）跟随研究模型；也可以给某个功能单独指定另一条档案与模型名（该功能的数据就发给对应服务商，见 `PRIVACY.md`）。同处可调运行参数：超时时间、失败重试次数、研究材料上限（未设置时取 `LLM_TIMEOUT_SECONDS` / `LLM_MAX_RETRIES` / `RESEARCH_CONTEXT_CHARS`）。
- **iFinD（同花顺）**：填访问令牌即可启用行业分类等增强数据；测试只确认令牌已保存，不发起真实调用，避免消耗当日额度。

连接保存在本机 `data/connections.json`（`0600` 权限），界面只显示「是否已设置」，不回显密钥明文（编辑已有档案时留空表示不改），留空保存不会覆盖已存密钥；位置可用 `CONNECTIONS_FILE` 覆盖。优先级是**模型档案 > 环境变量**：删除或停用档案就回退到默认档案或 `.env`，老部署零改动。

### 常见服务商怎么填

打开「设置 → 系统 → 连接 → 模型服务 → 添加模型」，在「服务商」下拉选预设会自动填入接口地址与默认模型；预设只是填表辅助，保存的仍是地址、模型名与 Key，模型名可以自己改（以服务商控制台为准）。

| 服务商 | 接口地址（Base URL） | 默认模型 | API Key | 官方文档 |
| --- | --- | --- | --- | --- |
| 火山方舟 | `https://ark.cn-beijing.volces.com/api/coding/v3` | `ark-code-latest` | 必填 | 火山方舟控制台 |
| DeepSeek | `https://api.deepseek.com` | `deepseek-v4-pro` | 必填 | <https://api-docs.deepseek.com/> |
| 通义千问（DashScope 兼容模式） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | 必填 | <https://help.aliyun.com/en/model-studio/openai-compatible-batch-chat> |
| Moonshot（月之暗面） | `https://api.moonshot.cn/v1` | `kimi-k3.1-pro` | 必填 | <https://platform.moonshot.cn/docs/guide/kimi-k3-1-pro-quickstart> |
| OpenRouter | `https://openrouter.ai/api/v1` | `openai/gpt-5-mini` | 必填 | <https://openrouter.ai/docs/quickstart> |
| 本地 Ollama | `http://localhost:11434/v1` | `llama3.2` | 可留空 | <https://docs.ollama.com/api/openai-compatibility> · <https://ollama.com/library/llama3.2> |
| 自定义 | 自己填写 | 自己填写 | 本机地址可留空，其他必填 | 任意 OpenAI 兼容网关 |

- 以上地址与默认模型按各服务商官方文档于 2026-12 核对；服务商调整接口或弃用模型时以官方控制台为准，选「自定义」可手填任意地址与模型名。
- 「测试」会向该档案的接口发一条最小对话探活（`只回复 OK`，最多 32 token），不包含你的持仓、研报或个人数据；同一档案 5 秒内最多测一次。
- 使用 `.env` 兜底时对应变量是 `ARK_BASE_URL` / `ARK_MODEL` / `ARK_API_KEY`。

## 机会邮件（每天 08:00、17:00；新筛出的机会 + 关注中的股票更新）

设置页主人可见「机会邮件」卡：开关、调度（每天 08:00、17:00 与下一轮时间）、关注股票池摘要（总数 / 来源标签 / 分析员清单加载状态 / 首次基线 / 上次关注更新 / 冷却天数）、alert-mail 通道状态（脱敏）、每日预算状态（单位 Agent 燃料值/天，不是 token）、模型流水线（L2/L3/估值员/L4 与模型名）、缓存（条数/命中次数/TTL）、今日各层用量、上次检查与最近留痕（含最近流水线失败/降级原因）、「发送测试邮件」按钮。非主人看不到该区，相关接口（`/api/opportunity-mail*`）返回 403。

- **开关**：存 `user_settings`（key `opportunity_mail_enabled`），默认关闭（最安全档）；关闭后每天 08:00 / 17:00 机会检查直接跳过、不发任何邮件。`GET/PATCH /api/opportunity-mail` 仅主人。
- **调度**：调度器 `opportunity_mail` 使用 `CronTrigger(hour="8,17", minute=0, timezone=Asia/Shanghai)`，每天只在 08:00、17:00 各跑一次；旧「每小时 :25」行为与注册已删除，其他定时任务不变。`opportunity_mail_runs` / `last_run` 逻辑不变。
- **发信通道**：复用服务器 `/home/liwangping/services/alert-mail/.env` 的 QQ 邮箱 SMTP 配置（`SMTP_USER` / `SMTP_PASS` 授权码 / `SMTP_TO`（缺省＝发件邮箱自己）/ `SMTP_HOST` / `SMTP_PORT`），不另起服务、不用 host cron；`stock_agent/mail_channel.py` 只读这 5 个键，日志、接口与页面只回脱敏状态，不打印或回显密钥 / 完整收件地址。
- **容器访问配置（上线前需要改部署文件，本批未动线上容器）**：容器内默认读 `/data/alert-mail.env`（`ALERT_MAIL_ENV_FILE` 可改）。线上 `stock-agent` 容器以 uid 10001（app）运行，而 `alert-mail/.env` 是宿主机 `liwangping` 的 `0600`，容器直接挂载读不到。上线前在部署机把 alert-mail `.env` 复制到数据目录并改属主 / 权限，例如 `cp /home/liwangping/services/alert-mail/.env /home/liwangping/services/stock-agent/data/app/alert-mail.env && sudo chown 10001:10001 /home/liwangping/services/stock-agent/data/app/alert-mail.env && sudo chmod 600 /home/liwangping/services/stock-agent/data/app/alert-mail.env`，再在 compose 的 `volumes` 加 `- /home/liwangping/services/stock-agent/data/app/alert-mail.env:/data/alert-mail.env:ro`（`deploy/docker-compose.yml` 与 `.env.example` 已写注释示例）。不要提交 `.env` 或把授权码写进仓库 / 日志。
- **两次检查与四层漏斗**：调度器 `opportunity_mail` 每天 08:00、17:00（Asia/Shanghai）跑 `run_opportunity_check`，第 4 批起调度入口注入 `opportunity_pipeline.run_opportunity_pipeline` 作为 composer。顺序固定：开关关闭 → 安静返回；没有新机会也没有关注更新（过滤去重 / 不用了后为空）→ 安静返回并更新关注基线；有内容先过每日 Agent 燃料值预算闸门（未配置 0 或超限 → 降级为只出 L1 规则筛结果、不调模型、不发机会邮件，写 warning 日志并在 `opportunity_mail_runs` 留痕）；预算允许才跑：新机会先逐候选过四层漏斗（每封最多 10 条，新机会优先，剩余位置给关注更新），关注更新里「新命中 L1 规则」同样走 composer / 四层漏斗与预算 / 缓存 / 账本，区间 / 公告 / 估值价格变动 / 新增关注为 0 模型规则触发：
  1. **L2 粗看硬伤**（便宜快模型，默认 `deepseek-v4.1-flash-economy`，`OPPORTUNITY_FAST_MODEL` 可改）：输入只有命中规则 / 类别、关键数字与基础指标（尽量精简）；输出结构化 `decision=continue|reject`、`red_flags`、`summary`；reject 必须有非空硬伤原因；
  2. **L3 独立核查**（强模型，默认 `kimi-k3.1-pro`，`OPPORTUNITY_STRONG_MODEL` 可改）：输入只有原始数字、数据来源与公告摘录（不含 L1/L2 结论字段）；任务是挑错；输出 `verdict=pass|reject|unverified`、带出处的 `issues` 与 `sources`、`data_gaps`；无出处的问题不得作为依据（丢弃），pass/reject 缺少带出处依据会降级为 unverified；不合格或无法核实不进邮件；
  3. **估值员**（同强模型、同量级预算）：独立给出估值判断 / 关键假设 / 依据；每条证据与关键假设必须带出处；无法估值时 `valuable=false` 并明确写 `missing_data` / `uncertainty`，不硬给数字；不写目标价、不预测涨跌、不给买卖建议；
  4. **L4 成稿发信**（同强模型）：只基于输入里已核实的事实与出处生成每个标的的 `basis` / `risks` / `valuation` / `verification`；未知标的、重复标的或缺字段的条目会被丢弃，整封都不过则降级不发信；再走同一套模板、去重与预算闸门，每封 ≤10 条。
  - 每一步模型调用前 `range_usage.enforce_budget`（内部先 `check_budget`）按预估燃料值（L2/L3/估值员/L4 参考 477/2432/2432/2198 token 换算）先算再调；调用后按服务商真实 usage 写 `range_usage`（各层 calls / input / output / total token / `fuel_units`）；流水线内预算耗尽立即停手、不发信、写 warning 并留痕（`degraded_budget_exceeded`）；模型失败 / 超时 / 解析失败记 `degraded_pipeline_failed` 或跳过该条，并在 `opportunity_mail_runs.detail.pipeline` 留 trace，不把半成品当成品发信。
- **模型选型与配置**：继续用现有 `connections.llm_config` / `ARK_*` 的 Base URL 与 Key，不新增供应商。模型名做成环境变量：`OPPORTUNITY_FAST_MODEL`（默认 `deepseek-v4.1-flash-economy`）、`OPPORTUNITY_STRONG_MODEL`（默认 `kimi-k3.1-pro`）、`OPPORTUNITY_REASONING_EFFORT`（默认 `low`，留空不传，模型不支持会自动去参数重试一次）、`OPPORTUNITY_LLM_TIMEOUT_SECONDS`（默认 180）。默认值都来自仓库 `FALLBACK_MODELS` / 既有文档并在真实网关实测过：`deepseek-v4-pro` 在这类小 JSON 任务上思考常吃满 1600–2500 token 且偶发空正文，`kimi-k3.1-pro` 约 5 秒稳定输出可解析 JSON；想换 `glm-5.4`、`doubao-seed-2.1-pro` 等改 env 即可（实测也能解析）。
- **公告摘录**：优先用本地 `documents`（有正文就带前 240 字摘录）；不足时按 `OPPORTUNITY_LIVE_ANNOUNCEMENTS=true` 从东方财富 / 港交所公开源取最近 120 天最多 4 条公告标题 / 日期 / 链接，并对最近最多 2 份重要公告 PDF 抓前 3 页正文（单份 ≤4MB、短超时；`OPPORTUNITY_LIVE_ANNOUNCEMENT_EXCERPTS=false` 可只留标题）；抓取失败只记 warning，不拖垮流水线。
- **缓存 `opportunity_model_cache`**（个人表，按账号隔离）：缓存键 = SHA-256(层 / 模型 / prompt 版本 / 系统提示 / 用户输入) 哈希；输入（事实摘要 / 公告摘录）或模型 / prompt 变化即失效；成功默认 7 天（`OPPORTUNITY_CACHE_TTL_HOURS`）、调用失败默认 6 小时（`OPPORTUNITY_CACHE_FAILURE_TTL_MINUTES`）、解析/校验失败最长 30 分钟后失效、`OPPORTUNITY_CACHE_ENABLED=false` 可关闭。命中缓存不重复调模型、不重复记用量；失败结果也缓存，避免重复烧钱。缓存与 30 天发送去重是两回事：去重看「同股同规则 30 天内是否已发」，缓存看「本次模型输入是否没变」。
- **关注股票池（只读）**：合并 ①主人当前账号 `watchlist`（active=1，来源「自选」）、②主人当前账号 `position_snapshots` 每只最新 `as_of`（来源「持仓」，只取市场 / 代码 / 名称，不输出股数 / 成本 / 金额）、③股票分析员关注清单 JSON（`OPPORTUNITY_WATCHLIST_FILE`，默认 `/data/opportunity_watchlist.json`，每个元素至少含 `market`（A/HK）、`code`、`name`、`tier`（支持中文首选 / 次选 / 观察池 / 同花顺自选 / 同花顺持仓，或英文 preferred / secondary / watch_pool / watchlist / holding；也可用 `group` 兜底）、可选 `source`、`watch_note`、`trigger`（结构化或短句，如 `{"price_max": 12.5}`、`{"pe_percentile_max": 20}`、`"价格≤12.5 元"`、`"价格 10-12 元"`；也识别 `trigger_price_10pct_hkd` 作为 `price_max`，`trigger_price_12pct_hkd` 仅作更严格参考））；按 `market+code` 去重合并来源标签与备注；文件缺失 / JSON 错 / 格式无效只降级为空清单并记录 warning，不影响主流程。
  - **触发 1 · 新命中规则**：关注池股票出现在最新 `daily_screen_hits` 任一 L1 规则，且同股同规则 30 天内未作为机会邮件 / 关注更新发过（同时看 `opportunity_mail_items` 与 `opportunity_watch_events`）；该条目交回现有 composer（L2 → L3 → 估值员 → L4）核查、估值与成稿后才发信。
  - **触发 2 · 进入关注区间**：分析员清单给了结构化 `trigger` 时，实际价格（最新 `daily_screen_hits` 快照价或港股 `hk_market_snapshots` 最新价）和估值（`valuation_metrics` 的 PE/PB 与三年分位）满足全部条件即触发（7 天冷却）；未给 trigger 时用固定规则「PE 三年分位或 PB 三年分位从 >20% 降到 ≤20%」，需要上一次基线做比较，首次建池不触发。
  - **触发 3 · 新变化**：与基线相比出现新公告 / 财报（`documents` 最新 id 大于基线记录）、PE/PB 三年分位变动 ≥10 个百分点、价格相对上次检查变动 ≥10%，或基线建立后新增自选 / 持仓（均 7 天冷却；同一只票多个变化合并为 1 条关注更新，写明为什么列它）。
  - **首次基线**：`user_settings.opportunity_watch_baseline_at` 不存在时视为首次生效，只记录基线与当时已成立的规则命中 / 显式关注区间，公告 / 估值 / 价格 / 新增关注等「新变化」不整池群发；如果 17:00 首轮没有关注股票触发就只发新机会，完全没有内容则不发邮件。基线建立后每轮检查都会推进（有未发送的确定性关注事件时保留旧基线，下一轮续发）。
- **去重与上限**：同一只股票（市场 + 代码）30 天内同一规则只发一次（`opportunity_mail_items` 记录已发条目）；关注更新事件按 7 天冷却、规则命中 30 天去重，持久化在个人表 `opportunity_watch_events`（按账号隔离，重启不丢）；主人点过「不用了」的标的两个板块都不再发（`todo_feedback` 里仍 active 的 `dismissed` 或 `preference_notes` 里仍 active 的记录，撤销 / 停用后恢复）；每封邮件最多 10 条（新机会优先，剩余位置给关注更新，超出留到下一轮，不丢状态、不重复）。
- **邮件模板**：固定分「一、新筛出的机会」与「二、关注中的股票更新」两个板块；新机会每条含【标的】【命中类别】【关键数字】【依据出处】【已知风险】【系统链接】（第 4 批流水线通过时另附【独立核查】【估值参考】）；关注更新每条含【标的】【关注来源】【更新类型】【关注更新原因】【关键数字】【依据出处】【已知风险】【系统链接】（走流水线的新命中规则另附【独立核查】【估值参考】）；系统链接为 `APP_BASE_URL` + `/security/<id>`（缺失时按标的池补建标的不进自选），页脚固定声明「不构成投资建议…」。没有新机会也没有关注更新不发信。明确标注【测试】的验证邮件主题与正文都带「【测试】」，不占 30 天去重与预算。
- **用量账本 `range_usage`**：个人表 `(user_id, usage_date, layer)` 唯一，按天按层记录 `calls` / `input_tokens` / `output_tokens` / `total_tokens` / `fuel_units`（Agent 燃料值，预算闸门单位）；写入函数 `stock_agent.range_usage.record_usage`，查询函数 `query_usage` / `usage_summary` 与接口 `GET /api/range-usage?start=&end=&layer=&month=`（返回当前账号自己的账本明细与月度汇总）。第 4 批流水线每次真实模型调用后按服务商 usage 写入；缓存命中不记调用与 token。
- **预算闸门与燃料值换算**：`OPPORTUNITY_DAILY_FUEL_BUDGET` 单位是 Agent 燃料值/天，默认 `14285`（火山方舟 Agent Plan 官方活动页：Small 每月 20,000 Agent 燃料值，Medium＝200 档为 5× = 每月 100,000；按主人规则 ÷7 向下取整，7 天合计 99,995 不超月额度）；设为 `0`＝未配置/关闭，行为固定为「只出 L1 规则筛结果，不调用模型、不发机会邮件」。预算按自然日累计 `range_usage.fuel_units`，`check_budget` / `enforce_budget` 先算再调，超限即降级并写日志；`run_opportunity_check` 在进入流水线前、流水线内每次模型调用前、以及成稿后发信前都会过闸门。官方活动页只列了各档燃料值额度，未给「燃料值 ↔ token」换算；实测网关 `/v1/chat/completions` 响应 usage 也只有 prompt/completion/total token，没有 fuel 字段。第 4 批不编造官方换算：用显式可配置的 `OPPORTUNITY_FUEL_PER_1K_TOKENS`（默认 `1.0`，即 1 燃料值 / 1,000 total tokens，向上取整、总量 > 0 至少 1；设为 0 或非法值回退默认 1.0，避免燃料值恒 0 让预算失效）估算并写入 `range_usage.fuel_units`；服务商 usage 若带 `fuel_units` / `fuel` 字段则优先用返回值。该默认系数是暂定占位、不是官方口径，列为主人确认项。

## 飞书机器人

打开「设置 → 系统 → 连接」，在飞书一行点“扫码连接”，使用手机飞书完成确认。系统通过飞书官方 Device Authorization 流程自动创建应用机器人，并将凭证以 `0600` 权限保存在 `data/feishu_credentials.json`，App Secret 不会返回浏览器或写入仓库。连接成功后可在该行发测试消息，重要告警和周报会自动改走应用机器人。

旧版群自定义机器人仍可使用：在连接中心飞书行填 Webhook 地址与可选签名密钥，或在 `.env` 填写 `FEISHU_WEBHOOK_URL` 和 `FEISHU_SIGNING_SECRET`。

通知里的详情链接由 `APP_BASE_URL` 拼出来。它必须是**公网地址**：写成 `http://127.0.0.1:8766` 的话，通知照发不误、标题正文都正常，只有链接是死链——手机上点开只会连到自己。

自部署时把 `APP_BASE_URL` 设为你的公网地址即可（挂在子路径下时详情页是 `<前缀>/security/<id>`）。公网入口建议开启应用内账号登录（`AUTH_ENABLED=true` 并配置 `AUTH_USERNAME` / `AUTH_PASSWORD`）：未登录访问只看到登录页。`deploy/docker-compose.yml` 只是一份自托管示例，按自己的域名、卷挂载与环境变量调整。

## 数据和隐私

- 数据库默认位于 `data/stock_agent.db`。
- 下载的公告位于 `data/documents/`。
- `.env`、数据库和公告文件均被 Git 忽略。
- 重要模型判断会保存版本，不覆盖旧报告。
- 免费数据源可能改变接口或临时限流；系统会保留已有数据和任务错误记录。
- 项目不含遥测、统计或云同步，项目自身不会把数据回传作者；业务数据默认只保存在本机 `data/`（Docker 为 `/data` 卷）。
- 只有你配置并使用的功能会把对应内容发给第三方：模型服务会收到研究材料、助理上下文与部分持仓 / 交易 / 记忆摘要；公开数据源只收到股票代码 / 关键词等公开查询参数；通知渠道只收到发往你配置渠道的告警 / 周报；可选 iFinD / 密钥库 / 飞书按需访问。
- 完整说明（本机保存了什么、发给谁、如何删除与控制）见 [PRIVACY.md](PRIVACY.md)。

### 账号登录与数据隔离（可选）

- 默认 `AUTH_ENABLED=false`：本机自用直接打开页面即可，不出现登录页，接口不校验登录；个人数据归到本地主人工作区（`auth_users` 里 role=owner 的账号，默认 id=1）。
- 公网部署时设 `AUTH_ENABLED=true`，并配置 `AUTH_USERNAME` / `AUTH_PASSWORD`：启动时仅在账号不存在时创建主人账号（role=owner），不会重置已有账号的密码、角色或停用状态。旧访客账号（guest）在迁移时统一停用并清掉其登录会话（保留账号记录）。登录后通过 `POST /api/auth/logout` 退出。
- 多账号隔离：自选、交易、持仓、记忆文档、研究判断、助理会话与个人权限等全部个人表（含每日筛选命中表 `daily_screen_hits`、机会邮件用量账本 `range_usage` / 已发条目 `opportunity_mail_items` / 检查留痕 `opportunity_mail_runs` / 模型结果缓存 `opportunity_model_cache` / 关注股票更新事件与基线 `opportunity_watch_events`）都按 `user_id` 隔离，每个账号只能读写自己的数据（主人也一样看不到别的账号业务数据）；证券主数据、行情估值与全局模型 / 内核配置等全局表共享。角色分为 `owner`（唯一主人）、`user`、`test` 三种。不开放注册：主人登录后可从左侧导航「账号」（`/admin/users`）建号、停用 / 启用、改角色与重置密码，或用下面的命令行；主人账号不能停用或改角色，旧 `guest` 不出现在管理列表。密码只保存 scrypt 哈希，管理页与接口都不回显密码；停用或重置密码会立即清掉该账号全部登录会话。助理的长期授权与个人 digest 从 `app_settings` 迁到 `user_settings`，按账号各存一份；个人后台定时任务按主人作用域运行。
- 角色权限：系统设置与运维接口（`GET/PATCH /api/settings`、`/api/opportunity-mail*`、`/api/connections*`、`/api/backup*`、`/api/feishu*`、`/api/ifind/status`、`/api/agent-kernel*`、`POST /api/securities/universe/sync`、`POST /api/trigger-poll`、`POST /api/notify-dispatch`、`POST /api/monitor`、`POST /api/signals/scan`、`POST /api/sentinel/scan`、`/api/datasource/health?live=1`）及 `/api/admin/users*` 仅主人可调用，普通账号与测试账号返回 403；前端对非主人隐藏「账号」入口、设置页的研究模型 / 机会邮件 / 系统区、模型未配置提示条与活动页的内核操作。非主人设置页只保留个人记忆与退出登录。非主人改自己的口径会照常保存，但不会启动主人工作区的全市场重扫。数据源体检 `GET /api/datasource/health` 不带 `live` 时仍公开给探针。
- 外发通知：普通账号与测试账号（所有非主人账号）关闭外发通知——飞书、企业微信群机器人与通用 Webhook 只对主人账号生效；通知层在请求级按角色二次校验，非主人请求不会组装或发送任何外发渠道，后台通知 / 信号 / 周报流水线只处理主人工作区的数据与事件。测试账号仍可使用站内功能（自选、提醒列表、研究、助理与个人记忆），但不会触发对外推送。
- 账号管理命令行（在应用环境里执行，默认连接 `DATABASE_URL`）：

  ```bash
  python -m stock_agent.accounts list
  python -m stock_agent.accounts create alice --role user --generate-password
  python -m stock_agent.accounts disable alice
  python -m stock_agent.accounts enable alice
  python -m stock_agent.accounts set-role alice --role test
  python -m stock_agent.accounts reset-password alice --generate-password
  ```

  `create` / `reset-password` 用 `--generate-password` 由系统生成随机密码，只在本次终端输出一次；用 `--password` 由主人设置时输出里不会出现密码。命令行同样不能建 / 改主人，也不能停用主人。
- 从旧单账号库升级：先备份数据库，再运行迁移脚本（`--dry-run` 只读预览；`--apply` 单事务执行，中途失败整体回滚；同一个库重复运行会直接跳过）：

  ```bash
  python -m stock_agent.migrate_accounts_batch1 --dry-run --db data/stock_agent.db
  python -m stock_agent.migrate_accounts_batch1 --apply --db data/stock_agent.db
  ```

  脚本会重建 46 张个人表（补 `user_id` 外键与索引、唯一键改为含 `user_id` 的复合键）、创建 `user_settings` 与 `schema_migrations`、迁移个人键、把 id=1 主人角色改为 `owner`、停用旧 guest 并清会话。迁移后不再兼容旧版单账号镜像，回滚需恢复迁移前备份（或先停用非主人账号并清其会话）。
- 登录接口为 `POST /api/auth/login`；`GET /api/auth/me` 返回当前账号与角色（`role`）。会话是 HttpOnly + SameSite=Lax（HTTPS 下加 Secure）的 Cookie `sa_session`，有效期 `AUTH_SESSION_DAYS`（默认 30 天）。
- 兼容旧变量名 `AUTH_OWNER_USERNAME` / `AUTH_OWNER_PASSWORD`。开启后除登录、退出、当前账号与数据源体检外，`/api/*` 均要求已登录。

### 导入 508001 自助研究包（命令行）

把沪杭甬 REIT（508001）的自助研究包导入成某个账号下的第一个研究项目。只写本机数据库与附件目录，不调模型、不改数据结构、不碰旧专区与线上环境。

```bash
# 默认导入到主人账号（auth_users.role=owner）
python -m stock_agent.research_import /path/to/沪杭甬REIT-自助研究包

# 指定账号用户名；--json 输出机器可读摘要
python -m stock_agent.research_import /path/to/沪杭甬REIT-自助研究包 --account liwangping --json
```

- 参数：`pack_dir`（资料包目录，含 4 份 Markdown、`pack.json` 与 `材料/` 目录）；`--account`（目标账号用户名，不填默认主人账号）；`--json`（输出 JSON 摘要，失败时返回码 1）。
- 连接哪个库、附件放哪由 `DATABASE_URL` / `DOCUMENT_DIR` 决定（命令行在应用环境里执行）。导入前会先查 508001 是否已登记为收费公路 REIT，没登记就按系统既有登记函数补登记；已登记则跳过。
- 导入内容：4 份 Markdown 各成一条可读资料（标题取文件名、顺序按文件名 00→03，正文原样存入，链接可点）；`材料/` 下的全部附件（图表、视频、PPT、CSV、字幕等）各成一条资料并复制到附件目录；00 号文档里的 15 步路线图导入成步骤清单、「接下来要盯的三件事」导入成要盯的事、研究笔记模板预填到笔记区；02 号文档的「还没查到」清单写进项目的【没核到】标注。
- 附件位置：`data/research/<账号用户名>/<标的代码>/`（本次为 `data/research/<账号用户名>/508001/材料/...`，Docker 为 `/data/research/...`），不进 Git；项目页资料抽屉里能站内看图片/视频/Markdown/文本或下载其他文件，接口为 `GET /api/research/materials/<资料id>/file`（加 `?download=1` 作为附件下载），跨账号 404。注意附件按账号隔离：别的账号看不到这个项目，也打不开它的附件。
- 附件路径约束：写资料的 `POST/PUT /api/research/materials` 接口要求 `file_path` 是当前账号、当前项目目录下的相对路径（如 `<账号用户名>/<标的代码>/材料/...`），不能是绝对路径、不能含 `..` 或空字节，不合规回 422 且不入库；读附件只允许解析到当前账号、当前项目目录内的真实文件，越界、符号链接逃逸或历史遗留的坏路径回 404。站内内联只允许图片、音视频、文本/Markdown、CSV 类白名单文件（并带 `Content-Security-Policy: sandbox` 与 `nosniff`），PPTX/HTML/SVG 等其余类型一律按附件下载。
- 重复执行：幂等。已有项目不新建第二份；已导入的文档和附件按标题匹配，内容/文件指纹没变就跳过，变了就更新；已存在的步骤（按位置或问题匹配）和要盯的事（按「盯的第X件：」前缀）跳过，不重复添加；笔记区已有非空内容时不覆盖；【没核到】自动行整体重建并保留手写备注；附件文件 sha256 相同不重复复制。
- 怎么撤销：在项目页删除这个研究项目（或主人调用 `DELETE /api/research/projects/<项目id>`），会一并删掉步骤、资料、笔记、要盯的事和收集进度；再删掉附件目录 `data/research/<账号用户名>/508001/`。只想清空内容可分别在项目页删资料/步骤/要盯的事或清空笔记。撤销导入前做的数据库备份恢复也可整体回滚；508001 的 REIT 登记是全局标的表，通常保留不动（其他功能也会用到）。

### 行情数据源

代码表的"成员"和"字段"分开定：**A 股成员只认交易所官方名单，新浪全表做备源；东财只在完整时当加速路径，不决定成员**。港交所官方证券名单只有代码和英文名、没有中文名和行情字段，所以**港股成员仍由新浪港股全表定**，港交所名单做第二备源与交叉校验，东财只在完整时叠加估值。标的池每天 08:40 同步覆盖 A 股、场内 ETF、B 股、港股和全市场公募 REIT（沪 508xxx、深 180xxx / 181xxx）；REIT 统一写行业 `REIT`，REIT 类型对照表（`stock_agent/reit_types.py`）只用于页面展示和填假设时的文字提示，不参与筛选与估值口径。

| 数据 | 主用 | 兜底 / 加速 |
| --- | --- | --- |
| A 股代码表（成员） | 交易所官方名单 5500+ 只（akshare `stock_info_a_code_name`） | 新浪全表 5500+ 只（仅主源失败时兜底） |
| 公募 REIT 代码表（成员） | 天天基金全量基金表（akshare `fund_name_em`，基金类型精确为 `Reits`，2026-12-31 为 104 只） | 新浪封闭式基金表（`fund_etf_category_sina("封闭式基金")`，交叉校验 / 备源，≥80 只才采用） |
| A 股估值 / 行业 / 60 日涨跌 | 东财完整表一次拿全（加速，≥4000 行才采用） | 腾讯批量快照（60 只/次），行业与 60 日涨跌留默认值 |
| 港股代码表（成员） | 新浪港股全表 2800+ 只（中文名 + 行情） | 港交所官方名单（Equity 2800+ 只，仅代码/英文名；≥2400 只才采用，新浪不可用时兜底并交叉校验覆盖） |
| 港股 PB / 市值 | 东财完整表叠加（加速，≥2400 行才采用） | 无，东财不可用时港股 PB 继续缺省（不影响成员） |
| 日线（前复权） | 腾讯 `fqkline` | akshare `stock_zh_a_hist`（东财） |
| 实时价、市值、PE、PB | 腾讯 `qt.gtimg.cn` | 标的池快照 |

东财限流时不报错，只把全表缩成成交额前 2000 只，而 2000 恰好是全市场面板的取数上限，
"行数看着够用"是假象——这是它不能当主源、也不能当备源的原因。现在的规则：

1. A 股成员只认交易所官方名单（5500+ 只），主源失败才退新浪全表；两家都失败即失败，不会给半个表
2. 东财表只在行数达标时作为加速层，**只按代码填空列，不增删行**；东财失败不影响成员
3. 东财不可用时，A 股走腾讯批量补估值（2000 只约 34 次请求），港股只能没有 PB
4. 港股代码表仍是新浪定成员（保留中文名和行情），港交所官方名单做第二备源/交叉校验：新浪失败退官方名单；官方名单只有代码和英文名，不替换主源；交叉校验发现新浪覆盖不足 95% 也按残缺表处理；东财完整时只叠估值，不再兜底成员
5. 标的池同步按组降级：A 股、ETF、B 股、港股、公募 REIT 任一单项失败只保留该组旧数据，不中止整轮同步
6. 新浪港股全表偶发返回坏 JSON / 空表，此时本轮退港交所官方名单（英文名），下一轮恢复
7. 公募 REIT 正常 104 只（2026-12-31：沪 71、深 33）；少于 80 只判本次失败、保留旧数据；同步只停用这次源里消失的同步型 REIT，不误停人工补登记的标的

每次拉取全市场面板会在日志里打 `A 股漏斗快照 N 行，估值来源 eastmoney|tencent|listing`，
`MarketSnapshot.raw.history_source` 里也会标明日线实际用的是哪个源。

单位约定：腾讯返回的成交额 A 股是万元、港股是元，市值是亿元，
入库前统一换算成元，换算写在 `sources/tencent.py` 并由 `tests/test_tencent.py` 锁定。

### 数据源体检

`GET /api/datasource/health` 返回每个源的最新体检结果，每小时自动跑一次（`datasource_probe`），
启动时如果上次结果已过期会在后台补跑。

- 检查项不止看接口通不通，还校验收到的行数：东财限流时会返回成交额前 2000 只的精简表，
  只判断"没报错"是发现不了的
- A 股代码表体检项：交易所官方名单（主源）、新浪全表（备源）、东财 push2（加速）；东财加速源失败
  不会让这一组判成不可用
- 港股代码表体检项：新浪港股（主源）、港交所官方名单（备源）、东财 push2（加速，只叠估值）；
  新浪或港交所名单顶住就不算不可用，东财加速源失败不影响出数
- 每个源有角色：`primary` 掉线才降级（正在用次等数据）；`backup` / `accelerate` 掉线出数不受影响，
  状态仍是 `ok`，只在卡片和说明里标出来
- 组内全挂才算 `down`；只有 `down` 和 `stale`（体检数据 150 分钟没更新，说明体检调度本身停了）
  返回 503，可接入监控系统据此告警；`?live=1` 可以当场体检一次，约 40 秒

## Docker

```bash
docker build -t stock-person-agent .
docker run --env-file .env -e APP_HOST=0.0.0.0 -p 8766:8766 -v stock-person-agent-data:/app/data stock-person-agent
```

后续打 `v*` tag 时，`.github/workflows/release.yml` 会把镜像推到 GHCR（`ghcr.io/tree-freedom/stock-person-agent:<版本>` 与 `:latest`）。

`.env.example` 的 `APP_HOST=127.0.0.1` 只监听容器内回环，端口映射到宿主机访问不到，所以容器运行时要加 `-e APP_HOST=0.0.0.0`（或改 `.env`、使用 `deploy/docker-compose.yml` 示例）。镜像以非 root 用户 `app`（uid 10001）运行，`/app/data` 归该用户所有；命名卷可直接用，改成绑定挂载宿主机目录时先 `chown -R 10001:10001 <目录>`。镜像内置 `HEALTHCHECK`，探测 `/healthz`。

构建默认使用官方 PyPI 和 npm 源；国内网络可以覆盖：

```bash
docker build \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple/ \
  --build-arg NPM_REGISTRY=https://registry.npmmirror.com/ \
  -t stock-person-agent .
```

部署到公网时将 `APP_HOST` 设置为 `0.0.0.0`，通过反向代理配置 HTTPS，并把 `APP_BASE_URL` 设为公网子路径地址。公网暴露必须开启 `AUTH_ENABLED=true` 并配置 `AUTH_USERNAME` / `AUTH_PASSWORD`，账号密码放 `.env` 或 compose 的 `env_file`，不要写进镜像或仓库。

通知链接要能被手机打开，还得把 `APP_BASE_URL` 设成公网地址（见「飞书机器人」一节）。

## 测试

改代码时先跑相关的那几个文件，不要每次都全量：

```bash
.venv/bin/python -m pytest tests/test_ranking.py tests/test_evidence.py   # 只跑改到的那块
```

提交前跑全量（ruff + 全量 pytest + 前端 lint 与构建，一次就够；实测基线见 [docs/VERIFY.md](docs/VERIFY.md)）：

```bash
export FEISHU_WEBHOOK_URL= FEISHU_SIGNING_SECRET= FEISHU_CREDENTIAL_FILE=/tmp/nonexistent-feishu.json ARK_API_KEY=
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
cd frontend && corepack pnpm run lint && corepack pnpm run build
```

测试里连不出外网（`tests/conftest.py` 拦住了）：漏一个 mock 会立刻走到降级分支，
不会再安静地等一次连接超时。

## 评测

首批评测实现位于 `stock_agent/evaluation/`，采用冻结 Case 和行情快照，不访问实时免费数据源，也不写自选股、正式研究报告、告警或飞书消息。每次执行保存模型原始响应、Schema 修复、上下文选择、引用清理和身份纠正证据。

在「设置 → 连接 → 模型服务」配好模型（或设置 `ARK_API_KEY`）后运行 8 个 Golden Cases，每例默认重复 3 次：

```bash
stock-agent-eval \
  --dataset evaluation_assets/v1/datasets/golden/manifest.json \
  --repeat 3
```

评测默认跟随研究模型；在「设置 → 模型设置 → 按功能选模型 → 评测」可单独指定档案与模型，命令行的 `--model <模型名>` 可再临时覆盖。

原始响应按 SHA-256 保存到 `data/evaluation/artifacts/`，JSON 与 Markdown 报告保存到 `data/evaluation/reports/`。解析失败等评测基础设施问题单独记为 `inconclusive`，不会混入业务错误数量。

stock-person-agent 的场景地图、指标目录、P0 红线、Judge 规则、稳定性门禁和版本进化闭环见 [评测体系 v1](docs/stock-agent-evaluation-system-v1.md)，可实施的数据模型、契约、API 和页面方案见 [评测技术规格 v1](docs/stock-agent-evaluation-technical-spec-v1.md)。

## 当前限制

- HKEXnews 的公开查询接口和免费行情接口可能调整，需要保留适配器维护。
- 港股 PB 只有东财能提供；东财限流时港股筛选面板会没有 PB（A 股不受影响）。
- 港交所官方证券名单只有英文名、没有行情和估值，且新浪港股接口偶发坏 JSON；因此港股主源仍是新浪，官方名单只在失败时兜底（此时名称暂为英文）并做交叉校验。
- 扫描版 PDF 没有内置 OCR。
- 首次研究依赖免费站点响应速度，可能需要数分钟。
- 行业可比公司、历史估值分位和一致预期尚未形成完整数据库。
- Coding Plan 的实际可调用能力、模型输出格式及使用边界以你的账户配置为准。
- iFinD（同花顺）数据源为可选接入，需要自备 iFinD MCP 账号与密钥；仓库不包含 iFinD 的第三方 skill 包。

所有输出仅用于研究与教育，不构成投资建议。

## 数据来源与使用声明

- 行情、财务、公告等数据来自公开渠道的免费 / 非官方接口，包括东方财富、新浪财经、腾讯行情、百度股市通、巨潮资讯、香港交易所（证券名单 / 披露易 HKEXnews）以及 AkShare 等；数据版权归原网站、交易所或数据提供商所有。
- 本项目只做公开信息的抓取、缓存与整理，不保证数据的准确性、完整性和及时性；接口可能变更、限流或中断，请以交易所公告和公司披露原文为准。
- 访问第三方数据源时请遵守其使用条款和所在地区法律法规；商业使用、批量抓取或再分发数据前请自行确认授权。
- 可选的同花顺 iFinD 等服务按各自协议与计费规则使用，本项目不提供相关账号或授权。

## 合规定位与免责声明

- 本项目是个人研究与教育用途的开源工具，**不构成投资建议**，也**不提供证券投资咨询、投顾或代客理财服务**。
- 系统只做公开信息的整理、证据引用与情景分析：不预测涨跌、不写目标价、不推荐买卖，也不会自动下单或执行任何交易。
- 研报、助理回答、今日推荐等内容由规则与模型基于公开资料生成，可能出错或遗漏；页面内已渲染研报免责声明，请以交易所公告和公司披露原文为准，并自行独立判断、承担投资风险。
- 使用前请确认所在地区的法律法规以及所用数据源、模型服务的条款；需要持牌资质的业务不在本项目范围内。

## 许可

本项目基于 [MIT License](LICENSE) 开源。安全问题请按 [SECURITY.md](SECURITY.md) 报告。第三方依赖及其许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
