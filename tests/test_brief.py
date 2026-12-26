"""推荐卡上那一句话的测试。

要点：
- 喂给模型的是我已有的信息（口径 / 买过的票 / 否掉的原话），不是空手要它猜；
- 同一只票七天内复用，不重复花钱；
- 没配模型 key 就安静跳过，卡片少一行，别的照常；
- 模型说太长就砍短，卡片上不铺开。
"""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from stock_agent import brief
from stock_agent.config import Settings
from stock_agent.criteria import list_candidates, run_scan, seed_defaults
from stock_agent.database import Base, PreferenceNote, Trade
from stock_agent.models import CandidateNote


def _factory() -> sessionmaker:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _row(code: str, *, pe: float = 6.0) -> dict:
    return {
        "code": code,
        "name": f"票{code}",
        "industry": "工业金属",
        "price": 10.0,
        "pe_ttm": pe,
        "pb": 0.6,
        "dividend_yield_pct": 5.0,
        "pe_percentile_3y": 5.0,
        "pb_percentile_3y": 8.0,
        "roe_trend_3y": 1.5,
        "market_cap": 1e10,
        "amount": 1e8,
        "debt_ratio": 55.0,
        "total_yield_pct": 5.0,
        "net_cash_to_cap_pct": 12.0,
        "ocf_per_share": 1.2,
    }


def _panel() -> pd.DataFrame:
    return pd.DataFrame([_row("600001"), _row("600002", pe=8.0), _row("600003", pe=7.0)])


def _settings() -> Settings:
    return replace(Settings(), ark_api_key="test-key")


class _FakeClient:
    """假的模型客户端：只记账，不发请求。"""

    model = "fake-model"

    def __init__(self, sentence: str = "中国神华：煤价回落，股息 4.0%，盯季度长协价。") -> None:
        self.calls: list[str] = []
        self.sentence = sentence
        self.seen_context: dict | None = None

    def candidate_note(self, candidate: dict, about_me: dict) -> CandidateNote:
        self.calls.append(str(candidate["code"]))
        self.seen_context = about_me
        return CandidateNote(sentence=self.sentence, basis="用了你写的口径")


def _buy(session, code: str) -> None:
    session.add(
        Trade(
            market="A",
            code=code,
            name=f"票{code}",
            side="buy",
            trade_date="2025-11-01",
            price=10.0,
            shares=1000.0,
            amount=10000.0,
            source="manual",
        )
    )
    session.commit()


def test_my_context_is_built_from_what_i_already_have() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _buy(session, "600001")
        session.add(
            PreferenceNote(
                market="A",
                code="600009",
                name="票600009",
                industry="煤炭",
                reason="sector",
                text="这个行业我看不懂",
                source="candidate",
            )
        )
        session.commit()

        context = brief.my_context(session)
        assert context["my_criteria"], "口径是空的：模型没有依据可讲"
        assert any(item["name"] == "票600001" for item in context["i_bought"])
        assert any(item["said"] == "这个行业我看不懂" for item in context["i_dismissed"])
        assert "买卖建议" in context["rules"]


def test_my_context_includes_saved_memory_document() -> None:
    from stock_agent.memory_document import save_document

    factory = _factory()
    with factory() as session:
        save_document(session, "我只看低估值高股息，不碰有色")
        context = brief.my_context(session)
        assert "不碰有色" in context["my_memory"]


def test_briefs_are_written_once_and_reused() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        _buy(session, "600001")
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-14", limit=10)

        client = _FakeClient()
        first = brief.refresh_briefs(session, "A", limit=5, settings=_settings(), client=client)
        assert first["written"] > 0
        assert len(client.calls) == first["written"]
        # 模型看到的必须是我的信息，不是一句空指令
        assert client.seen_context and client.seen_context["my_criteria"]
        assert isinstance(client.seen_context["my_recent_90d"], list)

        spent = list(client.calls)
        second = brief.refresh_briefs(session, "A", limit=5, settings=_settings(), client=client)
        assert second["written"] == 0
        assert second["reused"] == first["written"]
        assert client.calls == spent, "七天内又调了一次模型：白花钱"


def test_candidates_carry_the_sentence() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-14", limit=10)
        brief.refresh_briefs(
            session, "A", limit=5, settings=_settings(), client=_FakeClient("一句话")
        )

        items = list_candidates(session, market="A", limit=10)
        assert items
        assert all(item["brief"] == "一句话" for item in items)


def test_without_a_key_nothing_breaks() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-14", limit=10)
        result = brief.refresh_briefs(
            session, "A", settings=replace(Settings(), ark_api_key="")
        )
        assert result["skipped"] == "no-key"
        assert result["written"] == 0
        # 卡片照常出，只是没有那一句话
        assert list_candidates(session, market="A", limit=10)


def test_a_rambling_sentence_is_cut_short() -> None:
    factory = _factory()
    with factory() as session:
        seed_defaults(session)
        run_scan(session, "A", panel=_panel(), scan_date="2026-12-14", limit=10)
        long_sentence = "它的股息率是 5.0%，市盈率 6.0 倍，" * 8
        brief.refresh_briefs(
            session,
            "A",
            limit=5,
            settings=_settings(),
            client=_FakeClient(long_sentence),
        )
        items = list_candidates(session, market="A", limit=10)
        assert items
        assert all(len(item["brief"]) <= brief.MAX_SENTENCE for item in items)
