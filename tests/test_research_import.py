"""研究工作台批 6：508001 资料包导入脚本与附件查看接口的回归测试。

覆盖：
- 命令行默认导入到主人账号、--account 指定别的账号；
- 508001 未登记时自动补登记为收费公路 REIT，重复执行不重复登记；
- 4 份文档按标题与顺序进资料库，正文里的链接原样保留；
- 全部附件复制到 <research>/<账号>/<项目>/ 并各建一条资料；
- 15 步、三件要盯的事、笔记模板、【没核到】清单都在；
- 重复执行不产生重复项目/资料/步骤/要盯的事，笔记不覆盖已有内容；
- 别的账号看不到项目、资料，也打不开附件接口（404）；附件接口防路径穿越。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from stock_agent import auth, auth_routes, database, research, research_api, research_import, web
from stock_agent.database import AuthUser, Security, ensure_schema
from stock_agent.reit_registry import registered_reit_security

OWNER_PASSWORD = "owner-pass-123"
MEMBER_PASSWORD = "member-pass-123"


def _make_pack(root):
    pack = root / "沪杭甬REIT-自助研究包"
    pack.mkdir(parents=True)
    (pack / "pack.json").write_text(
        json.dumps(
            {
                "title": "沪杭甬REIT 自助研究包",
                "slug": "huhangyong-reit",
                "date": "2026-12-31",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    step_blocks = []
    for number in range(1, 16):
        extra = ""
        if number == 15:
            extra = "\n**要做的事**\n- 拿 E01 当骨架，自己算一遍。\n"
        step_blocks.append(
            f"""### 第 {number} 步｜第 {number} 步的问题

**要回答的问题**：第 {number} 步要回答的问题是什么？
{extra}
**先看包里**
- 看 F{number:02d} 和图表。
**自己去哪查**
1. 上交所产品页：https://star.sse.com.cn/reits/assortment/prices/detail/product/?code=508001
**查到了怎么记**：填模板表 A。
**做到什么算过关**
- 能指出原文那一行。
"""
        )
    starter = """# 从这里开始：浙商沪杭甬 REIT（508001）自己研究路线图

## 二、怎么用这份路线图

""" + "\n---\n\n".join(step_blocks) + """

---

## 三、接下来要盯的三件事（2027 年起）

### 盯的第一件：2027 年 1–2 月的实际车流与通行费

- **什么时候看**：2027 年 1 月起第一份月度运营数据公告。
- **看什么**：
  ① 通行费收入同比；
  ② 分车型车流量。
- **去哪看**：上交所 508001 产品页公告栏。

### 盯的第二件：政府欠款能不能收回来

- **什么时候看**：2026 年年报（预计 2027 年 3–4 月）。
- **看什么**：应收账款余额是升还是降。
- **怎么判断有事**：账龄继续拉长 → 往坏情形靠。

### 盯的第三件：续期进展

- **什么时候看**：每个季度一次。
- **看什么**：有没有投资人招标公告；有没有扩募公告。
- **去哪看**：浙江省发改委官网、基金公告。

---

## 四、研究笔记模板（照着填）

> 复制到笔记里，每完成一步填一张。

**表 A 基金名片**

| 项目 | 内容 |
|---|---|
| 基金全称 | |

---

## 五、记号与边界

- 本文件不构成买卖建议。
"""
    (pack / "00-从这里开始.md").write_text(starter, encoding="utf-8")
    (pack / "01-已核到的结论与数字.md").write_text(
        "# 已核到的结论与数字（浙商沪杭甬 REIT，508001）\n\n"
        "| 项目 | 数 | 链接 |\n|---|---|---|\n"
        "| 收费权到期 | 2031-12-25 | https://www.zj.gov.cn/example.html |\n",
        encoding="utf-8",
    )
    (pack / "02-还没查到的.md").write_text(
        """# 还没查到的（浙商沪杭甬 REIT，508001）

## 一、研究框架里标为「没做／部分／已查暂无」的 13 项

### 1. 车流量明细（分车型、断面车流量）——「没做」
- **为什么重要**：替代率的差别就在这里。

### 2. 收费标准全貌 ——「部分」
- **为什么重要**：不知道基准费率。

---

## 三、研究框架自己 13 条没核到原文的

