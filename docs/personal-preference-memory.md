# 记忆

> 本文说明「个人偏好记忆」模块的现状：真源在哪、页面上哪看、哪些模块读取、写入与撤销各走哪里；尚未实现的能力见 §5。
>
> 一句话：设置页（`/settings`）是一屏分区：左列 **「记忆」** 与「研究模型」，右列「系统」。「记忆」是一个可点击编辑的文档文本域（`memory_documents` 单行文本，接口 `GET/PUT /api/preferences/document`），固定分 **「关于我」「偏好与纠正」「研究约定」「不碰什么」** 四块，编辑区顶部有四个固定小标题；没保存过时用原来的训练场规则 / 我说过的 / 不碰的行业预填（保留旧小标题文字，放进对应新分区），之后以保存的文档为准。启动时自动给旧格式文档加四个小标题，加之前先留一份「修改前」历史版本，旧内容原样保留；退回旧代码后旧格式仍按普通文本可读。底部有「历史 / 立即整理」。后台每半小时检查持仓、交易、自选、反馈、口径、训练规则、画像等事实，事实变化时按四块自动整理并保留历史版本可回滚，不把进展和待办写进记忆；助理读记忆时先读「偏好与纠正」「研究约定」再读其余部分（4000 字上限先保住重点）；对话里的纠正要经带日期和原话的确认卡点「确认写入」才写进「偏好与纠正」。深度研究、推荐卡也把这份记忆当背景读取。原三块记忆的真源仍是几张业务表，`stock_agent/framework.py` 把它们编译成只读快照 **「我的框架」**（我的 → 框架）；记忆文档不参与框架编译。设置里已经没有「我的口径」页签。
>
> **「今天 = 推荐信息」**：今天页主区顶部是「今日推荐」（智能体按记忆从每日候选池里挑，每条写「为什么推给你」）+「待处理阻碍」+ 原有触发 / 判断点 / 估值 / 重要公告待办，右侧新增「当前计划」卡；每条推荐 / 计划 / 阻碍都能点「问助理」把该条带进 AI 助理对话。后台每半小时按顺序跑记忆整理（:05 / :35）→ 计划与阻碍（:10 / :40）→ 今日推荐（:20 / :50）。所有生成只做事实整理与建议，不自动下单、不预测涨跌、不给买卖建议。计划 / 阻碍 / 今日推荐数据不参与框架编译，也不是记忆真源（见 §1.1.2）。今天页所有需要表态的条目（今日推荐非公告、待处理阻碍、到价 / 判断点 / 估值）统一为「知道了 · 已处理 / 这次不动」与「不用了」：`不用了` 打开可选理由 + 可选原话的拒绝弹窗，统一记录到 `todo_feedback`，带理由或原话时以 `source=todo` 追加 `preference_notes`（进入偏好原话 / 记忆整理 / 框架「边界与沟通」），页头反馈条提供「撤销」；重要公告保持轻量（只有「知道了 / 标已处理」，不收集拒绝理由）。

## 速查

| 想找什么 | 去哪 |
| --- | --- |
| 看 / 编辑记忆文档 | 设置 → 记忆：`/settings`（单页左列「记忆」分区的一个文本域，点击编辑、停手 / 失焦自动保存；底部「历史 / 立即整理」；旧 `?tab=preference` 仍打开同一页） |
| 看今日推荐 / 阻碍 / 计划 | 今天页 `/`：主区「今日推荐」（每条带「为什么推给你」）→「待处理阻碍」→ 原有待办卡；右侧栏「当前计划」卡；接口 `GET /api/dashboard`（带 `plans / blockers / today_items / today_date`）与 `GET /api/plans` |
| 刷新计划 / 处理阻碍 | 今天页「刷新计划」（`POST /api/plans/refresh`）、阻碍卡「知道了 / 不用了」（`POST /api/todo/feedback`，`action=handled / dismissed`，可带 `reason` + `text`；旧 `PATCH /api/blockers/{id}` 保留兼容） |
| 刷新今日推荐 / 表态 | 今天页「刷新推荐」（`POST /api/today/refresh`）、推荐卡「知道了 / 不用了」（`POST /api/todo/feedback`，`action=handled / dismissed`；公告类只有「知道了」；旧 `PATCH /api/today/items/{id}` 保留兼容） |
| 撤销待办表态 / 查看反馈 | 今天页反馈条「撤销」（`POST /api/todo/feedback/{feedback_id}/undo`）；表态记录表 `todo_feedback` |
| 问某一条助理 | 今天页推荐 / 阻碍 / 计划卡「问助理」打开右侧抽屉并带入该条；`POST /api/assistant/chat` 接受 `focus_type`（`today_item / plan / blocker`）+ `focus_id` |
| 改选股口径 | 设置里已无「我的口径」入口；界面只剩 我的 → 框架 的待确认建议、模拟 / 复盘助手采纳 `target=criterion` 训练场规则；接口仍为 `PATCH /api/criteria/{criterion_id}` |
| 看当前生效的四层规则与版本 | 我的 → 框架：`/me?tab=framework` |
| 记忆文档接口 | `GET /api/preferences/document`（读；没保存过返回带四个固定小标题的预填，带 `updated_by / auto_updated_at / revision_count`）、`PUT /api/preferences/document`（手动保存，≤20000 字）、`POST /api/preferences/document/refresh`（立即整理）、`POST /api/preferences/document/correction`（纠正确认卡点确认后写进「偏好与纠正」）、`GET /api/preferences/document/revisions`（历史列表）、`GET /api/preferences/document/revisions/{id}`（版本全文）、`POST /api/preferences/document/revisions/{id}/restore`（恢复到该版本） |
| 记忆档案接口 | `GET /api/preferences/profile`（原结构不变，仍供复盘等使用；设置页不再调用） |
| 框架数据接口 | `GET /api/framework`、`GET /api/framework/insight` |
| 真源表 | `criteria`、`training_rules`、`style_profiles`、`preference_notes`、`sentinel_feedback` |
| 记忆文档表 | `memory_documents`（单行 `id=1`、`content`、`updated_at`）、`memory_revisions`（历史版本：`content`、`summary`、`source`、`created_at`；不参与框架编译） |
| 计划 / 阻碍 / 今日推荐表 | `agent_plans`（当前计划）、`agent_blockers`（系统与模型阻碍）、`today_items`（今日推荐）、`todo_feedback`（待办表态记录：知道了 / 不用了与原因原话，不删行） |
| 版本、日志与候选 | `framework_versions`、`framework_events`、`framework_candidates`、`framework_suggestion_dismissals` |

## 0. 记忆区里有什么

设置 → 记忆（`/settings` 左列，`frontend/src/components/PreferencePanel.tsx`）只有**一个可点击编辑的文本域**（`Input.TextArea`，15 行，无卡片、无条目操作）：

