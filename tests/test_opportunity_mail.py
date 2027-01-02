"""机会邮件（第 3 批底座）回归：账本、预算闸门、通道、去重、开关、模板与每小时骨架。

覆盖任务点名的边界：
- range_usage 新表按天按层累加调用次数与 token（输入/输出/合计）、查询、账号隔离、参数校验；
- 预算闸门先算再调：单位 Agent 燃料值/天（默认 14285 = 200 档 100,000/月 ÷7 取整，
  不是 token），0 = 未配置 / 超限都降级并写日志与 opportunity_mail_runs 留痕；
- 开关默认关闭（最安全），关闭时每小时检查安静不动作、不发信；开启持久化到 user_settings；
- 去重：同一只股票 30 天内同一规则只发一次；主人点过「不用了」（todo_feedback /
  preference_notes 仍生效）不再发；每封最多 10 条、下一轮继续发剩余；
- 邮件正文含标的、命中类别与关键数字、依据出处、已知风险、APP_BASE_URL 个股页链接与
  「不构成投资建议」；测试邮件明确标注【测试】，不占 30 天去重与预算；
- 通道复用 alert-mail 的 SMTP 配置：默认值、脱敏、不打印密钥，发送走 mock SMTP；
- 接口边界：开关 / 状态 / 测试邮件仅主人（401 / 403），用量查询参数校验。
"""

from __future__ import annotations

import json
import smtplib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import (
    auth,
    auth_routes,
    database,
    mail_channel,
    opportunity_mail,
    range_usage,
    web,
)
from stock_agent.config import Settings
from stock_agent.database import (
    AuthUser,
    Base,
    DailyScreenHit,
    OpportunityMailItem,
    OpportunityMailRun,
    PreferenceNote,
    RangeUsage,
    Security,
    SecurityUniverse,
    TodoFeedback,
    UserSetting,
    bind_user_scope,
    personal_table_names,
    user_scoped_session,
)

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_smtp_env(monkeypatch):
    for key in mail_channel.SMTP_KEYS:
        monkeypatch.delenv(key, raising=False)


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _settings(tmp_path, **overrides) -> Settings:
    base_dir = tmp_path if isinstance(tmp_path, Path) else Path("/tmp/stock-agent-opp-test")
    base = replace(
        Settings(),
        alert_mail_env_file=base_dir / "alert-mail.env",
        opportunity_daily_fuel_budget=14285,
        app_base_url="https://example.test/stock-agent",
        opportunity_watchlist_file=base_dir / "opportunity_watchlist.json",
    )
    return replace(base, **overrides)


def _security(
    db,
    *,
    market: str = "A",
    code: str = "000001",
    name: str = "示例股",
    industry: str = "制造业",
) -> Security:
    row = Security(
        market=market,
        code=code,
        symbol=f"{code}.{market}",
        name=name,
        industry=industry,
        sector_template="general",
    )
    db.add(row)
    db.commit()
    return row


def _hit(
    db,
    *,
    market: str = "A",
    code: str = "000001",
    name: str = "示例股",
    rule: str = "dividend",
    scan_date: str = "2027-01-01",
    rank: int = 1,
    snapshot: dict | None = None,
    notes: list | None = None,
) -> DailyScreenHit:
    values = {
        "pe_ttm": 10.0,
        "dividend_yield_pct": 4.5,
        "price": 20.0,
    }
    if snapshot is not None:
        values = snapshot
    row = DailyScreenHit(
        scan_date=scan_date,
        rule=rule,
        market=market,
        code=code,
        name=name,
        industry="制造业",
        rank=rank,
        snapshot_json=json.dumps(values, ensure_ascii=False),
        notes_json=json.dumps(notes or [], ensure_ascii=False),
    )
    db.add(row)
    db.commit()
    return row


def _fake_sender(sent: list[tuple[str, str]]):
    def send(subject: str, body: str):
        sent.append((subject, body))
        return mail_channel.MailResult(True, "邮件已提交 SMTP", "smtp=250 OK")

    return send


def _composer(items: list[dict]):
    def compose(_db, candidates, _settings, _now):
        return [dict(item) for item in items or candidates]

    return compose


# ---------------------------------------------------------------- 表与账本


def test_new_personal_tables_are_registered_and_scoped():
    expected = {
        "range_usage",
        "opportunity_mail_items",
        "opportunity_mail_runs",
        "opportunity_model_cache",
        "opportunity_watch_events",
    }
    assert expected <= personal_table_names()
    for name in expected:
        table = Base.metadata.tables[name]
        assert "user_id" in table.columns
        unique_constraints = [
            [col.name for col in constraint.columns]
            for constraint in table.constraints
            if constraint.__class__.__name__ == "UniqueConstraint"
        ]
        for columns in unique_constraints:
            assert "user_id" in columns
    usage_uniques = [
        [col.name for col in constraint.columns]
        for constraint in RangeUsage.__table__.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    ]
    assert ["user_id", "usage_date", "layer"] in usage_uniques


