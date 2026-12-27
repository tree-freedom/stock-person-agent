---
name: verify
description: stock-person-agent 本仓库怎么验。三段：怎么跑（venv、ruff、定向 pytest、全量门禁、前端 lint/build、启动冒烟）、怎么试坏（先红后绿、外网闸门、空态与开关）、怎么报（固定模板与实测口径）。命令里的数字来自 2026-12-27 A 股 + 港股代码表数据源改造的实跑。
---

# stock-person-agent 验证说明

一句话：改之前按改动面挑命令，改完跑对应门禁；报告里每个数都来自实跑。

基线（2026-12-27，A 股 + 港股代码表数据源改造）：全量 1019 条；全量 pytest 自报 344.30 秒（5 分 44 秒）；后端门禁 ruff + pytest 合计约 348 秒（本次未改前端，前端 lint/build 未重跑）。

## 一、怎么跑

### 0) 一次性环境

```bash
python3 -m venv .venv
# 后端依赖（本机实测：pip 首次因 PyPI 连接重置失败，重试或改用 uv 均成功）
uv pip install --python .venv/bin/python -e '.[dev]'
# 或：.venv/bin/python -m pip install -e '.[dev]'
(cd frontend && corepack pnpm install --frozen-lockfile)   # 实测 5.3s（pnpm 10.18.3）
```

### 1) 秒级快检（边改边跑）

```bash
.venv/bin/python -m ruff check .                 # 实测 All checks passed!，0.16s，退出码 0
export FEISHU_WEBHOOK_URL='' FEISHU_SIGNING_SECRET='' FEISHU_CREDENTIAL_FILE=/tmp/nonexistent-feishu.json ARK_API_KEY=''
.venv/bin/python -m pytest -q tests/test_<相关>.py   # 按改动面挑，例：tests/test_report.py
```

按改动面挑相关测试（不要每次都全量）：
- 规则 / 计算 / 状态机 → `tests/test_<模块>.py`（如 `test_ranking.py`、`test_evidence.py`、`test_report.py`、`test_criteria.py`、`test_training.py`、`test_trades.py`、`test_screener.py`、`test_thesis.py`）。
- HTTP 接口 / 权限 / 账号 → `tests/test_auth.py`、`tests/test_assistant*.py`、`tests/test_*_api.py`、`tests/test_security_headers.py` 等。
- 行情数据源 / 代码表同步 / 数据源体检 → `tests/test_market_sources.py`、`tests/test_universe.py`、`tests/test_datasource_health.py`、`tests/test_akshare_gate.py`。
- 前端改动 → 跑下面的 lint + build；仓库没有前端单测 / E2E 脚本，界面改动还要按 `docs/VERIFY.md` 第 3 节做真实浏览器走查。

### 2) 前端 lint + build（改了 `frontend/` 才跑）

```bash
(cd frontend && corepack pnpm run lint && corepack pnpm run build)
# 实测合计 6.98s，退出码 0；build 约 595ms，有 chunk >500 kB 警告，不阻断
```

### 3) 全量门禁（交付前 / L 级改动，和 docs/VERIFY.md、AGENTS.md、CI 同一套）

```bash
export FEISHU_WEBHOOK_URL='' FEISHU_SIGNING_SECRET='' FEISHU_CREDENTIAL_FILE=/tmp/nonexistent-feishu.json ARK_API_KEY=''
.venv/bin/python -m ruff check .          # 实测退出码 0
.venv/bin/python -m pytest -q             # 实测 1019 passed in 344.30s（5:44），退出码 0
(cd frontend && corepack pnpm run lint && corepack pnpm run build)   # 本次未改前端，未重跑（上次 6.98s，退出码 0）
```

实测耗时与预算：
- 2026-12-27 在本机（A 股 + 港股代码表数据源改造）：ruff 退出码 0、全量 pytest 344.30 秒（1019 条），后端门禁合计约 348 秒（5 分 48 秒），两个退出码全 0；本次未改前端，前端 lint + build 未重跑（上次 `5b289ce` 实测 6.98 秒）。
- 全量 pytest 在 dev-flow 的 L 级上限（15 分钟）内，但超过 M 级 2 分钟上限；按仓库规定，交付前仍要跑一次全量门禁，平时只跑相关测试文件。
- 按 dev-flow，1–15 分钟的全量测试值得建「按改动挑测试」机制；目前仓库只有按模块手动挑 `tests/test_*.py`，尚未建带自检的映射。

### 4) 启动冒烟（改了启动 / 配置 / 接口时）