0. **固定四块**：文档固定分 `## 关于我`、`## 偏好与纠正`、`## 研究约定`、`## 不碰什么` 四块（顺序固定，设置页编辑区顶部也显示这四个固定小标题）。应用启动时 `memory_document.migrate_legacy_document` 会给旧格式文档加小标题：先在 `memory_revisions` 留一份 `source=baseline`（来源标签「修改前」）的原文版本，再把旧内容按旧小标题（训练场规则 → 研究约定、我说过的 → 偏好与纠正、我不碰的行业 → 不碰什么；其他正文原样放进关于我）放进四个分区并记一条「加分区标题」版本；旧内容一个字都不丢，已分区的文档不重复迁移，数据库表结构不变（退回旧代码时按普通文本照样可读）。
1. **读取**：`GET /api/preferences/document`。`memory_documents` 表有行（`id=1`）就返回 `content` 与 `updated_at`；没有行时返回按现有三块记忆拼出的带四个固定小标题的预填文字，**不写库**：
   - 训练场规则：`training_rules` 里 `target=preference` 且 `status=adopted` 的原文（`adopted_preference_rules`）；
   - 我说过的：`preference_notes` 里 `active=true` 的原话（`text` 为空时退回理由标签），带标的 / 理由标签；
   - 我不碰的行业：30 天窗口内 `sentinel_feedback(reason=sector)` 的行业（`profile.blocked_industries`）。
2. **编辑与保存**：点击文本域聚焦直接改；停手 800ms 自动保存，失焦立即保存，离开页面时未保存的改动也会补一次 `PUT`；失败时弹提示。`PUT /api/preferences/document` 覆盖写 `memory_documents.content`（≤20000 字）；清空也会保存成空串，刷新后不会回落到预填。文本域为空时显示 placeholder「点这里写…」。每次真正的内容变化都在 `memory_revisions` 留一份：第一次改动前先留旧内容（预填记「旧记忆预填」，已有旧行记「修改前」）；手动连续输入 5 分钟内合并成同一条「手动编辑」版本，不刷一堆历史。
3. **底部状态与操作**：左下角显示「保存中… / 已保存」，空闲时显示「自动整理 YYYY-MM-DD HH:mm」或「手动编辑 / 恢复历史 YYYY-MM-DD HH:mm」（没有记录则空）；右下角是「历史 N」与「立即整理」。
   - **历史**：弹层按时间倒序列出版本（时间、来源标签、改动说明、预览），点一行展开全文（单独取 `GET /api/preferences/document/revisions/{id}`）；每行有「恢复」，把该版本内容复制成一条新的「恢复历史」版本（旧版本本身不删），成功后关闭弹层并更新文本域。
   - **立即整理**：先把未保存的编辑保存掉，再调 `POST /api/preferences/document/refresh`（请求同步等模型返回）；成功后文本域换成整理后的新版并提示改动说明，没有新变化提示「没有新变化需要整理」；未配模型密钥 / 正在整理 / 整理期间被手动改过返回 409 并提示。
   - **自动同步**：页面闲置时每 60 秒、窗口重新聚焦时，只要没有未保存的改动就静默拉取最新文档，自动整理写进来后文本域会跟着更新。
4. **后台自动整理**：调度器任务 `memory_maintenance` 每半小时（每小时 :05 / :35，`Asia/Shanghai`）跑一次：读当前持仓、近 30 笔实盘交易、生效自选与理由、生效原话与不碰行业、启用口径、已采纳偏好规则、画像摘要等事实，算一个摘要存 `app_settings.memory_facts_digest`（不含当天日期）；摘要没变就跳过、不调模型；变了就调模型把当前文档与事实合并成完整新版（`MemoryUpdate {content, change_summary}`），输出必须按「关于我 / 偏好与纠正 / 研究约定 / 不碰什么」四块保留内容，不把进展、待办、今日计划写进记忆（那些归事项简报与计划模块）；保存前比对基准内容，期间有人手动保存则本次放弃（conflict）不覆盖；成功写一条「自动整理」版本；无模型密钥安静跳过；同一时刻只允许一个整理任务。
5. **不再展示的旧三卡**：原「训练场规则（N）」「我说过的（N）」「我不碰的行业」三张卡以及 `停用 / 不再采用 / 恢复` 按钮都从设置页移除；对应接口（`POST /api/training/rules/{rule_id}/dismiss`、`PATCH /api/preferences/notes/{note_id}`）仍保留，复盘、模拟、框架等仍在使用。

**不在这里展示的**：选股口径（`rules`，来自 `criteria` 的规则文案）、纠正率（`stats`）、画像（`style`）、证据（`evidence`）、灰度（`replay`）。设置里已没有「我的口径」页签（`CriteriaPanel.tsx` 保留文件但不再挂载）；`GET /api/preferences/profile` 仍照旧返回 `rules / stats / style / evidence / replay`，设置页已不再调用，复盘页等仍读取（详见 §1.4）。

**定位**：这份文档由 agent 按事实持续整理、持续演化，用户也可以直接点击编辑；助理 / 深度研究 / 推荐卡 / 计划引擎 / 今日推荐读取它作背景（见 §3），但不参与框架编译、不改选股口径与排序。

## 1. 数据源

### 1.1 真源（会编译进「我的框架」）

| 表（模型） | 存什么 | 页面 | 谁写入 |
| --- | --- | --- | --- |
| `criteria`（`Criterion`） | 选股口径：`tag_key`、维度、标签、指标、比较符 `op`、阈值 `value`、`enabled` | 找股「按口径排名 / 我的口径筛选」；框架「选股口径」（只读快照）。设置 → 我的口径 与 记忆「我按什么挑」均已移除 | 直接改（`PATCH /api/criteria/{criterion_id}`，当前无独立页面入口）；框架页采纳口径建议；模拟 / 复盘助手采纳 `target=criterion` 的训练场规则 |
| `training_rules`（`TrainingRule`） | 训练场 / 实盘复盘规则草案：`text`、`basis`、`target`（`criterion` 改口径 / `preference` 记偏好）、`source`（`sim` / `real`）、`status`（`pending` / `adopted` / `dismissed`）、`decided_at` | 我的 → 模拟（`sim`）、复盘 → 实盘 · 复盘助手（`real`）；`target=preference` 且 `adopted` 进框架「交易纪律」，在 `memory_documents` 还没保存过时进入记忆文档预填，也是记忆自动整理的事实来源 | 生成草案（`POST /api/training/rules/draft`）；采纳 / 不要（`/adopt`、`/dismiss`） |
| `style_profiles`（`StyleProfile`） | 从「买过的」样本与「否掉的」负样本学出的风格画像（`payload_json` + `summary`） | **不展示在记忆区**；框架「选股口径 · 风格画像」 | 无手动写入口；哨兵扫描 `criteria.scan_candidates` 末尾自动重建（`criteria.py:582-583`），每次追加一行，读取最新一行 |
| `preference_notes`（`PreferenceNote`） | 「我说过的」：标的 / 行业、理由 `reason`、原话 `text`、当时特征 `snapshot_json`、来源 `source`、是否生效 `active`；**append-only，不删行** | 记忆文档还没保存过时，`active=true` 的进预填；记忆自动整理也读取生效原话；`active=true` 且有 `text` 的进框架「边界与沟通」；设置页不再逐条展示（复盘页「你上次说的」仍读最近一条生效原话） | 找股候选「不对」（`POST /api/sentinel/feedback` → `source=candidate`）；采纳助理候选（`POST /api/framework/suggestions/{suggestion_id}/adopt`，`suggestion_id=candidate:{id}` → `source=assistant`）；今天页待办卡「不用了」带理由或原话（`POST /api/todo/feedback` → `source=todo`；撤销时置 `active=false`） |
| `sentinel_feedback`（`SentinelFeedback`） | 对找股候选的**当前**表态：`action`（`dismiss` / `research`）、`reason`、`updated_at`；同一 `market + code` 只留一行，再表态就覆盖 | 无单独页面；在找股候选卡操作，结果体现在找股名单与记忆文档预填的「我不碰的行业」；文档保存过后不随它即时变化，由记忆自动整理按 30 天窗口并入 | `POST /api/sentinel/feedback`；`dismiss` 在 30 天窗口内屏蔽这只票，`reason=sector` 把整个行业后置 |