def test_record_usage_accumulates_calls_and_tokens_by_day_and_layer():
    factory = _factory()
    settings = _settings(SimpleNamespace())
    with factory() as db:
        first = range_usage.record_usage(
            db,
            "L1",
            calls=1,
            settings=settings,
            now=datetime(2027, 1, 1, 16, 30, tzinfo=UTC),
        )
        assert first["usage_date"] == "2027-01-02"  # 北京时间已是 1 月 2 日
        assert first["calls"] == 1
        assert first["total_tokens"] == 0

        second = range_usage.record_usage(
            db,
            "L1",
            calls=1,
            input_tokens=100,
            output_tokens=50,
            fuel_units=40,
            usage_date="2027-01-02",
            settings=settings,
        )
        assert second["calls"] == 2
        assert second["input_tokens"] == 100
        assert second["output_tokens"] == 50
        assert second["total_tokens"] == 150
        assert second["fuel_units"] == 40

        third = range_usage.record_usage(
            db,
            "L3",
            calls=2,
            input_tokens=20,
            output_tokens=10,
            total_tokens=30,
            fuel_units=15,
            usage_date="2027-01-02",
            settings=settings,
        )
        assert third["calls"] == 2
        assert third["total_tokens"] == 30
        assert third["fuel_units"] == 15

        range_usage.record_usage(
            db,
            "valuation",
            calls=1,
            input_tokens=7,
            output_tokens=3,
            fuel_units=5,
            usage_date="2027-01-03",
            settings=settings,
        )

        rows = range_usage.query_usage(db, settings=settings)
        assert [row["layer"] for row in rows] == ["L1", "L3", "valuation"]
        assert range_usage.query_usage(db, layer="L3", settings=settings)[0]["calls"] == 2
        assert (
            range_usage.query_usage(
                db,
                start_date="2027-01-03",
                end_date="2027-01-03",
                settings=settings,
            )[0]["layer"]
            == "valuation"
        )

        summary = range_usage.usage_summary(db, month="2027-01", settings=settings)
        assert summary["month"] == "2027-01"
        assert summary["calls"] == 5
        assert summary["input_tokens"] == 127
        assert summary["output_tokens"] == 63
        assert summary["total_tokens"] == 190
        assert summary["layers"]["L1"]["total_tokens"] == 150
        assert summary["layers"]["L3"]["total_tokens"] == 30
        assert summary["fuel_units"] == 60
        assert summary["layers"]["L1"]["fuel_units"] == 40
        assert summary["layers"]["L3"]["fuel_units"] == 15
        assert summary["layers"]["valuation"]["fuel_units"] == 5
        assert range_usage.month_totals(db, "2027-01", settings=settings) == 190
        february = range_usage.usage_summary(db, month="2027-02", settings=settings)
        assert february["total_tokens"] == 0
        assert february["fuel_units"] == 0


def test_record_usage_and_query_validate_arguments():
    factory = _factory()
    settings = _settings(SimpleNamespace())
    with factory() as db:
        with pytest.raises(ValueError, match="未知的用量层"):
            range_usage.record_usage(db, "L9", settings=settings)
        with pytest.raises(ValueError, match="不能小于 0"):
            range_usage.record_usage(db, "L1", calls=-1, settings=settings)
        with pytest.raises(ValueError, match="不能小于 0"):
            range_usage.record_usage(db, "L1", input_tokens=-5, settings=settings)
        with pytest.raises(ValueError, match="total_tokens"):
            range_usage.record_usage(
                db, "L1", input_tokens=10, output_tokens=5, total_tokens=12, settings=settings
            )
        with pytest.raises(ValueError, match="不能小于 0"):
            range_usage.record_usage(db, "L1", fuel_units=-1, settings=settings)
        with pytest.raises(ValueError, match="日期格式"):
            range_usage.record_usage(db, "L1", usage_date="2027/01/01", settings=settings)
        with pytest.raises(ValueError, match="月份格式"):
            range_usage.usage_summary(db, month="2027-1", settings=settings)
        with pytest.raises(ValueError, match="未知的用量层"):
            range_usage.query_usage(db, layer="bad", settings=settings)


def test_usage_is_isolated_between_users(monkeypatch):
    factory = _factory()
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    settings = _settings(SimpleNamespace())
    with factory() as db:
        db.add_all(
            [
                AuthUser(id=1, username="owner", password_hash="x", role="owner"),
                AuthUser(id=2, username="member", password_hash="x", role="user"),
            ]
        )
        db.commit()
    with user_scoped_session(1) as db:
        range_usage.record_usage(
            db, "L1", calls=1, input_tokens=11, output_tokens=1, settings=settings
        )
    with user_scoped_session(2) as db:
        range_usage.record_usage(
            db, "L1", calls=1, input_tokens=22, output_tokens=2, settings=settings
        )
        rows = range_usage.query_usage(db, settings=settings)
        assert [(row["input_tokens"], row["total_tokens"]) for row in rows] == [(22, 24)]
    with user_scoped_session(1) as db:
        rows = range_usage.query_usage(db, settings=settings)
        assert [(row["input_tokens"], row["total_tokens"]) for row in rows] == [(11, 12)]
        month = range_usage.current_month(settings)
        summary = range_usage.usage_summary(db, month=month, settings=settings)
        assert summary["total_tokens"] == 12
    with factory() as db:
        with pytest.raises(database.MissingUserScope):
            range_usage.query_usage(db, settings=settings)


# ---------------------------------------------------------------- 预算闸门


def test_fuel_budget_defaults_to_200_tier_divided_by_7():
    """200 档 Medium = 100,000 Agent 燃料值/月，÷7 向下取整 14285/天（不是 token）。"""
    assert range_usage.MONTHLY_REFERENCE_FUEL == 100000
    assert range_usage.DEFAULT_DAILY_FUEL_BUDGET == 14285
    assert range_usage.FUEL_UNIT == "Agent 燃料值"
    assert range_usage.BUDGET_ENV_NAME == "OPPORTUNITY_DAILY_FUEL_BUDGET"
    assert Settings().opportunity_daily_fuel_budget == 14285
    factory = _factory()
    with factory() as db:
        status = range_usage.budget_status(db, _settings(SimpleNamespace()), now=NOW)
        assert status["configured"] is True
        assert status["status"] == "ok"
        assert status["daily_fuel_budget"] == 14285
        assert status["used_fuel"] == 0
        assert status["remaining_fuel"] == 14285
        assert status["day"] == "2027-01-02"
        assert status["unit"] == "Agent 燃料值"
        assert status["monthly_reference_fuel"] == 100000
        assert status["env_name"] == "OPPORTUNITY_DAILY_FUEL_BUDGET"
        assert "Agent 燃料值" in status["message"] and "不是 token" in status["message"]
        decision = range_usage.check_budget(db, _settings(SimpleNamespace()), now=NOW)
        assert decision.allowed is True
        assert decision.status == "ok"
        assert decision.daily_fuel_budget == 14285