| 序号 | 事项 | 影响 |
|---|---|---|
| 1 | Green Street 官方方法原文 | 官网被拦截 |
| 2 | 508001 是否纳入中证 REITs 指数 | 未核到最新成分表 |
""",
        encoding="utf-8",
    )
    (pack / "03-出处清单.md").write_text(
        "# 出处清单（浙商沪杭甬 REIT，508001）\n\n"
        "| 编号 | 名称 | 链接 |\n|---|---|---|\n"
        "| [①] | 上交所 508001 产品页 | "
        "https://star.sse.com.cn/reits/assortment/prices/detail/product/?code=508001 |\n",
        encoding="utf-8",
    )
    material = pack / "材料"
    (material / "图表").mkdir(parents=True)
    (material / "图表" / "chart1_timeline.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"fake-png-bytes" * 10
    )
    (material / "表格.csv").write_text("年度,每份分红\n2025,0.8396\n", encoding="utf-8")
    (material / "说明.md").write_text(
        "# 说明\n\n看这里：https://example.com/notes\n", encoding="utf-8"
    )
    (material / "幻灯片.pptx").write_bytes(b"fake-pptx-bytes" * 8)
    return pack


@pytest.fixture
def import_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'import.db'}",
        connect_args={"check_same_thread": False},
    )
    ensure_schema(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    auth_routes.reset_login_rate_limit()
    with factory() as db:
        db.add_all(
            [
                AuthUser(
                    id=1,
                    username="liwangping",
                    password_hash=auth.hash_password(OWNER_PASSWORD),
                    role="owner",
                    display_name="主人",
                    disabled=False,
                ),
                AuthUser(
                    id=2,
                    username="member",
                    password_hash=auth.hash_password(MEMBER_PASSWORD),
                    role="user",
                    display_name="普通同事",
                    disabled=False,
                ),
            ]
        )
        db.commit()
    pack = _make_pack(tmp_path / "source")
    research_dir = tmp_path / "data" / "research"
    monkeypatch.setattr(
        research_api,
        "get_settings",
        lambda: SimpleNamespace(document_dir=tmp_path / "data" / "documents"),
    )
    yield SimpleNamespace(
        engine=engine,
        factory=factory,
        pack=pack,
        research_dir=research_dir,
        tmp_path=tmp_path,
    )
    engine.dispose()


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


def _owner_client() -> TestClient:
    client = _client()
    _login(client, "liwangping", OWNER_PASSWORD)
    return client


def _member_client() -> TestClient:
    client = _client()
    _login(client, "member", MEMBER_PASSWORD)
    return client


def test_cli_imports_pack_into_owner_and_is_idempotent(import_env, capsys):
    result = research_import.import_pack(
        import_env.pack, research_dir=import_env.research_dir
    )
    assert result["ok"] is True
    assert result["account"] == "liwangping"
    assert result["project_created"] is True
    assert result["reit_registered_now"] is True
    assert result["docs"] == {
        "total": 4,
        "created": 4,
        "updated": 0,
        "skipped": 0,
        "titles": ["00-从这里开始", "01-已核到的结论与数字", "02-还没查到的", "03-出处清单"],
    }
    assert result["attachments"]["total"] == 4
    assert result["attachments"]["created"] == 4
    assert result["attachments"]["files_copied"] == 4
    assert result["steps"] == {"total": 15, "created": 15, "skipped": 0}
    assert result["watch_items"] == {"total": 3, "created": 3, "skipped": 0}
    assert result["note"] == "created"
    assert result["missing_note_lines"] == 4

    # 508001 已登记为收费公路 REIT（Security + SecurityUniverse 都标 REIT）
    with import_env.factory() as db:
        security = db.scalar(select(Security).where(Security.code == "508001"))
        assert security is not None
        assert security.industry == "REIT"
        assert registered_reit_security(db, security)

    # 附件复制到 data/research/<账号>/508001/材料/...
    project_dir = import_env.research_dir / "liwangping" / "508001"
    for rel in (
        "材料/图表/chart1_timeline.png",
        "材料/表格.csv",
        "材料/说明.md",
        "材料/幻灯片.pptx",
    ):
        copied = project_dir / rel
        assert copied.is_file(), rel
        assert copied.read_bytes() == (import_env.pack / rel).read_bytes()

    client = _owner_client()
    projects = client.get("/api/research/projects").json()
    assert projects["total"] == 1
    project = projects["items"][0]
    project_id = project["id"]
    assert project["created_from"] == "import"
    assert project["counts"]["steps_total"] == 15
    assert project["counts"]["materials"] == 8
    assert project["counts"]["watch_items"] == 3

    materials = client.get(f"/api/research/projects/{project_id}/materials").json()["items"]
    assert [m["title"] for m in materials[:4]] == [
        "00-从这里开始",
        "01-已核到的结论与数字",
        "02-还没查到的",
        "03-出处清单",
    ]
    assert {m["title"] for m in materials[4:]} == {
        "材料/图表/chart1_timeline.png",
        "材料/表格.csv",
        "材料/说明.md",
        "材料/幻灯片.pptx",
    }
    doc = client.get(f"/api/research/materials/{materials[0]['id']}").json()
    assert "https://star.sse.com.cn" in doc["content"]
    source_doc = client.get(f"/api/research/materials/{materials[3]['id']}").json()
    assert "https://star.sse.com.cn" in source_doc["content"]

    steps = client.get(f"/api/research/projects/{project_id}/steps").json()["items"]
    assert [s["position"] for s in steps] == list(range(15))
    assert steps[0]["question"].startswith("第 1 步的问题：第 1 步要回答的问题")
    assert "要做：" in steps[14]["material_hint"]
    assert "查到了怎么记" in steps[14]["pass_criteria"]
    assert "---" not in steps[14]["pass_criteria"]
    watch = client.get(f"/api/research/projects/{project_id}/watch-items").json()["items"]
    assert len(watch) == 3
    assert all(len(item["content"]) <= 500 for item in watch)
    assert watch[0]["content"].startswith("盯的第一件：")
    note = client.get(f"/api/research/projects/{project_id}/note").json()
    assert note["content"].startswith("> 复制到笔记里")
    assert "**表 A 基金名片**" in note["content"]
    missing_lines = project["missing_note"].splitlines()
    assert len(missing_lines) == 4
    assert all(line.startswith("- 【没核到】") for line in missing_lines)

    # 重复执行：不产生重复项目/资料/步骤/要盯的事，笔记不覆盖
    second = research_import.import_pack(
        import_env.pack, research_dir=import_env.research_dir
    )
    assert second["project_created"] is False
    assert second["reit_registered_now"] is False
    assert second["docs"]["created"] == 0
    assert second["docs"]["updated"] == 0
    assert second["docs"]["skipped"] == 4
    assert second["attachments"]["created"] == 0
    assert second["attachments"]["updated"] == 0
    assert second["attachments"]["skipped"] == 4
    assert second["attachments"]["files_copied"] == 0
    assert second["attachments"]["files_skipped"] == 4
    assert second["steps"] == {"total": 15, "created": 0, "skipped": 15}
    assert second["watch_items"] == {"total": 3, "created": 0, "skipped": 3}
    assert second["note"] == "skipped"
    assert client.get("/api/research/projects").json()["total"] == 1
    assert client.get(f"/api/research/projects/{project_id}/materials").json()["total"] == 8
    assert client.get(f"/api/research/projects/{project_id}/steps").json()["total"] == 15
    assert client.get(f"/api/research/projects/{project_id}/watch-items").json()["total"] == 3
    assert client.get(f"/api/research/projects/{project_id}/note").json()["content"].startswith(
        "> 复制到笔记里"
    )

    # 命令行入口 --json 重复执行也不重复（输出摘要）
    exit_code = research_import.main([str(import_env.pack), "--json"])
    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["ok"] is True
    assert printed["account"] == "liwangping"
    assert printed["project_created"] is False
    assert printed["docs"]["skipped"] == 4


def test_account_option_isolation_and_attachment_endpoints(import_env):
    # 先导入到普通账号 member
    result = research_import.import_pack(
        import_env.pack, account="member", research_dir=import_env.research_dir
    )
    assert result["account"] == "member"
    assert result["project_id"] > 0
    project_id = result["project_id"]

    owner = _owner_client()
    member = _member_client()
    # 别的账号看不到这个项目，也打不开它的资料和附件
    assert owner.get("/api/research/projects").json()["total"] == 0
    assert owner.get(f"/api/research/projects/{project_id}").status_code == 404
    member_materials = member.get(
        f"/api/research/projects/{project_id}/materials"
    ).json()["items"]
    image = next(m for m in member_materials if m["title"].endswith("chart1_timeline.png"))
    md = next(m for m in member_materials if m["title"].endswith("说明.md"))
    pptx = next(m for m in member_materials if m["title"].endswith("幻灯片.pptx"))
    doc = next(m for m in member_materials if m["title"] == "00-从这里开始")
    assert owner.get(f"/api/research/materials/{image['id']}").status_code == 404
    assert owner.get(f"/api/research/materials/{image['id']}/file").status_code == 404

    # 本账号：文档正文和链接能读，图片/文本/下载接口都能拿到
    detail = member.get(f"/api/research/materials/{doc['id']}").json()
    assert "https://star.sse.com.cn" in detail["content"]
    image_response = member.get(f"/api/research/materials/{image['id']}/file")
    assert image_response.status_code == 200
    assert image_response.headers["content-type"].startswith("image/png")
    assert "inline" in image_response.headers.get("content-disposition", "")
    expected_image = (import_env.pack / "材料/图表/chart1_timeline.png").read_bytes()
    assert image_response.content == expected_image
    md_response = member.get(f"/api/research/materials/{md['id']}/file")
    assert md_response.status_code == 200
    assert "https://example.com/notes" in md_response.text
    download = member.get(f"/api/research/materials/{pptx['id']}/file?download=1")
    assert download.status_code == 200
    assert "attachment" in download.headers.get("content-disposition", "")
    assert download.content == (import_env.pack / "材料/幻灯片.pptx").read_bytes()

    # 写入时：file_path 改成 ..、绝对路径或指向别人目录一律 422 且不入库
    original_path = member.get(f"/api/research/materials/{md['id']}").json()["file_path"]
    for bad_path in (
        "../../etc/passwd",
        "/etc/passwd",
        "../liwangping/508001/材料/表格.csv",
        "liwangping/508001/材料/表格.csv",
    ):
        updated = member.put(
            f"/api/research/materials/{md['id']}", json={"file_path": bad_path}
        )
        assert updated.status_code == 422, (bad_path, updated.text)
        assert (
            member.get(f"/api/research/materials/{md['id']}").json()["file_path"]
            == original_path
        )
    assert member.get(f"/api/research/materials/{md['id']}/file").status_code == 200


def test_file_access_is_confined_to_current_account_and_project(import_env):
    result = research_import.import_pack(
        import_env.pack, research_dir=import_env.research_dir
    )
    owner = _owner_client()
    member = _member_client()
    owner_project_id = result["project_id"]
    security_id = result["security_id"]
    owner_materials = owner.get(
        f"/api/research/projects/{owner_project_id}/materials"
    ).json()["items"]
    owner_attachments = [m for m in owner_materials if m["title"].startswith("材料/")]
    assert len(owner_attachments) == 4
    owner_md = next(m for m in owner_materials if m["title"].endswith("说明.md"))

    # 主人读自己的附件仍正常：4 个附件全部 200 且内容一致；白名单内联、PPTX 默认下载
    inline_count = 0
    for item in owner_attachments:
        response = owner.get(f"/api/research/materials/{item['id']}/file")
        assert response.status_code == 200, item["title"]
        relative = item["title"]
        assert response.content == (import_env.pack / relative).read_bytes()
        disposition = response.headers.get("content-disposition", "")
        if item["title"].endswith(".pptx"):
            assert "attachment" in disposition
        else:
            assert "inline" in disposition
            inline_count += 1
    assert inline_count == 3

    # 普通账号 member 自己建一个项目
    created_project = member.post(
        "/api/research/projects", json={"security_id": security_id}
    )
    assert created_project.status_code == 201, created_project.text
    member_project_id = created_project.json()["id"]
    assert member.get("/api/research/projects").json()["total"] == 1

    # 写入校验：POST 指向主人目录 / 其他项目 / 越界 / 空字节一律 422 且不入库
    bad_writes = (
        "liwangping/508001/材料/REIT-研究框架.md",
        "liwangping/508001/材料/表格.csv",
        "../liwangping/508001/材料/REIT-研究框架.md",
        "/etc/passwd",
        "member/508001/\x00.csv",
        "member/other-project/材料/x.csv",
        "member/508001",
    )
    for bad_path in bad_writes:
        denied = member.post(
            f"/api/research/projects/{member_project_id}/materials",
            json={"category": "upload", "title": "越权资料", "file_path": bad_path},
        )
        assert denied.status_code == 422, (bad_path, denied.text)
    assert (
        member.get(f"/api/research/projects/{member_project_id}/materials").json()["total"]
        == 0
    )

    # 合法写入：member 自己目录下的相对路径能入库（含项目内嵌套目录）
    valid = member.post(
        f"/api/research/projects/{member_project_id}/materials",
        json={
            "category": "upload",
            "title": "自己的资料",
            "file_path": "member/508001/材料/自己的.md",
        },
    )
    assert valid.status_code == 201, valid.text
    assert valid.json()["file_path"] == "member/508001/材料/自己的.md"
    same = member.put(
        f"/api/research/materials/{valid.json()['id']}",
        json={"file_path": "member/508001/材料/自己的.md"},
    )
    assert same.status_code == 200, same.text

    # 历史遗留 / 绕过接口写入的越权 file_path：经作用域会话直接入库，读取必须 404
    legacy_paths = (
        "liwangping/508001/材料/REIT-研究框架.md",
        "../liwangping/508001/材料/REIT-研究框架.md",
        "/etc/passwd",
        "member/508001/\x00.csv",
        "member/508001/材料/../../liwangping/508001/材料/REIT-研究框架.md",
    )
    with import_env.factory() as db:
        database.bind_user_scope(db, 2)
        for index, bad_path in enumerate(legacy_paths):
            row = research.create_material(
                db,
                member_project_id,
                category="upload",
                title=f"历史越权 {index}",
                file_path=bad_path,
            )
            assert row["file_path"] == bad_path  # 服务层确实把历史坏值存进来了
            response = member.get(f"/api/research/materials/{row['id']}/file")
            assert response.status_code == 404, bad_path
            download = member.get(
                f"/api/research/materials/{row['id']}/file?download=1"
            )
            assert download.status_code == 404, bad_path

    # 符号链接逃逸：member 自己目录前缀合法，但链接指向主人目录，读取同样 404
    member_project_dir = import_env.research_dir / "member" / "508001" / "材料"
    member_project_dir.mkdir(parents=True, exist_ok=True)
    owner_target = (
        import_env.research_dir / "liwangping" / "508001" / "材料" / "表格.csv"
    )
    link_path = member_project_dir / "escape.csv"
    link_path.symlink_to(owner_target)
    with import_env.factory() as db:
        database.bind_user_scope(db, 2)
        escaped = research.create_material(
            db,
            member_project_id,
            category="upload",
            title="符号链接逃逸",
            file_path="member/508001/材料/escape.csv",
        )
    assert member.get(f"/api/research/materials/{escaped['id']}/file").status_code == 404
    # 写入时也会识别已存在的符号链接逃逸
    rewrite = member.put(
        f"/api/research/materials/{valid.json()['id']}",
        json={"file_path": "member/508001/材料/escape.csv"},
    )
    assert rewrite.status_code == 422, rewrite.text

    # 内联白名单：视频 / SRT 内联；HTML 默认按附件下载，不会被同源渲染
    (member_project_dir / "clip.mp4").write_bytes(b"fake-mp4-bytes")
    (member_project_dir / "subs.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8"
    )
    (member_project_dir / "page.html").write_text(
        "<script>alert(1)</script>", encoding="utf-8"
    )
    for filename, expect_inline, expect_type in (
        ("clip.mp4", True, "video/"),
        ("subs.srt", True, "text/"),
        ("page.html", False, "text/html"),
    ):
        row = member.post(
            f"/api/research/projects/{member_project_id}/materials",
            json={
                "category": "upload",
                "title": filename,
                "file_path": f"member/508001/材料/{filename}",
            },
        )
        assert row.status_code == 201, row.text
        got = member.get(f"/api/research/materials/{row.json()['id']}/file")
        assert got.status_code == 200, filename
        disposition = got.headers.get("content-disposition", "")
        assert got.headers["content-type"].startswith(expect_type)
        if expect_inline:
            assert "inline" in disposition
            assert got.headers.get("content-security-policy") == "sandbox"
            assert got.headers.get("x-content-type-options") == "nosniff"
        else:
            assert "attachment" in disposition
            assert "inline" not in disposition

    # 主人自己的文档和附件没有受影响
    assert owner.get(f"/api/research/materials/{owner_md['id']}/file").status_code == 200


def test_cli_default_owner_and_unknown_account_error(import_env, capsys, monkeypatch):
    monkeypatch.setenv("RESEARCH_DIR", str(import_env.research_dir))
    exit_code = research_import.main([str(import_env.pack), "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["account"] == "liwangping"
    assert payload["project_created"] is True
    missing = research_import.main(
        [str(import_env.pack), "--account", "nobody", "--json"]
    )
    assert missing == 1
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert "目标账号不存在" in payload["error"]