`preference_notes.source` 目前实际写入有 `candidate`（找股候选「不对」）、`assistant`（采纳助理候选）与 `todo`（今天页待办卡「不用了」带理由或原话）三种；代码和测试里保留了 `signal` 的展示分支，但目前没有真正写入它的路径。

### 1.1.1 记忆文档（不编译进「我的框架」）

| 表（模型） | 存什么 | 页面 | 谁写入 |
| --- | --- | --- | --- |
| `memory_documents`（`MemoryDocument`） | 设置页「记忆」文档：单行 `id=1`、`content`（Text）、`updated_at`；没有行时读取按 §0 的三块现有记忆拼预填；接口里的 `updated_by / updated_by_label / auto_updated_at / revision_count` 由最新版本推导 | 设置 → 记忆（`GET/PUT /api/preferences/document`） | 用户编辑后自动保存（`PUT`，≤20000 字）；后台定时记忆整理（`memory_maintenance`）、手动「立即整理」、助理「记进记忆」、恢复历史版本 |
| `memory_revisions`（`MemoryRevision`） | 记忆文档历史版本：`content`、`summary`、`source`（`prefill` / `baseline` / `manual` / `auto` / `assistant` / `restore` / `migrate` / `correction`）、`created_at` | 设置 → 记忆「历史」弹层（列表 / 展开全文 / 恢复） | 每次真正的内容变化由 `memory_document.save_document` 追加；启动迁移前留 `baseline`「修改前」版本；手动连续输入 5 分钟内合并成一条；恢复只复制成新版本、不删旧版本 |

记忆文档**不参与** `framework.py` 编译与找股扫描排序：改文档不会改选股口径、排序或框架版本。它作为只读背景被五处读取：AI 助理上下文（`payload.memory`，截 4000 字；读取前通过 `memory_document.prioritized_content` 把「偏好与纠正」「研究约定」排到最前，再排「关于我」「不碰什么」，避免重点被截掉，来源 chip「我的记忆」）、深度研究 `user_context.my_rules.memory`（截 4000 字；只有记忆、没有规则时也返回）、推荐卡一句话 `brief.my_context.my_memory`（截 2000 字）、计划引擎 `plans.collect_plan_facts`（截 6000 字）、今日推荐 `today_feed.collect_pool`（截 4000 字）。旧三块业务表的写入与读取路径保持不变。

### 1.1.2 计划、阻碍与今日推荐（不编译进「我的框架」）

| 表（模型） | 存什么 | 页面 | 谁写入 |
| --- | --- | --- | --- |
| `agent_plans`（`AgentPlan`） | 智能体按记忆与事实维护的当前计划：`security_id`（可为空，仅限找股候选里未建档的股票）、`title`、`detail`、`reason`、`status`（`active` / `done` / `dropped`）、时间 | 今天页右侧「当前计划」；今日推荐候选池；`GET /api/plans` | `plans.refresh_plans`（调度 `agent_plan` 或今天页「刷新计划」）：模型整批重写，旧 active 未被返回即 `dropped`，最多 8 条 active；不能用事实里没出现过的股票（找股候选也算事实）；模型返回空列表时不清空已有计划（记 `no-change` 并写 digest）；模型给的 `status` 非法时按 `active` 兜底 |
| `agent_blockers`（`AgentBlocker`） | 阻碍：`plan_id`、`security_id`、`kind`（`authorization` 授权 / `operation` 操作意见 / `info` 待补充）、`source`（`system` / `agent`）、`title`、`detail`、`action_hint`、`fingerprint`（唯一）、`status`（`open` / `done` / `dismissed`）、`resolved_at` | 今天页「待处理阻碍」；今日推荐候选池；`GET /api/plans`；`POST /api/todo/feedback`（今天页知道了 / 不用了；旧 `PATCH /api/blockers/{id}` 保留兼容） | 系统类（`source=system`）由 `plans.collect_system_blockers` 确定性生成：缺 `ARK_API_KEY`（`authorization`）、数据源 `down`（`info`）、iFinD 今日额度用完（`authorization`）、iFinD 凭据读取失败（`authorization`，凭据探测最多 6 小时一次，被节流时不会顺手关闭旧凭据阻碍）；条件不再成立时自动 `done`；用户处理后 24 小时内若仍成立会重新 `open`。模型类（`source=agent`）只允许 `operation` / `info`，模型若给 `authorization` 会被过滤；同一事实指纹的用户处理后 24 小时冷却内不重复打开；模型不再返回的旧操作意见自动 `done` |
| `today_items`（`TodayItem`） | 今日推荐：`date`、`fingerprint`（候选 `key`，`(date, fingerprint)` 唯一）、`kind`（`plan` / `blocker` / `notice` / `valuation` / `checkpoint` / `trigger` / `opportunity`）、`security_id`、`ref_type / ref_id`、`title`、`why`、`priority`（1..5）、`payload_json`、`status`（`active` / `expired` / `handled` / `dismissed`）、`handled_at` | 今天页「今日推荐」；`GET /api/dashboard`；`POST /api/todo/feedback`（今天页知道了 / 不用了；旧 `PATCH /api/today/items/{id}` 保留兼容） | `today_feed.refresh_today_feed`（调度 `today_feed` 或今天页「刷新推荐」）：确定性候选池（当前计划、待处理阻碍、未处理 critical / important 公告、估值信号、判断点提醒、到价事件、找股最新候选）+ 记忆 → 模型只能按 `key` 从池里挑 0–10 条并写 `why`；不在池内的 key / 重复 key / 空 `why` 丢弃，`priority` 夹到 1..5；所有 key 都非法时抛 `TodayFeedError` 且不写 digest；同日按 `(date, key)` upsert；未选中的 active 改 `expired`（下次选中可重新激活）；`handled` / `dismissed` 同日不再重推；模型调失败不写 digest |
| `todo_feedback`（`TodoFeedback`） | 待办表态记录（append-only，不删行）：`target_type`（`today_item` / `blocker` / `alert` / `trigger_event`）、`target_id`、`target_kind`、`security_id`、`market / code / name`、`action`（`handled` / `dismissed`）、`reason`、原话 `text`、`snapshot_json`（表态时标题 / 内容 / 关联判断点等快照）、`source=todo`、`active`、`note_id`（关联 `preference_notes.id`，可空）、`created_at / updated_at` | 今天页表态与页头反馈条「撤销」；无单独历史页 | `stock_agent/todo_feedback.py`：`record_feedback` 校验目标与参数、按 target 读快照并改目标状态 / 写 ack、写 `todo_feedback`（仅 `dismissed` 且带理由或原话时追加 `preference_notes(source=todo, active=true)`）；`undo_feedback` 置本次 `active=false`、关联原话 `active=false`、按 action 恢复目标状态（同目标已有更新 active 反馈时只停用本次，`restored=false`） |

