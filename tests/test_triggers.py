from types import SimpleNamespace

from stock_agent.database import PriceTrigger
from stock_agent.triggers import _distance_pct, _event_fingerprint, _trigger_body


def _sample_trigger() -> PriceTrigger:
    trigger = PriceTrigger(
        security_id=1,
        direction="at_or_below",
        target_price=1350.0,
        note="EPS × PE 下沿",
    )
    trigger.security = SimpleNamespace(name="测试股票", symbol="600519.SH")  # type: ignore[assignment]
    return trigger


def test_distance_pct_below_direction() -> None:
    assert _distance_pct(1500, 1350, "at_or_below") == -10.0
    assert _distance_pct(1500, 1600, "at_or_above") == 6.67


def test_fingerprint_is_stable_and_scoped_to_trigger() -> None:
    trigger = _sample_trigger()
    trigger.id = 1
    first = _event_fingerprint(trigger, 1348.5)
    assert first == _event_fingerprint(trigger, 1348.5)
    assert first != _event_fingerprint(trigger, 1340.0)
    trigger.id = 2
    assert first != _event_fingerprint(trigger, 1348.5)


def test_trigger_body_contains_target_and_note() -> None:
    trigger = _sample_trigger()
    body = _trigger_body(trigger, 1348.5, "20261202160000")
    assert "1348.50" in body
    assert "1350.00" in body
    assert "EPS" in body
