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