两份事实 / 候选摘要分别存 `app_settings.agent_plan_digest` 与 `app_settings.today_feed_digest`：非强制刷新时摘要没变不调模型（`skipped=unchanged`）；无模型密钥跳过（`no-key`）；同一任务正在跑时另一路跳过（`busy`）；手动刷新按钮与刷新接口传 `force=True`，仍会做无密钥 / 并发检查。今日推荐候选池为空时返回 `no-candidates`。两处都只读记忆与业务表，不写记忆、不改口径 / 阈值 / 权重，也不改今日推荐之外的其他页面。

### 1.2 编排、版本与日志（不是四层内容的真源）

| 表 | 作用 | 写入 / 更新 |
| --- | --- | --- |
| `framework_versions` | 「我的框架」只读快照：`version`、`digest`、`payload_json`、`trigger`（`init` / `change`）、`created_at` | `GET /api/framework` 调 `framework.ensure_framework`：首次生成 v1；内容 digest 变了才追加下一版，重复请求不刷版本 |
| `framework_events` | 关键动作日志：`kind`、`security_id`、`ref_type / ref_id`、`title`、`detail_json`、当时 `framework_version` | 各写路由的 `_safe_event` 自动记（交易、改口径、停用原话、规则草案 / 采纳 / 不要、候选 / 建议的采纳 / 不要、判断点判定、启动研究、模拟单等）；写失败只 warning + rollback，不影响原动作 |
| `framework_candidates` | 助理回答下「记进框架」的待确认候选：`source`、`text`、`conversation_id`、`message_id`、`status`（`pending` / `adopted` / `dismissed`）；`message_id` 唯一 | `POST /api/assistant/messages/{message_id}/candidate` 创建；`POST /api/framework/suggestions/{suggestion_id}/adopt` 或 `/dismiss` 处理（`suggestion_id=candidate:{id}`） |
| `framework_suggestion_dismissals` | 口径建议点「不要」后的 30 天冷却：`fingerprint` 唯一、`source`、`dismissed_at`、`cooldown_until` | `POST /api/framework/suggestions/{suggestion_id}/dismiss`（`suggestion_id=criteria:{tag_key}:{value}`） |

### 1.3 相关但不属于本模块

| 数据 | 是什么 | 页面 / 接口 | 说明 |
| --- | --- | --- | --- |
| `watchlist.thesis_note` | 自选理由 | 我的 → 自选「改备注」；`PATCH /api/watchlist/{security_id}`（添加自选时也可填） | 只被助理的 `user_context.focus` 和个股页展示读取；**不进记忆区、不进框架四层**。移出自选是 `active=false`，行不删 |
| `profile_snapshots` | 交易画像：从交易记录本地算出的行为特征 + 一段人话 | 我的 → 交易「我的画像」；`GET /api/profile` | 不是记忆或框架的真源 |
| `checkpoints` | 判断点：研报起草，用户逐条勾「成立 / 推翻 / 作废」 | 个股页「判断」；`PATCH /api/checkpoints/{checkpoint_id}` | 属于投资逻辑，助理 / 研报 / 今天页 / 计划引擎 / 今日推荐候选池会读；不参与框架编译 |
| `assistant_conversations` / `assistant_messages` | 助理对话记录 | AI 助理抽屉 | 不是记忆真源；「记进框架」从助理消息发起 |
| `agent_plans` / `agent_blockers` / `today_items` / `todo_feedback` | 计划、阻碍、今日推荐、待办表态记录 | 今天页 / `/api/plans` / `/api/dashboard` | 由模型按记忆与事实生成的状态表与用户表态记录，不是记忆或框架的真源（见 §1.1.2）；`todo_feedback` 带理由 / 原话时会写 `preference_notes(source=todo)`，后者是偏好原话真源 |

### 1.4 仍随接口返回、但记忆区不再展示的统计

| 字段 | 来源 | 还被谁用 |
| --- | --- | --- |
| `stats`（纠正率） | `preferences.correction_stats(days=7)`：近 7 天 `preference_notes(source=candidate)` 条数 ÷ `sentinel_echo(kind=pushed)` 推卡数 | `GET /api/preferences/profile`；复盘页「熟悉度指标」（取 90 天）；飞书周报 |
| `style`（画像） | `style_profiles` 最新一行的摘要 / 样本数 / 负样本数 | `GET /api/preferences/profile`；框架「选股口径 · 风格画像」；找股扫描；推荐卡 `brief.my_context` |
| `evidence`（证据） | `stock_agent/evidence.py` 从判断快照算出的各维度区分度（`evidence` 表） | `GET /api/preferences/profile`、`GET /api/evidence`；找股排序评估 |
| `replay`（灰度） | `stock_agent/ranking.py` 的留一法回放（`ranking_replay` 表） | `GET /api/preferences/profile`；排序层灰度回放（灰度阶段不动今天页顺序） |

`GET /api/preferences/profile` 的响应结构保持不变；设置页已不再调用它（记忆区改为读写 `GET/PUT /api/preferences/document`），复盘页等仍按原样读取。

## 2. 页面入口

- **今天**：`/`（`TodoPage.tsx`）。头部「待办 N 件」+ 明细（阻碍 / 触发 / 判断点 / 估值 / 重要公告）与四个操作按钮不变。主区自上而下：
  - **今日推荐**（`.today-feed-group`）：分组头「今日推荐 N 条 · YYYY-MM-DD」+ 右侧「刷新推荐」；每条卡片展示类型标签（操作意见 / 待补充 / 机会 / 公告 / 估值 / 判断点 / 到价等）、标题（有 `payload.source_url` 时点开原文）、证券名称与代码、「为什么推给你：…」，右侧「问助理 / 看个股 / 知道了 / 不用了」（`知道了` 所有类型都有；`不用了` 除 `notice` 公告类外都有；`不用了` 打开拒绝弹窗，可选理由 + 可选原话，提交后记录 `todo_feedback` 并在页头显示反馈条）。
  - **待处理阻碍**（`.today-blocker-group`，有数据才渲染）：分组头「待处理阻碍 N」；每张卡展示阻碍类型标签（授权 / 操作意见 / 待补充）、标题、证券、「detail」与「action_hint」；操作：授权类显示「去设置」（跳设置页），非授权类且已配模型显示「问助理」，有「知道了 / 不用了」（`不用了` 打开拒绝弹窗，可填可选理由与一句原话），有 `security_id` 时「看个股」。所有操作意见都写明需用户确认、系统不会自动下单。
  - **原有待办**：触发 / 判断点 / 估值 / 重要公告卡片（见 §6.4）；触发与判断点有 `知道了` / `不用了`，估值有 `这次不动` / `不用了`（`不用了` 打开拒绝弹窗，都走 `POST /api/todo/feedback`，可填可选理由与一句原话），重要公告只有 `标已处理`（批量 / 逐条仍走 `PATCH /api/alerts/{id}`，保持轻量不收集拒绝理由）。
  - **当前计划**（右侧栏持仓 / 自选下方）：卡头「当前计划 N」+「刷新计划」，最多 8 条，逐条显示标题、证券、「detail / reason」、「问助理 / 看个股」；空态「还没有计划」。
  - 「问助理」通过 `window.dispatchEvent(new CustomEvent('sa-assistant-open', { detail: { type, id, securityId, label, prompt } }))` 联动全局助理抽屉，预填问题并带 `focus_type / focus_id`（见 §3 AI 助理）。