def test_fuel_budget_unconfigured_and_decision_math():
    factory = _factory()
    settings = _settings(SimpleNamespace())
    with factory() as db:
        unconfigured = replace(settings, opportunity_daily_fuel_budget=0)
        status = range_usage.budget_status(db, unconfigured, now=NOW)
        assert status["configured"] is False
        assert status["status"] == "unconfigured"
        assert "OPPORTUNITY_DAILY_FUEL_BUDGET" in status["message"]
        assert "Agent 燃料值" in status["message"] and "不是 token" in status["message"]
        decision = range_usage.check_budget(db, unconfigured, now=NOW)
        assert decision.allowed is False
        assert decision.status == "unconfigured"
        assert "只出 L1 规则筛结果" in decision.reason

        configured = replace(settings, opportunity_daily_fuel_budget=100)
        range_usage.record_usage(
            db, "L3", calls=2, input_tokens=70, output_tokens=20, fuel_units=90,
            usage_date="2027-01-02", settings=configured,
        )
        ok = range_usage.check_budget(db, configured, estimated_fuel=10, now=NOW)
        assert ok.allowed is True
        assert ok.remaining_fuel == 10
        assert ok.used_fuel == 90
        assert ok.as_dict()["unit"] == "Agent 燃料值"
        assert "预算内" in ok.reason and "Agent 燃料值" in ok.reason

        over = range_usage.check_budget(db, configured, estimated_fuel=11, now=NOW)
        assert over.allowed is False
        assert over.status == "exceeded"
        assert "预算不足" in over.reason and "不是 token" in over.reason

        range_usage.record_usage(
            db, "L4", calls=1, input_tokens=5, output_tokens=5, fuel_units=10,
            usage_date="2027-01-02", settings=configured,
        )
        exhausted = range_usage.check_budget(db, configured, now=NOW)
        assert exhausted.allowed is False
        status = range_usage.budget_status(db, configured, now=NOW)
        assert status["status"] == "exceeded"
        assert status["used_fuel"] == 100
        assert status["remaining_fuel"] == 0
        # 账本仍按天按层记 token（燃料值与 token 分开记）
        assert status["used_tokens"] == 100
        # 前一天（2027-01-01）的燃料值不计入今天
        range_usage.record_usage(
            db, "L3", calls=1, input_tokens=1, output_tokens=1, fuel_units=999,
            usage_date="2027-01-01", settings=configured,
        )
        still = range_usage.budget_status(db, configured, now=NOW)
        assert still["used_fuel"] == 100
        assert still["used_tokens"] == 100


def test_enforce_budget_logs_degrade_trace(caplog):
    factory = _factory()
    settings = replace(
        _settings(SimpleNamespace()), opportunity_daily_fuel_budget=0
    )
    with factory() as db, caplog.at_level("WARNING"):
        decision = range_usage.enforce_budget(
            db, settings, layer="L3", estimated_fuel=100, now=NOW
        )
    assert decision.allowed is False
    assert any("预算闸门降级" in record.message for record in caplog.records)
    assert any(
        "OPPORTUNITY_DAILY_FUEL_BUDGET" in record.message
        and "Agent 燃料值" in record.message
        for record in caplog.records
    )


# ---------------------------------------------------------------- 邮件通道


def test_mail_channel_reads_alert_mail_env_and_masks_secrets(tmp_path):
    env_file = tmp_path / "alert-mail.env"
    secret = "super-secret-auth-code"
    env_file.write_text(
        "# alert-mail config\n"
        "SMTP_USER=sender@qq.com\n"
        f"SMTP_PASS={secret}\n"
        "SMTP_TO=receiver@qq.com\n"
        "SMTP_HOST=smtp.qq.com\n"
        "SMTP_PORT=465\n"
        "AI_API_KEY=not-for-mail\n",
        encoding="utf-8",
    )
    settings = _settings(tmp_path, alert_mail_env_file=env_file)
    config = mail_channel.load_smtp_config(settings)
    assert config.configured is True
    assert config.host == "smtp.qq.com"
    assert config.port == 465
    assert config.user == "sender@qq.com"
    assert config.to == "receiver@qq.com"
    assert config.source == "alert-mail"
    assert secret not in repr(config)

    status = mail_channel.configured_status(settings)
    assert status["configured"] is True
    assert status["to_masked"] == "r***@qq.com"
    assert status["source"] == "alert-mail"
    assert status["env_file_exists"] is True
    assert secret not in json.dumps(status, ensure_ascii=False)
    assert "receiver@qq.com" not in json.dumps(status, ensure_ascii=False)

    # SMTP_TO 未设时缺省=发件邮箱自己
    fallback = tmp_path / "no-to.env"
    fallback.write_text("SMTP_USER=only@qq.com\nSMTP_PASS=x\n", encoding="utf-8")
    cfg = mail_channel.load_smtp_config(
        _settings(tmp_path, alert_mail_env_file=fallback)
    )
    assert cfg.to == "only@qq.com"
    assert cfg.port == 465
    assert cfg.host == "smtp.qq.com"

    # 缺文件且没有环境变量 → 未配置（不连网）
    missing = mail_channel.load_smtp_config(
        _settings(tmp_path, alert_mail_env_file=tmp_path / "none.env")
    )
    assert missing.configured is False
    assert "未配置" in missing.error

    # 缺授权码 → 未配置
    broken = tmp_path / "broken.env"
    broken.write_text("SMTP_USER=only@qq.com\n", encoding="utf-8")
    assert mail_channel.load_smtp_config(
        _settings(tmp_path, alert_mail_env_file=broken)
    ).configured is False


def test_mail_channel_falls_back_to_process_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SMTP_USER", "env-user@qq.com")
    monkeypatch.setenv("SMTP_PASS", "env-pass")
    monkeypatch.setenv("SMTP_TO", "env-to@qq.com")
    settings = _settings(tmp_path, alert_mail_env_file=tmp_path / "missing.env")
    config = mail_channel.load_smtp_config(settings)
    assert config.configured is True
    assert config.source == "env"
    assert config.to == "env-to@qq.com"


