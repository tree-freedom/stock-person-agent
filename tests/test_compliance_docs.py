"""合规文档：隐私说明与第三方许可清单必须存在、可从 README 找到并覆盖直接依赖。"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_privacy_and_notices_are_linked_from_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for name in ("PRIVACY.md", "THIRD_PARTY_NOTICES.md"):
        path = ROOT / name
        assert path.is_file(), f"缺少 {name}"
        assert path.read_text(encoding="utf-8").strip(), f"{name} 为空"
        assert f"]({name})" in readme, f"README.md 没有链接 {name}"
    privacy = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    assert "模型服务" in privacy and "删除" in privacy
    assert "不包含" in privacy


def test_third_party_notices_cover_direct_dependencies():
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8").lower()
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for spec in pyproject["project"]["dependencies"]:
        name = re.split(r"[<>=!~;\[]", spec, maxsplit=1)[0].strip().lower().replace("_", "-")
        assert f"`{name}`" in notices, f"THIRD_PARTY_NOTICES.md 缺少 Python 依赖：{name}"
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    for name in package["dependencies"]:
        assert f"`{name.lower()}`" in notices, f"THIRD_PARTY_NOTICES.md 缺少前端依赖：{name}"


def _frontend_model_presets() -> list[dict[str, str]]:
    source = (ROOT / "frontend" / "src" / "components" / "modelPresets.ts").read_text(
        encoding="utf-8"
    )
    match = re.search(
        r"export const MODEL_PRESETS: ModelPreset\[\] = \[(.*?)\n\]",
        source,
        re.S,
    )
    assert match, "modelPresets.ts 缺少 MODEL_PRESETS"
    entries = re.findall(r"\{\s*(.*?)\s*\},", match.group(1), re.S)
    presets = []
    for entry in entries:
        item = {}
        for field in ("key", "label", "name", "baseUrl", "model"):
            found = re.search(rf"{field}: '([^']*)'", entry)
            item[field] = found.group(1) if found else ""
        presets.append(item)
    return presets


def test_model_provider_guide_matches_frontend_presets():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "### 常见服务商怎么填" in readme
    presets = _frontend_model_presets()
    assert len(presets) == 7, f"预期 7 个服务商预设，实际 {len(presets)}"
    assert presets[0]["label"] == "火山方舟"
    assert presets[-1]["label"] == "自定义"
    for preset in presets:
        assert preset["label"] in readme, f"README 缺少服务商：{preset['label']}"
        if preset["baseUrl"]:
            assert preset["baseUrl"] in readme, f"README 缺少地址：{preset['baseUrl']}"
        if preset["model"]:
            assert preset["model"] in readme, f"README 缺少默认模型：{preset['model']}"
    assert "可留空" in readme
    assert "只回复 OK" in readme


def test_model_profile_docs_synced():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for term in ("模型档案", "按功能选模型", "运行参数"):
        assert term in readme, f"README 缺少说明：{term}"
    privacy = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    for term in ("模型档案", "按功能选模型", "只回复 OK", "删除"):
        assert term in privacy, f"PRIVACY.md 缺少说明：{term}"
    security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    for term in ("模型档案", "最小对话"):
        assert term in security, f"SECURITY.md 缺少说明：{term}"
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for term in ("模型档案", "ARK_MODEL", "按功能"):
        assert term in env_example, f".env.example 缺少说明：{term}"
    design = (ROOT / "DESIGN.md").read_text(encoding="utf-8")
    for term in (
        "还没有可用的模型服务",
        "按功能选模型",
        "运行参数",
        "assistant-fab--settings",
        "常见服务商",
    ):
        assert term in design, f"DESIGN.md 缺少说明：{term}"