- **设置**：`/settings`（`SettingsPage.tsx`）是一屏单页、无页签：左列「记忆」（`PreferencePanel.tsx`，顶部显示「关于我 / 偏好与纠正 / 研究约定 / 不碰什么」四个固定小标题，下面一个可点击编辑的文本域，接口 `GET/PUT /api/preferences/document`；停手 / 失焦自动保存，没保存过时按现有三块记忆预填；底部状态 +「历史 N / 立即整理」）与「研究模型」（`ModelSettings.tsx`），右列「系统」（`TasksPage.tsx`，后台任务列表新增 `agent_plan`「计划与阻碍」与 `today_feed`「今日推荐」）。旧 `?tab=criteria|preference|model|system` 都打开这同一页；`?tab=trades` 仍重定向到 `/me?tab=trades`。
- **改选股口径**：设置里已没有「我的口径」页签（`CriteriaPanel.tsx` 保留但不再挂载）。界面只剩 我的 → 框架「待确认建议」采纳口径建议（`POST /api/framework/suggestions/{suggestion_id}/adopt`），或在 我的 → 模拟 / 复盘实盘助手 采纳 `target=criterion` 的训练场规则；接口 `GET/PATCH /api/criteria` 仍在。
- **我的 → 框架**：`/me?tab=framework`（`FrameworkPanel.tsx`，接口 `GET /api/framework`）：四层当前生效规则（选股口径 / 交易纪律 / 研究标准 / 边界与沟通）、版本 `框架 vN` 与生成时间、待确认建议（`待确认建议 N`，弹层里 `采纳` / `不要`）、近 90 天回看。
- **我的 → 自选**：`/me?tab=watchlist`：加自选、改备注（`thesis_note`）、移出。
- **复盘**：`/review`（`ReviewPage.tsx`）：第三行「你上次说的」只取最近一条生效原话（不再用「最近口径」兜底），`改掉` 只停用该原话；确认过之后 7 天内显示「最近说的都确认过了」，没有说话记录时显示「还没说过什么」，空态不再有「去设置定口径」按钮。下方是差距卡（口径 / 偏好原话 / 训练规则条数、熟悉度指标）与「实盘 · 复盘助手」规则草案（`source=real`）。完整的记忆仍在设置页，复盘页不展示全部。
- **我的 → 模拟**：`/me?tab=sim`（`SimAccountView showOverview`，有模拟账户时）：训练小结与规则草案（`source=sim`），可生成 / 采纳 / 不要 / 停用。
- **找股**：`/discover`（`SentinelTodayPage.tsx`）：候选卡上「深研 / 不对 + 理由（可补一句原话）」→ `POST /api/sentinel/feedback`；被否的票 30 天不再出现，选「行业不想碰」会把该行业往后排，原话写进 `preference_notes`（记忆文档还没保存过时会出现在预填里）。
- **AI 投资助理**：全局右侧抽屉（`AssistantDrawer.tsx`）：上下文自动带当前框架、用户上下文、记忆文档（`payload.memory`，先读「偏好与纠正」「研究约定」）、当前计划 / 待处理阻碍 / 今日推荐（各最多 8 条）以及点「问助理」带进来的条目（`today_focus`），回答会按「框架 vN · 编号（标题）」引用；顶部上下文条显示「工作台全局 / 个股名 / 今日推荐：… / 当前计划：… / 待处理阻碍：…」，条目焦点时旁边有「清除」；对话里纠正助理时显示带日期和用户原话的「记忆纠正确认卡」（`确认写入 / 忽略`，确认后才写进「偏好与纠正」）；每条回答下「记进框架」存为待确认候选，「记进记忆」弹小表单把一句话追加进记忆文档。
- **单账号登录（可选）**：项目已移除访客模式与示例库，只保留一个可选的单账号登录（`AUTH_ENABLED` 默认关闭，本机直接使用；公网部署时设 `AUTH_ENABLED=true` 并配置 `AUTH_USERNAME` / `AUTH_PASSWORD`）。开启后所有读写接口（登录 / 退出 / 当前账号 / 数据源体检除外）都要求先登录，同一个账号拥有全部功能；设置页不再重定向。

## 3. 哪些模块读取

| 读取方 | 读什么 | 用在哪 |
| --- | --- | --- |
| 计划引擎（`plans.refresh_plans` → `ArkResearchClient.update_plans`） | 记忆文档（`effective_content`，截 6000 字）；事实快照：持仓、最近 10 笔实盘交易、生效自选与理由（30）、未结判断点（20）、未处理告警（10）、未到价事件（5）、找股最新候选（每市场 4）、数据新鲜度、今天日期；当前 active 计划与 open 的 `source=agent` 阻碍 | 模型整批给出最新 `plans`（带 id 更新 / 不带 id 新建 / done·dropped 归档）与 `blockers`（只许 `operation` / `info`，需用户确认、写明不自动下单）；系统类阻碍（缺密钥 / 数据源 down / iFinD 额度与凭据）不走模型，由 `collect_system_blockers` 确定性产生。模型只引用 facts 里出现过的股票（含仅在找股候选里、未建档 Security 的股票，`security_id` 可为空） |
| 今日推荐（`today_feed.refresh_today_feed` → `ArkResearchClient.select_today_items`） | 记忆文档（截 4000 字）；确定性候选池：当前 active 计划（≤8）、open 阻碍（≤8）、未处理 critical / important 公告（≤12）、估值信号（≤5）、判断点提醒（≤5）、到价事件（≤5）、找股最新候选（每市场 4） | 模型只能按候选 `key` 挑 0–10 条、写 `why` 与 `priority`（1..5）；校验非法 key / 空 why / 重复并丢弃；`why` 必须结合记忆或候选事实；不给买卖建议、不预测涨跌、不写目标价 |
| AI 投资助理（`assistant.build_context` → `user_context.build_user_context`） | 框架四层 `framework.context_pack`（最多 40 条 / 1200 字，单条详情截 180 字）；`user_context`：`framework`、`insight`（差距 / 熟悉度 / 待确认）、`actions`（近 90 天最近 8 条）、`focus`（该股 `thesis_note`、持仓、近 90 天交易与原话）；最近事件 8 条；记忆文档 `payload.memory`（先按「偏好与纠正」「研究约定」优先排序再截 4000 字，预填也算）；当前计划 / 待处理阻碍 / 今日推荐（各最多 8 条，`payload.plans / blockers / today_items`）；点「问助理」带进来的条目 `payload.today_focus`（`type` / `label` / 标题 / why 或 detail / security 等，自动把关联个股纳入个股上下文） | 提示词第 6 条要求涉及口径 / 纪律 / 偏好 / 我要求记住的事时引用「框架 vN · 编号（标题）」或 memory 里实际存在的内容；存在 `today_focus` 时先围绕它解释、只引用实际字段，操作意见只是需用户确认的记录；来源 chip 追加「我的框架 vN」「近 90 天差距与熟悉度」「我的记忆」「当前计划」「待处理阻碍」「今日推荐」与条目焦点标签，去重后最多 14 个 |
| 深度研究（`services.run_deep_research`） | `user_context.my_rules` 的子集：`criteria:*`（≤20）、`pref:*`（≤10）、`training:*`（≤10）；记忆文档非空时附带 `memory`（截 4000 字）；不含 `style:summary`、`stats:*`、`research:*` | 作为 `my_rules` 传给 `ArkResearchClient.deep_research`，提示词里只作「我的标准」背景、不作公司事实证据；另带该股 + 全局最近框架事件 6 条 |
| 推荐卡 / 初判（`brief.my_context`） | 启用的 `criteria`（`my_criteria`）、最近实盘买入（`i_bought`）、最近 5 条生效 `preference_notes`（`i_dismissed`）、`style_profiles` 摘要、已采纳偏好规则（`my_training_rules`）、近 90 天差距事实（`my_recent_90d`）、记忆文档 `my_memory`（截 2000 字） | 生成候选卡「一句话」与初判上下文（`brief.refresh_briefs`；模型只负责解释，不改排名） |
| 找股 / 哨兵扫描（`criteria.scan_candidates`） | 启用的 `criteria`（打分）；`sentinel_feedback` 的 30 天窗口（否掉的票剔除、`sector` 行业后置）；`style_profiles` 的样本与负样本（负样本来自 `source=candidate` 且 `active` 的 `preference_notes` 快照） | 每日哨兵扫描 / 手动重扫 / 改口径后重扫；扫描末尾保存新画像。`/api/screener/filter` 筛股也读 `criteria` 与风格画像打分 |
| 复盘与洞察（`framework_insight`、`preferences.preference_profile`） | 启用的 `criteria`、生效 `preference_notes`、已采纳 `training_rules`、交易统计、纠正率、规则回看（引用 / 动作 / 例外） | `GET /api/framework/insight`、`GET /api/preferences/profile`；复盘页。设置 → 记忆区只读写 `memory_documents` 文档（预填时读其中的 `training_rules` / active `memories` / `blocked_industries`），不读取 `rules` 与统计字段 |
| 飞书周报（`services.send_weekly_digest` → `preferences.weekly_review_text`） | 近 7 天 `preference_notes`（按 `candidate` / 其它来源分组）与纠正率 | 周报末尾「这一周收到的纠正」 |