def test_send_mail_uses_smtp_ssl_and_sanitizes_errors(tmp_path, monkeypatch):
    env_file = tmp_path / "alert-mail.env"
    secret = "qq-auth-code-xyz"
    env_file.write_text(
        f"SMTP_USER=sender@qq.com\nSMTP_PASS={secret}\nSMTP_TO=receiver@qq.com\n",
        encoding="utf-8",
    )
    settings = _settings(tmp_path, alert_mail_env_file=env_file)
    config = mail_channel.load_smtp_config(settings)
    captured: dict = {}

    class FakeServer:
        def __init__(self, host, port, timeout=30):
            captured["host"] = host
            captured["port"] = port
            captured["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, password):
            captured["login"] = (user, password)

        def send_message(self, message, to_addrs=None):
            captured["from"] = message["From"]
            captured["to"] = message["To"]
            captured["subject"] = message["Subject"]
            captured["body"] = message.get_content()
            captured["to_addrs"] = to_addrs
            return {}

        def noop(self):
            return 250, b"OK queued"

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeServer)
    result = mail_channel.send_mail(config, "主题【测试】", "正文\n不构成投资建议")
    assert result.ok is True
    assert "smtp=250" in result.receipt
    assert captured["host"] == "smtp.qq.com"
    assert captured["port"] == 465
    assert captured["login"] == ("sender@qq.com", secret)
    assert captured["from"] == "sender@qq.com"
    assert captured["to"] == "receiver@qq.com"
    assert captured["to_addrs"] == ["receiver@qq.com"]
    assert captured["subject"] == "主题【测试】"
    assert "不构成投资建议" in captured["body"]

    class BoomServer(FakeServer):
        def login(self, user, password):
            raise RuntimeError(f"login failed for {password} / {user}")

    monkeypatch.setattr(smtplib, "SMTP_SSL", BoomServer)
    failed = mail_channel.send_mail(config, "主题", "正文")
    assert failed.ok is False
    assert secret not in failed.detail
    assert "sender@qq.com" not in failed.detail
    assert "***" in failed.detail

    unconfigured = mail_channel.send_mail(
        mail_channel.SmtpConfig(configured=False, error="未配置"), "主题", "正文"
    )
    assert unconfigured.ok is False
    assert "未配置" in unconfigured.detail


# ---------------------------------------------------------------- 邮件模板


def test_email_template_contains_sections_link_and_disclaimer():
    factory = _factory()
    settings = _settings(SimpleNamespace())
    with factory() as db:
        sec = _security(db, code="600519", name="贵州茅台")
        hit = _hit(db, code="600519", name="贵州茅台", rule="dividend", scan_date="2027-01-01")
        selection = opportunity_mail.select_candidates(db, settings=settings, now=NOW)
        assert selection["total_hits"] == 1
        item = selection["items"][0]
        assert item["security_id"] == sec.id
        assert item["key_numbers"] == ["PE(TTM) 10.00", "股息率 4.50%", "现价 20.00"]

        subject, body, rendered = opportunity_mail.compose_opportunity_email(
            [item], settings=settings, now=NOW, db=db
        )
        assert subject.startswith("机会邮件：1 条（2027-01-02）")
        for marker in (
            "【标的】贵州茅台（600519 · A 股）",
            "【命中类别】红利·条件一",
            "【关键数字】PE(TTM) 10.00；股息率 4.50%；现价 20.00",
            "【依据出处】",
            "每日规则筛 L1（daily_screen_hits，扫描日 2027-01-01，0 模型）",
            "【已知风险】",
            "未经独立核查",
            f"【系统链接】https://example.test/stock-agent/security/{sec.id}",
            "不构成投资建议",
        ):
            assert marker in body, marker
        assert len(rendered) == 1
        assert hit.rule == "dividend"

        # APP_BASE_URL 末尾带斜杠也不重复
        slash_settings = replace(settings, app_base_url="https://example.test/stock-agent/")
        _sub, slash_body, _items = opportunity_mail.compose_opportunity_email(
            [item], settings=slash_settings, now=NOW, db=db
        )
        assert (
            f"https://example.test/stock-agent/security/{sec.id}" in slash_body
        )
        assert "stock-agent//security" not in slash_body

        # 缺数据不补 0：关键数字写「缺数据」
        sparse = dict(item)
        sparse["snapshot"] = {}
        sparse["key_numbers"] = None
        _subject, sparse_body, _rendered = opportunity_mail.compose_opportunity_email(
            [sparse], settings=settings, now=NOW, db=db
        )
        assert "【关键数字】缺数据" in sparse_body

        # 测试邮件主题和正文都明确标注【测试】
        test_subject, test_body, _test_items = opportunity_mail.compose_opportunity_email(
            [item], settings=settings, now=NOW, test=True, db=db
        )
        assert test_subject.startswith("【测试】")
        assert "【测试】" in test_body
        assert "【系统链接】" in test_body
        assert "不构成投资建议" in test_body


def test_email_link_creates_security_from_universe_when_missing():
    factory = _factory()
    settings = _settings(SimpleNamespace())
    with factory() as db:
        db.add(
            SecurityUniverse(
                market="HK", code="00700", symbol="00700.HK", name="腾讯控股",
                pinyin="tengxunkonggu", industry="互联网", is_active=True,
            )
        )
        db.commit()
        _hit(
            db, market="HK", code="00700", name="腾讯控股", rule="undervalued",
            snapshot={"pb": 0.9, "pb_self": 0.85, "price": 300.0},
        )
        selection = opportunity_mail.select_candidates(db, settings=settings, now=NOW)
        item = selection["items"][0]
        assert item["security_id"] is None
        subject, body, rendered = opportunity_mail.compose_opportunity_email(
            [item], settings=settings, now=NOW, db=db
        )
        security = db.scalar(select(Security).where(Security.code == "00700"))
        assert security is not None
        assert f"https://example.test/stock-agent/security/{security.id}" in body
        assert "【关键数字】PB 0.90；自算 PB 0.85；现价 300.00" in body
        assert rendered and subject


# ---------------------------------------------------------------- 开关与每小时骨架


