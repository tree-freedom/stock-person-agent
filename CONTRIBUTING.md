# 参与贡献

欢迎提交 issue 和 pull request。这个项目是个人研究工具，范围聚焦在 A 股 / 港股公开信息的整理、证据引用与研究流程，不提供投资建议、不下单。

## 开发环境

- Python 3.11+（CI 使用 3.12）
- Node.js 20+、pnpm（通过 `corepack enable` 启用，版本见 `frontend/package.json` 的 `packageManager`）
- 项目根目录下的 `DESIGN.md` 是页面与样式的真源；改 UI 前先读相关章节。

## 本地运行与测试

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
cd frontend && corepack pnpm install && corepack pnpm run build && cd ..
python app.py
```

提交前的检查（与 CI 一致）：

```bash
ruff check .
pytest -q
cd frontend && pnpm run lint && pnpm run build
```

只改一小块时可以只跑相关测试文件；测试默认拦截外网访问，新增外部调用请写 mock。

## 约定

- 不要提交 `.env`、`data/`、真实密钥、token、cookie 或生产数据库内容；示例配置写进 `.env.example`。
- 不提交个人数据、内网地址或本地绝对路径。
- 不做买卖建议相关功能；不改评分口径、阈值和权重，除非 issue 里明确讨论过。
- 前端只用现有设计 token（`frontend/src/styles.css` 的 `:root` 变量），不引入第二套组件库 / 图表库。
- 依赖变更请同步更新 `THIRD_PARTY_NOTICES.md`，并确认许可证与 MIT 兼容（不接受 GPL / AGPL 运行时依赖）。

## 提交 Pull Request

- 说明改了什么、没改什么、怎么验证的、没验证什么。
- 一个 PR 聚焦一件事；附带相关测试或说明为什么不需要。
- 安全问题不要开公开 issue，请按 [SECURITY.md](SECURITY.md) 私密报告。