**不读取记忆的**：

- 今天页 `GET /api/dashboard`、`GET /api/plans`、自选资讯 `GET /api/notices`：本身只读库里已生成好的计划 / 阻碍 / 今日推荐行，不直接调模型、不读记忆；记忆是在后台 `agent_plan` / `today_feed` 任务（或手动刷新）里被模型读取的。今天页原规则待办（到价提醒、判断点、估值、重要公告）仍是用户亲手设或规则触发。
- 估值信号（`signals.py`）、判断点复核（`thesis.py`）：都没有引用 `criteria` / `preferences` / `framework` / `user_context`；它们产出的未处理告警会作为候选进入今日推荐池（模型只负责挑，不改其生成）。
- 公告监控与变更评估（`services.monitor_security` → `agent.assess_change`）：输入只有证券基础信息、公告正文、上一份研报；自选理由、判断点、持仓、记忆原话没有直接进入（上一份研报生成时可能间接带过 `my_rules`）。公告的 `critical` / `important` / `routine` 是公告自身的重要级别，不是「按记忆推荐」的结果；只有 critical / important 未处理公告进入今日推荐候选池。

## 4. 写入与撤销方式

| 操作 | 入口 / 接口 | 写到哪里 / 效果 | 撤销 / 恢复 |
| --- | --- | --- | --- |
| 编辑记忆文档 | 设置 → 记忆（点击文本域编辑；停手 800ms / 失焦 / 离开页面自动保存）；`PUT /api/preferences/document` | 覆盖写 `memory_documents` 单行（`id=1`、`content`、`updated_at`，≤20000 字）；空串也会保存；每次真正变化在 `memory_revisions` 留「手动编辑」版本（5 分钟内合并），第一次改动前先留旧内容 | 打开「历史」恢复任意旧版本；再改或清空也可以 |
| 自动整理记忆 | 调度器 `memory_maintenance`（每小时 :05 / :35，`Asia/Shanghai`）；服务 `stock_agent/memory_maintenance.py` | 读持仓 / 近 30 笔实盘交易 / 生效自选与理由 / 生效原话与不碰行业 / 启用口径 / 已采纳偏好规则 / 画像摘要 / 未结判断点；摘要存 `app_settings.memory_facts_digest`，变了才调模型重写整篇文档并留「自动整理」版本；无密钥跳过；模型生成期间被手动改过则放弃本次不覆盖 | 打开「历史」恢复整理前的版本 |
| 立即整理记忆 | 设置 → 记忆「立即整理」；`POST /api/preferences/document/refresh` | 先保存未提交编辑，再立刻跑一次自动整理；无模型密钥 / 正在整理 / 期间被修改返回 409 | 打开「历史」恢复整理前的版本 |
| 恢复历史版本 | 设置 → 记忆「历史」弹层每行「恢复」；`POST /api/preferences/document/revisions/{revision_id}/restore` | 把该版本内容复制成一条新的「恢复历史」版本并写回文档；旧版本不删；内容已相同返回 `restored=false` 不加版本 | 再恢复到其它版本即可 |
| 助理记进记忆 | 助理回答下「记进记忆」弹小表单（预填上一句，≤500 字）；`POST /api/assistant/messages/{message_id}/memory` | 把一句话作为 `- …` 追加到文档（已分区文档写进「偏好与纠正」，旧格式文档仍追加到末尾）并留「助理记入」版本；完全相同的一行不重复追加（`added=false`）；只允许对 `role=assistant` 的消息记 | 打开「历史」恢复到记入前的版本，或手动删掉这一行 |
| 记忆纠正确认卡 | 用户在对话里说「以后别这样」「记错了」这类纠正：助理调用 `propose_memory_correction` 只生成带日期和用户原话的确认卡，不写记忆；用户点「确认写入」才调 `POST /api/preferences/document/correction`（`quote / content / date`） | 把 `- 日期：纠正内容（原话：…）` 追加进「偏好与纠正」并留「纠正确认」历史版本；未点确认 / 点忽略不写任何内容；空文档也会落成完整四分区 | 打开「历史」恢复到写入前的版本 |
| 刷新计划与阻碍 | 今天页「刷新计划」；`POST /api/plans/refresh`；调度器 `agent_plan`（每小时 :10 / :40，`Asia/Shanghai`）；服务 `stock_agent/plans.py` | 先同步系统类阻碍（缺模型密钥 / 数据源 down / iFinD 额度与凭据），再按记忆与事实让模型整批重写 `agent_plans`（最多 8 条 active；未返回的旧 active → `dropped`）与模型类 `agent_blockers`（只 `operation` / `info`；旧操作意见未返回 → `done`；模型未给任何计划 / 阻碍 → `no-change` 不清空并写 digest；已有阻碍被用户处理 24h 内不重开）；无密钥 409、正在跑 409、模型失败 502；结果返回最新 `plans / blockers / change_summary / stats` | 没有手动编辑 / 删除计划的入口；等下一次模型重写（旧计划未返回自动 `dropped`）或手动再刷新；模型失败不改动已有计划 |
| 处理阻碍（知道了 / 不用了） | 今天页阻碍卡按钮；`POST /api/todo/feedback`（`target_type=blocker`，`action=handled` / `dismissed`，可带 `reason` + `text`；旧 `PATCH /api/blockers/{id}` 保留兼容）；`不用了` 打开拒绝弹窗 | 更新 `agent_blockers.status` 与 `resolved_at`，成功后从待办移除；写 `todo_feedback`（不删行）；`dismissed` 且带理由或原话时追加 `preference_notes(source=todo, active=true)`（有效理由原样存，未知理由有原话或只有原话归 `other`；都空不建）；不写 `sentinel_feedback`、不改口径 / 规则、不自动 30 天屏蔽。模型类阻碍 24 小时内不因同一事实指纹重开；系统类阻碍处理 24 小时后若条件仍成立会重新 `open`；授权类阻碍通过修复配置（缺密钥 / 数据源 / iFinD 凭据与额度）由下一次系统检查自动 `done` | 页头反馈条「撤销」→ `POST /api/todo/feedback/{feedback_id}/undo`：本次 feedback 与关联 `preference_note` 置 `active=false`（不删行）、阻碍恢复 `open` / `resolved_at=null`（同目标已有更新 active 反馈时只停用本次）；或等冷却 / 24h 后仍成立再出现 |
| 刷新今日推荐 | 今天页「刷新推荐」；`POST /api/today/refresh`；调度器 `today_feed`（每小时 :20 / :50，`Asia/Shanghai`）；服务 `stock_agent/today_feed.py` | 收集候选池 + 记忆，调模型挑 0–10 条并写 `why` / `priority`；同日 `(date, fingerprint=key)` upsert；未选中的 active → `expired`；`handled` / `dismissed` 不重推；无候选返回 `no-candidates`；非强制时候选池摘要不变跳过（`unchanged`）；无密钥 409、正在跑 409、模型失败或全部 key 非法 502，失败不写 digest、不动现有推荐 | 手动刷新（`force=True`）可重算；过期条目不删除；被表态的条目当天不重推 |
| 今日推荐表态（知道了 / 不用了） | 今天页推荐卡按钮：`知道了` → `POST /api/todo/feedback`（`target_type=today_item`，`action=handled`）；`不用了` → 拒绝弹窗（可选理由 + 可选原话，机会卡复用候选 5 类理由，计划 / 阻碍类用新增理由）→ `action=dismissed`；公告类只有 `知道了`；旧 `PATCH /api/today/items/{id}` 保留兼容 | 更新 `today_items.status` / `handled_at`，成功后从今日列表移除；写 `todo_feedback`；仅 `dismissed` 且带理由 / 原话时追加 `preference_notes(source=todo, active=true)`（未知理由有原话或只有原话归 `other`）；不写 `sentinel_feedback`、不写 `judgment_snapshots`、不改选股口径 / 规则、不自动 30 天屏蔽；当天不再被重新推出（刷新时保留表态） | 页头反馈条「撤销」→ `POST /api/todo/feedback/{feedback_id}/undo`：本次 feedback 与关联原话置 `active=false`、`today_items` 恢复 `active` / `handled_at=null`（同目标已有更新 active 反馈时只停用本次）；当天不重推，次日候选池重新生成 |
| 到价 / 判断点 / 估值卡表态（知道了 · 这次不动 / 不用了） | 今天页待办卡按钮；`POST /api/todo/feedback`（`target_type=trigger_event` 或 `alert`，`action=handled` / `dismissed`，可带 `reason` + `text`）；`不用了` 打开拒绝弹窗 | 写 `alert_acks` / `trigger_event_acks` 与 `todo_feedback`（不删行）；`dismissed` 且带理由或原话时追加 `preference_notes(source=todo, active=true)`；不写 `sentinel_feedback`、不改口径 / 规则、不自动 30 天屏蔽；成功后从列表移除 | 页头反馈条「撤销」→ `POST /api/todo/feedback/{feedback_id}/undo`：删 ack、本次 feedback 与关联原话置 `active=false`、卡片恢复（同目标已有更新 active 反馈时只停用本次） |
| 撤销待办表态（改口） | 今天页页头反馈条「撤销」（只保留最近一次表态）；`POST /api/todo/feedback/{feedback_id}/undo` | 本次 `todo_feedback.active=false`；关联 `preference_notes` 置 `active=false`（不删行）；同目标没有更新 active 反馈时按 action 恢复目标（`today_items.status=active / handled_at=null`、`agent_blockers.status=open / resolved_at=null`、删除 `alert_acks` / `trigger_event_acks` 对应行），`restored=true`；同目标已有更新 active 反馈时只停用本次（`restored=false`）；已撤销再调幂等返回 `restored=false`；不存在 404 | 只能撤销（改口）后重新表态；历史记录仍留在 `todo_feedback` 可查 |
| 重要公告「标已处理」 | 今天页公告行「标已处理 / 全部标已处理」与展开逐条「标已处理」；`PATCH /api/alerts/{id}`（本轮未改） | 写 `alert_acks`，标已处理后从今天消失；不写 `todo_feedback`、不收集拒绝理由（公告保持轻量，没有「不用了」） | 无页面撤销入口；后续重新触发复核会按新提醒生成 |
| 改口径阈值或开关 | 无页面入口（设置 → 我的口径 已移除，`CriteriaPanel.tsx` 未挂载）；`PATCH /api/criteria/{criterion_id}`（`value` / `enabled` / `op`） | 更新 `criteria`；值变了触发重扫并写 `criterion_change` 事件（`detail.before` 留旧值） | 再改回来 / 重新启用；没有版本回滚按钮 |
| 采纳口径建议 | 我的 → 框架「待确认建议」；`POST /api/framework/suggestions/{suggestion_id}/adopt`（`suggestion_id=criteria:{tag_key}:{value}`） | 等同改口径 + 重扫；写 `criterion_change` | 同上，用接口改回 |
| 口径建议「不要」 | 同上 `/dismiss` | 写 `framework_suggestion_dismissals`，30 天冷却 | 无手动恢复；到期后条件仍在会重新出现 |
| 找股候选「深研」 | 找股候选卡；`POST /api/sentinel/feedback`，`action=research` | 覆盖同一 `market + code` 的 `sentinel_feedback`，清空 `reason`，解除 30 天屏蔽 | 30 天窗口到期自动失效；可重新表态覆盖 |
| 找股候选「不对」 | 找股候选卡（选理由或写一句原话）；同上，`action=dismiss` | 写 `sentinel_feedback`（30 天屏蔽；`sector` 行业后置）+ 追加一条 `preference_notes(source=candidate, active=true)`（原话可为空，快照保留当时特征）+ 记录判断快照 | 要解除屏蔽，重新提交 `action=research` 或等 30 天到期；把那条 `preference_notes` 停用（`active=false`）只停止它在框架 / 助理 / 推荐卡 / 画像负样本中的采用，**不等于**解除 `sentinel_feedback` 的屏蔽；原话可恢复 |
| 停用 / 恢复「我说过的」 | 复盘页「你上次说的」点「改掉」停用；`PATCH /api/preferences/notes/{note_id}`（`active=false` / `true`）；设置页已无条目开关 | 切换 `preference_notes.active`，不删行；写 `preference_active` 事件 | 再调接口恢复即可，双向 |
| 生成规则草案 | 我的 → 模拟（`source=sim`）/ 复盘实盘助手（`source=real`）；`POST /api/training/rules/draft?source=...` | 生成 0–3 条 `training_rules(status=pending)`，同 `source` 的旧 `pending` 被替换 | 未采纳的会被下一次生成替换；样本不足 400 / 未配模型 409 |
| 采纳训练规则 | `POST /api/training/rules/{rule_id}/adopt` | `target=criterion`：改口径 + 重扫；`target=preference`：`status=adopted`，进框架「交易纪律」，并在记忆文档还没保存过时进入预填；写 `rule_adopt` 事件 | 已采纳偏好规则可调 `POST /api/training/rules/{rule_id}/dismiss` 停用（`status=dismissed`，不删）；已采纳口径规则不能在此停用，需要时调 `PATCH /api/criteria/{criterion_id}` 改回；**没有恢复接口** |
| 忽略训练规则 | `POST /api/training/rules/{rule_id}/dismiss` | `pending` → `dismissed`（不再出现）；已采纳偏好规则 → 停用；写 `rule_dismiss` 事件（`was_adopted` 区分） | 无恢复接口 |
| 助理回答「记进框架」 | 助理消息下按钮；`POST /api/assistant/messages/{message_id}/candidate`（≤300 字） | 新建 `framework_candidates(status=pending)`，只存不改、不升版；同消息重复返回原条；写 `framework_candidate` 事件 | 到 我的 → 框架「待确认建议」里处理 |
| 采纳助理候选 | `POST /api/framework/suggestions/{suggestion_id}/adopt`（`suggestion_id=candidate:{id}`） | 追加 `preference_notes(source=assistant, active=true)` + 候选变 `adopted` + 写 `candidate_adopt`；`GET /api/framework` 随之升版 | 调 `PATCH /api/preferences/notes/{note_id}` 停用该原话（可恢复；设置页已无条目开关）；候选本身不能退回 `pending` |
| 不要训练草案 / 助理候选 | `POST /api/framework/suggestions/{suggestion_id}/dismiss`（`training:{id}` / `candidate:{id}`） | 规则 / 候选变 `dismissed`；写 `rule_dismiss` / `candidate_dismiss` 事件 | 无恢复接口 |
| 改自选理由 | 我的 → 自选「改备注」；`PATCH /api/watchlist/{security_id}`（`{"thesis_note": "..."}`） | 更新 `watchlist.thesis_note`（不在记忆 / 框架内，见 §1.3） | 可再改为空或重写；无历史记录 |
| 框架版本 | 只读；`GET /api/framework` 自动触发 `ensure_framework` | `framework_versions` 首次 v1，digest 变才追加下一版 | 没有回滚接口；把真源改回去后，下次请求会因 digest 变化再升一版，旧版本仍保留 |

