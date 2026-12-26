"""飞书通知里的详情链接必须是手机上能打开的公网地址。

这条链路出过事故：线上 APP_BASE_URL 写的是 http://127.0.0.1:8766，
通知照发不误，标题和正文都正常，只有链接是死链——手机上点开只会
连到自己。所以这里把"链接可点"当成硬约束来测，而不是靠人记得改配置。
"""

from __future__ import annotations

from pathlib import Path

from stock_agent import triggers
from stock_agent.config import Settings
from stock_agent.database import Base, TriggerEvent

COMPOSE_PATH = Path(__file__).resolve().parent.parent / "deploy" / "docker-compose.yml"


class RecordingNotifier:
    configured = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []

    def send(self, title: str, body: str, link: str | None = None) -> bool:
        self.sent.append((title, body, link))
        return True


def _dispatch_link(app_base_url: str, monkeypatch) -> str:
    """跑一次通知分发，返回它实际发出去的链接。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = session_factory()
    session.add(
        TriggerEvent(
            trigger_id=1,
            security_id=7,
            fingerprint="pending",
            observed_price=100.0,
            target_price=100.0,
            direction="at_or_below",
            title="到价",
            body="正文",
        )
    )
    session.commit()
    session.close()

    notifier = RecordingNotifier()
    monkeypatch.setattr(triggers, "SessionLocal", session_factory)
    monkeypatch.setattr(triggers, "build_notifier", lambda settings: notifier)
    triggers.dispatch_notifications(Settings(app_base_url=app_base_url))

    assert notifier.sent, "通知没发出去，测试没测到东西"
    return notifier.sent[0][2] or ""


def test_notification_link_is_a_public_address(monkeypatch) -> None:
    link = _dispatch_link("https://example.com/stock-agent", monkeypatch)

    assert link.startswith("https://example.com/stock-agent/")
    assert "127.0.0.1" not in link
    assert "localhost" not in link


def test_notification_link_points_at_a_security_page(monkeypatch) -> None:
    link = _dispatch_link("https://example.com/stock-agent", monkeypatch)

    assert link == "https://example.com/stock-agent/security/7"


def test_deployed_compose_does_not_point_links_at_loopback() -> None:
    """部署用的 compose 里 APP_BASE_URL 必须是公网地址。

    故意不引 PyYAML：它只是本机的传递依赖，不在 pyproject 里，
    为了读一个键而加一个依赖不划算。这里按行找那个键就够了。
    """
    lines = COMPOSE_PATH.read_text(encoding="utf-8").splitlines()
    values = [line.split(":", 1)[1].strip() for line in lines if "APP_BASE_URL:" in line]

    assert len(values) == 1, f"APP_BASE_URL 应当只出现一次，实际 {len(values)} 次"
    base_url = values[0]
    assert base_url.startswith("https://")
    assert "127.0.0.1" not in base_url
    assert "localhost" not in base_url
