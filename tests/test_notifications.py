from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import triggers
from stock_agent.config import Settings
from stock_agent.database import Base, TriggerEvent


class FakeNotifier:
    configured = True

    def send(self, title, body, url):  # type: ignore[no-untyped-def]
        return True


def test_dispatch_sends_unsent_events_only(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = session_factory()
    pending = TriggerEvent(
        trigger_id=1,
        security_id=1,
        fingerprint="pending",
        observed_price=100,
        target_price=100,
        direction="at_or_below",
        title="到价",
        body="正文",
    )
    sent = TriggerEvent(
        trigger_id=2,
        security_id=1,
        fingerprint="sent",
        observed_price=200,
        target_price=200,
        direction="at_or_above",
        title="已发",
        body="正文",
        sent=True,
    )
    session.add_all([pending, sent])
    session.commit()
    pending_id = pending.id

    monkeypatch.setattr(triggers, "SessionLocal", session_factory)
    monkeypatch.setattr(triggers, "build_notifier", lambda settings: FakeNotifier())
    detail = triggers.dispatch_notifications(Settings(feishu_webhook_url=""))
    assert "发送 1/1" in detail
    session.expire_all()
    assert session.get(TriggerEvent, pending_id).sent is True