**不能撤销或恢复的几处**（避免预期错位）：

- `framework_events` 只增不改，没有删除 / 编辑接口，也没有单独页面入口。
- `framework_versions` 只增不删，没有版本回滚按钮。
- `training_rules` 和 `framework_candidates` 一旦离开 `pending`（`adopted` / `dismissed`），没有 API 能改回 `pending`。
- `preference_notes` 从不删除，只能 `active` 开 / 关。
- 记忆历史列表默认只返回最近 30 条版本；更早版本仍在 `memory_revisions` 表里，但没有页面入口。
- `agent_plans` / `agent_blockers` / `today_items` 只保留当前状态行，不删行、没有单独历史页；待办表态（知道了 / 不用了 + 原因原话）追加到 `todo_feedback`（不删行），今天页只保留最近一次表态的反馈条与「撤销」入口（撤销后目标恢复、关联原话 `active=false`），没有单独的历史页（阻碍等冷却 / 24h 后仍成立会再出现，推荐当天不重推、次日重新生成）。
- 写接口没有额外的角色限制：默认本机单用户直接可用；开启单账号登录后，写记忆 / 偏好 / 计划 / 阻碍 / 今日推荐 / 待办反馈（含 `POST /api/todo/feedback`、`.../undo`）都只需登录，不再做访客拦截或每日次数限制。