def test_switch_defaults_off_and_disabled_check_does_nothing(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    called = {"composer": False}

    def composer(*_args):
        called["composer"] = True
        return []

    with factory() as db:
        _security(db)
        _hit(db)
        assert opportunity_mail.is_enabled(db) is False
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "disabled"
        assert result["sent"] == 0
        assert sent == []
        assert called["composer"] is False
        assert db.scalars(select(OpportunityMailItem)).all() == []
        assert db.scalars(select(OpportunityMailRun)).all() == []

        payload = opportunity_mail.status_payload(db, settings, now=NOW)
        assert payload["enabled"] is False
        assert payload["default_enabled"] is False
        assert payload["switch_key"] == opportunity_mail.ENABLED_KEY
        assert payload["pipeline_ready"] is True
        assert payload["pipeline"]["ready"] is True
        assert "不构成投资建议" in payload["disclaimer"]
        assert payload["last_run"] is None

        assert opportunity_mail.set_enabled(db, True) is True
        assert opportunity_mail.is_enabled(db) is True
        row = db.scalar(
            select(UserSetting).where(UserSetting.key == opportunity_mail.ENABLED_KEY)
        )
        assert row is not None and row.value == "1"
        assert opportunity_mail.status_payload(db, settings, now=NOW)["enabled"] is True

        assert opportunity_mail.set_enabled(db, False) is False
        assert opportunity_mail.is_enabled(db) is False


def test_enabled_check_degrades_when_budget_unconfigured(tmp_path, caplog):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=0)
    sent: list[tuple[str, str]] = []
    called = {"composer": False}

    def composer(*_args):
        called["composer"] = True
        return []

    with factory() as db, caplog.at_level("WARNING"):
        _security(db)
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "degraded_budget_unconfigured"
        assert result["sent"] == 0
        assert called["composer"] is False
        assert sent == []
        assert db.scalars(select(OpportunityMailItem)).all() == []
        runs = db.scalars(select(OpportunityMailRun)).all()
        assert len(runs) == 1
        assert runs[0].status == "degraded_budget_unconfigured"
        assert runs[0].fuel_budget == 0
        assert runs[0].budget_day == "2027-01-02"
        assert "OPPORTUNITY_DAILY_FUEL_BUDGET" in runs[0].reason
        assert "Agent 燃料值" in runs[0].reason
        assert any("机会邮件降级" in record.message for record in caplog.records)

        payload = opportunity_mail.status_payload(db, settings, now=NOW)
        assert payload["budget"]["status"] == "unconfigured"
        assert payload["last_run"]["status"] == "degraded_budget_unconfigured"


def test_enabled_check_quiet_when_no_hits(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=1000)
    sent: list[tuple[str, str]] = []
    called = {"composer": False}

    def composer(*_args):
        called["composer"] = True
        return []

    with factory() as db:
        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "no_hits"
        assert result["sent"] == 0
        assert called["composer"] is False
        assert sent == []
        assert db.scalars(select(OpportunityMailRun)).all() == []
        # 即使预算未配置，空命中也不写降级留痕（安静不动作）
        no_budget = _settings(tmp_path, opportunity_daily_fuel_budget=0)
        quiet = opportunity_mail.run_opportunity_check(
            db, no_budget, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert quiet["status"] == "no_hits"
        assert sent == []
        assert db.scalars(select(OpportunityMailRun)).all() == []


def test_enabled_check_without_pipeline_collects_candidates_without_sending(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=1000)
    with factory() as db:
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(db, settings, now=NOW)
        assert result["status"] == "awaiting_pipeline"
        assert result["sent"] == 0
        assert result["candidates"] == 1
        assert "第 4 批" in result["reason"]
        assert db.scalars(select(OpportunityMailItem)).all() == []
        assert db.scalars(select(Security)).all() == []  # 未接流水线不顺手建档
        runs = db.scalars(select(OpportunityMailRun)).all()
        assert len(runs) == 1
        assert runs[0].status == "awaiting_pipeline"
        assert runs[0].candidate_count == 1
        assert runs[0].sent_count == 0


def test_budget_exceeded_degrades_before_calling_pipeline(tmp_path, caplog):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=100)
    sent: list[tuple[str, str]] = []
    called = {"composer": False}

    def composer(*_args):
        called["composer"] = True
        return []

    with factory() as db, caplog.at_level("WARNING"):
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        range_usage.record_usage(
            db, "L3", calls=1, input_tokens=80, output_tokens=20, fuel_units=100,
            usage_date="2027-01-02", settings=settings,
        )
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "degraded_budget_exceeded"
        assert result["reason"].find("Agent 燃料值") >= 0
        assert called["composer"] is False
        assert sent == []
        assert result["budget"]["used_fuel"] == 100
        runs = db.scalars(select(OpportunityMailRun)).all()
        assert len(runs) == 1
        assert runs[0].status == "degraded_budget_exceeded"
        assert runs[0].fuel_budget == 100
        assert runs[0].fuel_used == 100
        assert runs[0].budget_day == "2027-01-02"
        assert "预算" in runs[0].reason and "不是 token" in runs[0].reason
        assert any("机会邮件降级" in record.message for record in caplog.records)


def test_budget_post_compose_check_blocks_sending(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=100)
    sent: list[tuple[str, str]] = []

    def composer(db, candidates, _settings, _now):
        range_usage.record_usage(
            db, "L3", calls=1, input_tokens=90, output_tokens=40, fuel_units=130,
            usage_date="2027-01-02", settings=settings,
        )
        return candidates

    with factory() as db:
        _security(db)
        _hit(db)
        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=composer, sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "degraded_budget_exceeded"
        assert result["sent"] == 0
        assert sent == []
        assert db.scalars(select(OpportunityMailItem)).all() == []
        run = db.scalars(select(OpportunityMailRun)).all()[-1]
        assert run.status == "degraded_budget_exceeded"
        assert run.fuel_used == 130


# ---------------------------------------------------------------- 去重 / 上限 / 不用了


