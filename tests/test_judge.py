import asyncio
from types import SimpleNamespace

import pytest

from clipbot.clip.judge import (ApiJudge, BudgetGuard, ClaudeCodeJudge, ClipDecision, JudgeInput, RateLimited,
                                Refused, decision_schema, post_validate, stratified_chat, truncate_fields)
from clipbot.config import JudgeCfg


def dec(**kw):
    d = dict(clip_worthy=True, score=8, category="funny", start_s=10.0, end_s=25.0, peak_s=20.0, title="t",
             hook_text="h", layout="center_crop", duplicate_of_recent=False, reason="r")
    d.update(kw)
    return ClipDecision(**d)


CFG = JudgeCfg()  # min 10, max 20, min_score 7


def test_schema_closed_and_complete():
    sch = decision_schema()
    assert sch["additionalProperties"] is False
    assert set(sch["required"]) == set(ClipDecision.model_fields)


@pytest.mark.parametrize("kw,accept", [({}, True), ({"score": 6}, False), ({"clip_worthy": False}, False),
                                       ({"duplicate_of_recent": True}, False), ({"gambling": True}, False),
                                       ({"gambling": True, "score": 10}, False)])
def test_accept_rule(kw, accept):
    assert post_validate(dec(**kw), 45, [], CFG).accept is accept


def test_gambling_reason():
    assert post_validate(dec(gambling=True), 45, [], CFG).reason == "gambling"


def test_clamp_and_too_short_extends_symmetric():
    f = post_validate(dec(start_s=-5, end_s=3, peak_s=1), 45, [], CFG)
    assert f.start_s == 0 and f.end_s == pytest.approx(10.0)
    f = post_validate(dec(start_s=20, end_s=24, peak_s=22), 45, [], CFG)
    assert (f.start_s, f.end_s) == (pytest.approx(17.0), pytest.approx(27.0))


def test_too_long_keeps_peak_70_30():
    f = post_validate(dec(start_s=0, end_s=40, peak_s=30), 45, [], CFG)
    assert (f.start_s, f.end_s) == (pytest.approx(16.0), pytest.approx(36.0))  # 30-14, 30+6
    f = post_validate(dec(start_s=0, end_s=45, peak_s=44), 45, [], CFG)  # shifted back inside the window
    assert f.end_s == pytest.approx(45.0) and f.end_s - f.start_s == pytest.approx(20.0)


def test_snap_to_words():
    words = [{"start": 9.2, "end": 9.9, "word": "so"}, {"start": 10.1, "end": 10.8, "word": "then"},
             {"start": 24.6, "end": 25.4, "word": "wow"}]
    f = post_validate(dec(start_s=10.4, end_s=25.0, peak_s=20), 45, words, CFG)
    assert f.start_s == pytest.approx(10.1)  # inside "then" → its start
    assert f.end_s == pytest.approx(25.4)  # inside "wow" → its end
    assert any("snapped" in a for a in f.adjustments)


def test_snap_never_breaks_max_length():
    words = [{"start": 4.2, "end": 5.6, "word": "a"}, {"start": 24.5, "end": 25.9, "word": "b"}]
    f = post_validate(dec(start_s=5.0, end_s=25.0, peak_s=20), 45, words, CFG)  # exactly 20s
    assert f.end_s - f.start_s <= 20.0 + 1e-6


def test_truncate_fields():
    d = truncate_fields(dec(title="#" + "x" * 90, hook_text="y" * 40, score=12, reason="z" * 400))
    assert len(d.title) <= 70 and "#" not in d.title and len(d.hook_text) == 32 and d.score == 10
    assert len(d.reason) == 300


def test_stratified_chat():
    lines = [(0.1 * i, f"burst{i}") for i in range(100)] + [(20.5, "late")]
    out = stratified_chat(lines, 10)
    assert len(out) == 10 and (20.5, "late") in out


def test_budget_calls_per_hour():
    now = [1000.0]
    g = BudgetGuard(JudgeCfg(max_calls_per_hour=2), clock=lambda: now[0])
    assert g.check() is None
    g.record_call(0)
    g.record_call(0)
    assert g.check() == "rejected:budget"
    now[0] += 3601
    assert g.check() is None


def test_budget_usd_per_day_api_only():
    now = [1_800_000_000.0]
    api = BudgetGuard(JudgeCfg(backend="api", max_usd_per_day=0.2), clock=lambda: now[0])
    api.record_call(0.15)
    assert api.check() is None
    api.record_call(0.07)
    assert api.check() == "rejected:budget" and api.spent_today() == pytest.approx(0.22)
    sub = BudgetGuard(JudgeCfg(backend="claude_code", max_usd_per_day=0.0), clock=lambda: now[0])
    sub.record_call(0.0)
    assert sub.check() is None  # subscription backend: only the hourly call cap