按 `docs/VERIFY.md` 第 2 节起隔离实例（临时库，关闭调度 / 内核 / 认证，空凭据，端口 8877）：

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
.venv/bin/python app.py > "$VERIFY_DIR/app.log" 2>&1 &
PID=$!
for i in $(seq 1 40); do curl -sf http://127.0.0.1:8877/api/health >/dev/null && break; sleep 0.5; done
curl -s http://127.0.0.1:8877/api/health; echo
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8877/
curl -s http://127.0.0.1:8877/healthz; echo
kill $PID; wait $PID 2>/dev/null; rm -rf "$VERIFY_DIR"
```

2026-12-27 实测：约 2.3 秒就绪；`/api/health` 200 `{"status":"ok",...}`；`/` 200（标题 `stock-person-agent`）；`/healthz` `ok dev`。

## 二、怎么试坏

改动边界至少试两个：空态、异常 / 超大输入、重复点击、开关关掉、中途退出。界面走查细则见 `docs/VERIFY.md` 第 3 节（1440 桌面回归 + 390 / 360 手机必看 + 768 过渡，主要页面点一遍、看 console）。改了行情数据源 / 标的池同步时，另按 `docs/VERIFY.md` 第 2 节在隔离实例里真跑同步与体检，并用一次性脚本 monkeypatch 主源抛错验证 A 股退新浪备源、港股退港交所官方名单或保留旧数据。

### 1) 外网闸门：漏 mock 必须立刻报错

`tests/conftest.py` 把 `socket.connect` 锁到只连本机，连外网立刻抛 `RuntimeError("测试里连了外网：…")`。临时探针（2026-12-27 实测 `1 passed in 0.16s`，跑完即删）：

```bash
cat > tests/_verify_gate_probe.py <<'PY'
import socket

import pytest


def test_external_network_is_blocked() -> None:
    with pytest.raises(RuntimeError, match="测试里连了外网"):
        socket.create_connection(("1.1.1.1", 80), timeout=1)
PY
.venv/bin/python -m pytest -q tests/_verify_gate_probe.py
rm -f tests/_verify_gate_probe.py
```

临时文件必须删除，不能带进 commit（`git status --short` 应为空或只剩本次声明的文件）。

### 2) 空态与开关

- 空库启动（见上）：`/api/health` 200、`/` 200、`/healthz` 200；用新的 `mktemp -d` 才能拿到空库。
- 认证开关：改了认证相关代码时另起一个 `AUTH_ENABLED=true` 的临时实例，确认未登录访问受保护 `/api/*` 返回 401（公开路径只有 `/api/auth/login|logout|me` 与 `/api/datasource/health`），`/healthz` 与登录页仍可访问；不要用真实密码，设一组临时测试账密即可。

### 3) 先红后绿

修 bug / 加规则先写一条改前会红的检查，改后变绿；临时改坏代码验证测试会红之后必须还原，不能带进 commit。

## 三、怎么报

固定四行（再附级别、commit、没跑的项）：

```text
改了什么：<文件:行 + 一句行为>
没改什么 / 顺带发现：<范围外发现只记不改>
怎么验的：<命令 + 退出码 + 通过数 + 耗时；UI 加截图路径/视口>
没验什么 / 风险 / 要人拍板：<逐条>
```

口径要求：
- 写实数，不写「应该没问题」；失败贴错误；没跑就写「没跑」；只做了静态检查要注明。
- 测试一律用临时库（`tmp_path` / `/tmp`），不指向 `data/stock_agent.db`；不连真实外部数据源 / 模型 / 飞书；不打印任何 key / token / 密码。
- 前端改动要报 `pnpm run lint` / `build` 的退出码与真实浏览器走查结果（`docs/VERIFY.md` 第 3 节），不能把 lint/build 通过当成界面已验。
- 门禁全绿才交付：ruff 退出码 0、全量 pytest 退出码 0（当前 1019 passed，约 5 分 44 秒）；改了前端时还要前端 lint/build 退出码 0。
- commit message：常规按 `AGENTS.md` 用 `<type>(<scope>): 摘要`；按 dev-flow 任务单要求级别前缀时用 `S: …` / `M: …` / `L: …`（例外），正文写级别 + 验证命令与通过数。不 push、不部署。

## 2026-12-27 基线未覆盖（别当成已验证）

- 全站 / 手机浏览器 UI 走查与截图（A 股 + 港股代码表改造在真实 Chromium 1440 与 390 看了设置页「行情数据源」卡，临时截图不入库；未做全站走查）。
- 模型与飞书通知真实调用（测试闸门与空环境隔离）；行情数据源只在隔离临时实例做同步 / 体检时真实访问（临时库）。
- 真实部署（未 push、未合并、未上线）。
- 港股新浪接口 `stock_hk_spot_sina` 偶发坏 JSON：隔离实例启动体检日志实测出现 `Expecting value: line 1 column 1 (char 0)`，重试后恢复；代码已覆盖坏 JSON 时退港交所官方名单与保留旧数据路径。