def test_dedup_30_days_cap_10_and_next_batch(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=100000)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        for index in range(15):
            code = f"60{index:04d}"
            _security(db, code=code, name=f"票{index}")
            _hit(db, code=code, name=f"票{index}", rank=index + 1)
        opportunity_mail.set_enabled(db, True)

        first = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer([]), sender=_fake_sender(sent), now=NOW
        )
        assert first["status"] == "sent"
        assert first["sent"] == 10
        assert len(sent) == 1
        subject, body = sent[0]
        assert subject.startswith("机会邮件：10 条（2027-01-02）")
        assert body.count("【标的】") == 10
        assert body.count("【系统链接】") == 10
        assert body.count("不构成投资建议") == 1
        assert len(db.scalars(select(OpportunityMailItem)).all()) == 10

        second = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer([]), sender=_fake_sender(sent), now=NOW
        )
        assert second["status"] == "sent"
        assert second["sent"] == 5
        assert len(sent) == 2
        assert len(db.scalars(select(OpportunityMailItem)).all()) == 15
        assert db.scalars(select(OpportunityMailItem)).all()[0].rule == "dividend"

        third = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer([]), sender=_fake_sender(sent), now=NOW
        )
        assert third["status"] == "no_hits"
        assert len(sent) == 2
        selection = opportunity_mail.select_candidates(db, settings=settings, now=NOW)
        assert selection["items"] == []
        assert selection["skipped_dedup"] == 15

        # 31 天后同一批命中重新可选（30 天窗口已过）
        later = NOW + timedelta(days=31)
        again = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer([]), sender=_fake_sender(sent), now=later
        )
        assert again["status"] == "sent"
        assert again["sent"] == 10
        assert len(sent) == 3


def test_dedup_is_per_rule_so_different_rule_can_send(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=100000)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        sec = _security(db)
        _hit(db, code=sec.code, rule="dividend", rank=1)
        _hit(db, code=sec.code, rule="undervalued", rank=2, snapshot={"pb": 0.8, "price": 20.0})
        opportunity_mail.set_enabled(db, True)
        first = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer([]), sender=_fake_sender(sent), now=NOW
        )
        assert first["status"] == "sent"
        assert first["sent"] == 2
        selection = opportunity_mail.select_candidates(db, settings=settings, now=NOW)
        assert selection["items"] == []
        # 已发 dividend 后，新增同一只票的另一种规则仍可发
        _hit(db, code=sec.code, rule="low_valuation", rank=3,
             snapshot={"pe_ttm": 8.0, "pe_percentile_3y": 12.0})
        selection = opportunity_mail.select_candidates(db, settings=settings, now=NOW)
        assert [item["rule"] for item in selection["items"]] == ["low_valuation"]
        assert selection["skipped_dedup"] == 2


def test_dismissed_todo_feedback_and_preference_notes_block_until_undone(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path, opportunity_daily_fuel_budget=100000)
    with factory() as db:
        for code in ("000001", "000002", "000003", "000004", "000005"):
            _security(db, code=code, name=code)
            _hit(db, code=code, name=code, rank=int(code))
        db.add(
            TodoFeedback(
                target_type="today_item", target_id=1, action="dismissed",
                market="A", code="000001", active=True,
            )
        )
        db.add(
            PreferenceNote(
                market="A", code="000002", name="000002", source="todo",
                text="不用了", active=True,
            )
        )
        db.add(
            TodoFeedback(
                target_type="today_item", target_id=2, action="dismissed",
                market="A", code="000004", active=False,
            )
        )
        db.add(
            PreferenceNote(
                market="A", code="000005", name="000005", source="candidate",
                reason="seen", active=False,
            )
        )
        db.commit()
        assert opportunity_mail.dismissed_codes(db) == {("A", "000001"), ("A", "000002")}

        selection = opportunity_mail.select_candidates(db, settings=settings, now=NOW)
        assert [item["code"] for item in selection["items"]] == [
            "000003", "000004", "000005",
        ]
        assert selection["skipped_dismissed"] == 2

        sent: list[tuple[str, str]] = []
        opportunity_mail.set_enabled(db, True)
        result = opportunity_mail.run_opportunity_check(
            db, settings, composer=_composer([]), sender=_fake_sender(sent), now=NOW
        )
        assert result["status"] == "sent"
        assert result["sent"] == 3
        body = sent[0][1]
        assert "000001" not in body
        assert "000002" not in body
        assert "000003" in body and "000004" in body and "000005" in body

        # 撤销 / 停用后不再拦截
        rows = db.scalars(select(TodoFeedback)).all()
        for row in rows:
            row.active = False
        notes = db.scalars(select(PreferenceNote)).all()
        for row in notes:
            row.active = False
        db.commit()
        assert opportunity_mail.dismissed_codes(db) == set()


# ---------------------------------------------------------------- 测试邮件与状态


def test_send_test_email_is_marked_test_and_does_not_pollute_dedup(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)
    sent: list[tuple[str, str]] = []
    with factory() as db:
        sec = _security(db, code="600519", name="贵州茅台")
        _hit(db, code="600519", name="贵州茅台")
        # 开关关闭、预算 0 也允许明确触发的测试邮件
        result = opportunity_mail.send_test_email(
            db, settings, sender=_fake_sender(sent), now=NOW
        )
        assert result["ok"] is True
        assert result["subject"].startswith("【测试】")
        assert len(sent) == 1
        subject, body = sent[0]
        assert subject.startswith("【测试】")
        assert "【测试】" in body
        assert f"https://example.test/stock-agent/security/{sec.id}" in body
        assert "【标的】贵州茅台（600519 · A 股）" in body
        assert "【命中类别】" in body
        assert "【关键数字】" in body
        assert "【依据出处】" in body
        assert "【已知风险】" in body
        assert "【系统链接】" in body
        assert "不构成投资建议" in body
        assert db.scalars(select(OpportunityMailItem)).all() == []
        runs = db.scalars(select(OpportunityMailRun)).all()
        assert [run.status for run in runs] == ["test_sent"]
        payload = opportunity_mail.status_payload(db, settings, now=NOW)
        assert payload["last_run"]["status"] == "test_sent"

        # 测试邮件不占去重：正常检查仍能选中同一条
        selection = opportunity_mail.select_candidates(db, settings=settings, now=NOW)
        assert len(selection["items"]) == 1

        # 发送失败回脱敏原因并留痕
        def failing(_subject: str, _body: str):
            return mail_channel.MailResult(False, "SMTP 535 授权码不对", "")

        failed = opportunity_mail.send_test_email(
            db, settings, sender=failing, now=NOW
        )
        assert failed["ok"] is False
        assert "SMTP 535" in failed["detail"]
        assert db.scalars(select(OpportunityMailRun)).all()[-1].status == "test_failed"