def test_budget_rate_limit_deferral():
    now = [5000.0]
    g = BudgetGuard(JudgeCfg(), clock=lambda: 0.0, wall=lambda: now[0])  # deferral is on wall time
    g.rate_limited(5000.0 + 600)
    assert g.check() == "deferred:rate_limited"
    now[0] += 601
    assert g.check() is None


def _inp():
    return JudgeInput("c1", "@x", "stream", 40.0, 30.0, 25.0, ["[t=1.0s] hi"], ["[t=2s] LMAO"], [1, 2],
                      [-20.0, -10.0], [], 10, 20, frames=[(2.0, b"\xff\xd8jpeg")])


def test_claude_code_backend_parses_structured_output(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk

    seen = {}

    async def fake_query(prompt, options):
        msgs = [m async for m in prompt]
        seen["content"] = msgs[0]["message"]["content"]
        seen["opts"] = options
        yield sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                session_id="s", structured_output=dec(score=9).model_dump(), total_cost_usd=0.05,
                                model_usage={"claude-opus-5-5": {"outputTokens": 300}})

    monkeypatch.setattr(sdk, "query", fake_query)
    r = asyncio.run(ClaudeCodeJudge(JudgeCfg(), tmp_path).decide(_inp()))
    assert r.decision.score == 9 and r.cost_usd == 0.0 and r.notional_cost_usd == 0.05 and r.model == "claude-opus-5-5"
    kinds = [b["type"] for b in seen["content"]]
    assert kinds.count("image") == 1 and seen["opts"].tools == [] and seen["opts"].setting_sources == []
    assert seen["opts"].output_format["type"] == "json_schema" and seen["opts"].model == "opus"


def test_claude_code_backend_rate_limit(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk

    async def fake_query(prompt, options):
        yield sdk.RateLimitEvent(rate_limit_info=sdk.RateLimitInfo(status="rejected", resets_at=1234567,
                                                                   rate_limit_type="five_hour"),
                                 uuid="u", session_id="s")

    monkeypatch.setattr(sdk, "query", fake_query)
    with pytest.raises(RateLimited) as ei:
        asyncio.run(ClaudeCodeJudge(JudgeCfg(), tmp_path).decide(_inp()))
    assert ei.value.resets_at == 1234567


def test_claude_code_backend_retries_invalid_once(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk

    calls = []

    async def fake_query(prompt, options):
        calls.append(1)
        out = {"bogus": True} if len(calls) == 1 else dec().model_dump()
        yield sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                session_id="s", structured_output=out)

    monkeypatch.setattr(sdk, "query", fake_query)
    r = asyncio.run(ClaudeCodeJudge(JudgeCfg(), tmp_path).decide(_inp()))
    assert len(calls) == 2 and r.attempts == 2


def _api_judge(resp):
    j = ApiJudge.__new__(ApiJudge)
    j.cfg = JudgeCfg(backend="api")

    async def parse(**kw):
        j.kw = kw
        return resp

    j.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(parse=parse)))
    return j


def test_api_backend_cost_and_params():
    usage = SimpleNamespace(input_tokens=6000, output_tokens=2000, cache_read_input_tokens=1500,
                            cache_creation_input_tokens=0)
    j = _api_judge(SimpleNamespace(stop_reason="end_turn", parsed_output=dec(), usage=usage, model="claude-opus-5-5"))
    r = asyncio.run(j.decide(_inp()))
    assert r.cost_usd == pytest.approx(6000 * 4e-6 + 2000 * 20e-6 + 1500 * 0.2e-6)
    assert j.kw["fallbacks"] == "default" and j.kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert j.kw["output_config"] == {"effort": "medium"} and "thinking" not in j.kw and "tool_choice" not in j.kw
    assert j.kw["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_api_backend_refusal():
    j = _api_judge(SimpleNamespace(stop_reason="refusal", parsed_output=None, usage=None, model="m"))
    with pytest.raises(Refused):
        asyncio.run(j.decide(_inp()))


def test_dedupe_overlapping_spans():
    from clipbot.clip.worker import overlapping

    spans = [(100.0, 120.0, "a"), (200.0, 215.0, "b")]
    assert overlapping(spans, 100.5, 120.0, 10.0) == "a"  # 19.5 s shared: same moment (eval clips #4/#5)
    assert overlapping(spans, 110.0, 128.0, 10.0) == "a"  # exactly 10 s shared
    assert overlapping(spans, 111.0, 128.0, 10.0) is None  # 9 s shared: kept
    assert overlapping(spans, 119.4, 137.0, 10.0) is None  # back-to-back continuation (#24/#25): kept
    assert overlapping(spans, 140.6, 156.0, 10.0) is None  # distinct moment 20 s later (#16/#17)