## 5. 尚未实现 / 已知缺口

- **记忆自动维护的边界**：后台每半小时按事实摘要自动重写整篇文档、保留历史版本可回滚、「立即整理」、助理「记进记忆」，并已被助理 / 深度研究 / 推荐卡 / 计划引擎 / 今日推荐读取；但它不参与框架编译与找股排序。新增交易 / 反馈后最晚等下一个半小时任务（或手动「立即整理」）才进记忆，不是即时触发；历史列表只展示最近 30 条；恢复旧版本后要等下一次事实变化或手动「立即整理」才会再次自动更新。
- **没有独立的选股口径编辑页**：设置里没有「我的口径」页签（`CriteriaPanel.tsx` 保留但未挂载）；目前只能通过 我的 → 框架「待确认建议」或 模拟 / 复盘助手采纳 `target=criterion` 训练场规则间接改口径，接口 `PATCH /api/criteria/{criterion_id}` 仍在，找股页「按口径排名 / 我的口径筛选」也仍读取 `criteria`。
- **计划、阻碍、今日推荐是「事实摘要驱动」，不是实时**：后台每半小时跑 `memory_maintenance`（:05 / :35）→ `agent_plan`（:10 / :40）→ `today_feed`（:20 / :50）；摘要没变时跳过不调模型。新增交易 / 公告 / 公告处理后，最晚等到下一个调度点或手动点「刷新计划 / 刷新推荐」才反映；手动刷新是同步请求，会等到模型返回（模型忙时返回 409）。当前计划只由模型整批维护，没有手动新增 / 编辑 / 删除计划的界面；模型输出空列表时已有计划保留（`no-change`）。今日推荐同日去重，被表过态的条目当天不再推；次日会重新生成，未表过态但被 `expired` 的条目若再次被选中会重新激活。
- **待办反馈只记录原话，还没有结构化「信息偏好」与自动推荐闭环**：今天页所有表态都记入 `todo_feedback`，`不用了` 带理由或原话时追加 `preference_notes(source=todo, active=true)`（机会卡复用候选 5 类；阻碍 / 判断点 / 估值 / 到价 / 计划新增 `ignore` / `disagree` / `concluded` / `later` / `done` / `no_more` 等标签），会进入偏好原话、记忆自动整理与框架「边界与沟通」；但它仍是「一条被拒绝的条目 + 一句原话」，不是结构化的「哪类公告 / 事件 / 主题想多看或少看」信息偏好；单次拒绝不写 `sentinel_feedback`、不自动 30 天屏蔽、不改选股口径或规则，也不会让当天下一次推荐按理由自动调整排序（只有记忆整理 / 助理 / 推荐生成读取到这些原话后间接体现）。
- **散落的用户意图不在框架四层**：自选理由（`watchlist.thesis_note`）、判断点（`checkpoints`）、持仓与交易理由仍不进框架编译；记忆自动整理会读取它们并写进记忆文档，但不是即时写入（等摘要变化的下一次任务或「立即整理」）。
- **操作意见不自动执行**：阻碍里的 `operation` 只是模型给出的建议（写明「由你确认，系统不会自动下单」），系统没有一键下单 / 自动改自选 / 自动改判断点的能力，也不能替用户确认；模型也不能产生 `authorization` 类阻碍（只由系统确定性检查生成）。所有模型产出的计划 / 阻碍 / 推荐都禁止编造事实、预测涨跌、写目标价或承诺收益，但内容正确性仍取决于模型与输入事实，需要用户看一眼再确认。