def test_send_test_email_channel_unconfigured_returns_error(tmp_path):
    factory = _factory()
    settings = _settings(tmp_path)  # 默认 env 文件不存在、没有 SMTP_* 环境变量
    with factory() as db:
        result = opportunity_mail.send_test_email(db, settings, now=NOW)
        assert result["ok"] is False
        assert "未配置" in result["detail"]
        assert db.scalars(select(OpportunityMailRun)).all()[-1].status == "test_failed"


def test_status_payload_reports_channel_and_budget_without_secrets(tmp_path):
    factory = _factory()
    env_file = tmp_path / "alert-mail.env"
    secret = "very-secret-code"
    env_file.write_text(
        "SMTP_USER=sender@qq.com\n"
        f"SMTP_PASS={secret}\n"
        "SMTP_TO=receiver@qq.com\n",
        encoding="utf-8",
    )
    settings = _settings(
        tmp_path,
        alert_mail_env_file=env_file,
        opportunity_daily_fuel_budget=1000,
    )
    with factory() as db:
        range_usage.record_usage(
            db, "L2", calls=3, input_tokens=300, output_tokens=200, fuel_units=500,
            usage_date="2027-01-02", settings=settings,
        )
        payload = opportunity_mail.status_payload(db, settings, now=NOW)
        assert payload["mail_channel"]["configured"] is True
        assert payload["mail_channel"]["to_masked"] == "r***@qq.com"
        assert payload["budget"]["status"] == "ok"
        assert payload["budget"]["used_fuel"] == 500
        assert payload["budget"]["daily_fuel_budget"] == 1000
        assert payload["budget"]["remaining_fuel"] == 500
        assert payload["budget"]["used_tokens"] == 500
        assert payload["budget"]["unit"] == "Agent 燃料值"
        serialized = json.dumps(payload, ensure_ascii=False)
        assert secret not in serialized
        assert "receiver@qq.com" not in serialized


# ---------------------------------------------------------------- 调度器


def test_scheduler_registers_twice_daily_opportunity_check_in_shanghai():
    from stock_agent.config import get_settings
    from stock_agent.scheduler import build_scheduler

    scheduler = build_scheduler(get_settings())
    job = next(job for job in scheduler.get_jobs() if job.id == "opportunity_mail")
    assert job.trigger.__class__.__name__ == "CronTrigger"
    assert job.trigger.timezone.key == "Asia/Shanghai"
    start = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    first = job.trigger.get_next_fire_time(None, start)
    second = job.trigger.get_next_fire_time(None, first + timedelta(seconds=1))
    assert first.strftime("%H:%M") == "08:00"
    assert second.strftime("%H:%M") == "17:00"
    assert job.coalesce is True
    assert job.max_instances == 1
    assert job.func is opportunity_mail.run_scheduled_opportunity_mail


def test_scheduled_wrapper_returns_failed_without_raising(monkeypatch):
    class BoomSession:
        def close(self):
            pass

    def boom(*_args, **_kwargs):
        raise RuntimeError("炸了")

    monkeypatch.setattr(opportunity_mail, "owner_session", lambda: BoomSession())
    monkeypatch.setattr(opportunity_mail, "run_opportunity_check", boom)
    result = opportunity_mail.run_scheduled_opportunity_mail(Settings())
    assert result["status"] == "failed"
    assert "炸了" in result["reason"]


# ---------------------------------------------------------------- 接口与权限


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'opportunity-api.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "_test_default_user_id", None)
    monkeypatch.setattr(auth, "auth_enabled", lambda: True)
    auth_routes.reset_login_rate_limit()
    isolated_settings = replace(
        Settings(),
        alert_mail_env_file=tmp_path / "missing-alert-mail.env",
        opportunity_daily_fuel_budget=0,
        app_base_url="https://example.test/stock-agent",
    )
    monkeypatch.setattr(web, "settings", isolated_settings)
    with factory() as db:
        db.add_all(
            [
                AuthUser(
                    id=1,
                    username="owner",
                    password_hash=auth.hash_password("owner-pass-123"),
                    role="owner",
                    display_name="主人",
                ),
                AuthUser(
                    id=2,
                    username="member",
                    password_hash=auth.hash_password("member-pass-123"),
                    role="user",
                    display_name="普通同事",
                ),
            ]
        )
        db.commit()
    yield SimpleNamespace(engine=engine, factory=factory, settings=isolated_settings)
    engine.dispose()


def _client() -> TestClient:
    return TestClient(web.app, base_url="http://127.0.0.1:8766")


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def test_opportunity_mail_api_requires_login_and_owner(api_env):
    client = _client()
    for method, path in (
        ("get", "/api/opportunity-mail"),
        ("patch", "/api/opportunity-mail"),
        ("post", "/api/opportunity-mail/test"),
        ("get", "/api/range-usage"),
    ):
        kwargs = {"json": {"enabled": True}} if method == "patch" else {}
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 401, (method, path, response.status_code)

    _login(client, "member", "member-pass-123")
    for method, path in (
        ("get", "/api/opportunity-mail"),
        ("patch", "/api/opportunity-mail"),
        ("post", "/api/opportunity-mail/test"),
    ):
        kwargs = {"json": {"enabled": True}} if method == "patch" else {}
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 403, (method, path, response.text)
        assert "仅主人可以执行此操作" in response.json()["detail"]
    # 个人用量查询接口非主人可用，但只看到自己的空账本
    own = client.get("/api/range-usage")
    assert own.status_code == 200
    assert own.json()["rows"] == []


def test_opportunity_mail_api_switch_persists_and_validates(api_env):
    client = _client()
    _login(client, "owner", "owner-pass-123")

    initial = client.get("/api/opportunity-mail")
    assert initial.status_code == 200
    payload = initial.json()
    assert payload["enabled"] is False
    assert payload["default_enabled"] is False
    assert payload["budget"]["status"] == "unconfigured"
    assert payload["mail_channel"]["configured"] is False
    assert payload["pipeline_ready"] is True
    assert payload["pipeline"]["ready"] is True
    assert "不构成投资建议" in payload["disclaimer"]

    toggled = client.patch("/api/opportunity-mail", json={"enabled": True})
    assert toggled.status_code == 200
    assert toggled.json()["ok"] is True
    assert toggled.json()["enabled"] is True
    assert client.get("/api/opportunity-mail").json()["enabled"] is True
    with api_env.factory() as db:
        bind_user_scope(db, 1)
        row = db.scalar(
            select(UserSetting).where(UserSetting.key == opportunity_mail.ENABLED_KEY)
        )
        assert row is not None and row.value == "1"

    off = client.patch("/api/opportunity-mail", json={"enabled": False})
    assert off.status_code == 200
    assert off.json()["enabled"] is False

    assert client.patch("/api/opportunity-mail", json={"enabled": "maybe"}).status_code == 422
    assert client.patch("/api/opportunity-mail", json={}).status_code == 422


def test_opportunity_mail_test_api_uses_channel_and_returns_ok(api_env, tmp_path, monkeypatch):
    client = _client()
    _login(client, "owner", "owner-pass-123")
    env_file = tmp_path / "alert-mail.env"
    env_file.write_text(
        "SMTP_USER=sender@qq.com\nSMTP_PASS=fake-code\nSMTP_TO=receiver@qq.com\n",
        encoding="utf-8",
    )
    isolated = replace(api_env.settings, alert_mail_env_file=env_file)
    monkeypatch.setattr(web, "settings", isolated)
    captured: dict = {}

    def fake_send(config, subject, body, **kwargs):
        captured["subject"] = subject
        captured["body"] = body
        captured["to"] = config.to
        return mail_channel.MailResult(True, "邮件已提交 SMTP", "smtp=250 OK")

    monkeypatch.setattr(mail_channel, "send_mail", fake_send)
    with api_env.factory() as db:
        bind_user_scope(db, 1)
        _security(db)
        _hit(db)
    response = client.post("/api/opportunity-mail/test")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ok"] is True
    assert data["subject"].startswith("【测试】")
    assert "smtp=250" in data["receipt"]
    assert "fake-code" not in response.text
    assert "receiver@qq.com" not in response.text
    assert "【测试】" in captured["body"]
    assert "不构成投资建议" in captured["body"]
    assert captured["to"] == "receiver@qq.com"

    # 通道发送失败返回 400，并给出脱敏原因
    monkeypatch.setattr(
        mail_channel,
        "send_mail",
        lambda *args, **kwargs: mail_channel.MailResult(False, "SMTP 535 授权码不对", ""),
    )
    failed = client.post("/api/opportunity-mail/test")
    assert failed.status_code == 400
    assert "SMTP 535" in failed.json()["detail"]


def test_range_usage_api_returns_own_rows_and_validates(api_env):
    client = _client()
    _login(client, "owner", "owner-pass-123")
    with user_scoped_session(1) as db:
        range_usage.record_usage(
            db, "L1", calls=1, input_tokens=10, output_tokens=5, fuel_units=5,
            usage_date="2027-01-02", settings=api_env.settings,
        )
        range_usage.record_usage(
            db, "L3", calls=2, input_tokens=40, output_tokens=20, fuel_units=12,
            usage_date="2027-01-02", settings=api_env.settings,
        )
    response = client.get("/api/range-usage?start=2027-01-02&end=2027-01-02")
    assert response.status_code == 200
    payload = response.json()
    assert [row["layer"] for row in payload["rows"]] == ["L1", "L3"]
    assert payload["summary"]["total_tokens"] == 75
    assert payload["summary"]["fuel_units"] == 17
    assert payload["rows"][0]["fuel_units"] == 5
    assert payload["layers"] == ["L1", "L2", "L3", "L4", "valuation"]
    assert client.get("/api/range-usage?layer=L1").json()["rows"][0]["total_tokens"] == 15
    assert client.get("/api/range-usage?layer=L9").status_code == 400
    assert client.get("/api/range-usage?start=bad-date").status_code == 400

    # 普通账号看不到主人的账本，也没有写接口
    other = _client()
    _login(other, "member", "member-pass-123")
    assert other.get("/api/range-usage").json()["rows"] == []
    assert other.get("/api/range-usage").json()["summary"]["total_tokens"] == 0
    assert other.post("/api/range-usage").status_code == 405


def test_api_switch_off_skips_hourly_check(api_env):
    """接口切换开关持久化后，调度入口按主人作用域读到开关并联动（开 → 预算降级，关 → 跳过）。"""
    client = _client()
    _login(client, "owner", "owner-pass-123")
    with api_env.factory() as db:
        bind_user_scope(db, 1)
        _security(db)
        _hit(db)
    # 调度入口自己开主人作用域会话（SessionLocal 已替换成隔离临时库）
    assert client.patch("/api/opportunity-mail", json={"enabled": True}).status_code == 200
    on_result = opportunity_mail.run_scheduled_opportunity_mail(api_env.settings)
    assert on_result["status"] == "degraded_budget_unconfigured"  # 默认预算 0 → 降级留痕
    assert on_result["sent"] == 0
    assert client.patch("/api/opportunity-mail", json={"enabled": False}).status_code == 200
    off_result = opportunity_mail.run_scheduled_opportunity_mail(api_env.settings)
    assert off_result["status"] == "disabled"
    assert off_result["sent"] == 0
    with api_env.factory() as db:
        bind_user_scope(db, 1)
        sent_items = db.scalars(select(OpportunityMailItem)).all()
        assert sent_items == []
