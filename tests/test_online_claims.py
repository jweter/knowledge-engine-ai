"""Claims drawn from online excerpts by a local model: only checked proposals survive."""

from __future__ import annotations

import json
from typing import Any

import pytest
from typer.testing import CliRunner

from knowledge_engine_ai import cli
from knowledge_engine_ai.cli import app
from knowledge_engine_ai.copilot.online_claims import (
    DRAWN_CLAIMS_LIMITATION,
    MAX_CLAIM_CHARS,
    MAX_DRAWN_CLAIMS,
    ClaimDrawingError,
    build_claim_prompt,
    draw_online_claims,
)
from knowledge_engine_ai.copilot.online_evidence_adapter import (
    ContentCheckedOnlineEvidence,
    OnlineCitation,
    OnlineClaim,
    OnlineExcerpt,
    OnlineSource,
)
from knowledge_engine_ai.copilot.online_report import build_online_research_report
from knowledge_engine_ai.ke_client import OnlineResearchEvidenceResult
from knowledge_engine_ai.llm import LocalLLMError

SHA = "a" * 64
RAG_TEXT = "Retrieval augmented generation reduced hallucination rates in language models."
LIMIT_TEXT = "Retrieval augmented generation did not reduce hallucination for rare entities."


class FakeLLM:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def generate(
        self, prompt: str, *, max_tokens: int = 400, timeout_seconds: float | None = None
    ) -> str:
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _source(source_id: str) -> OnlineSource:
    return OnlineSource(
        source_id, f"https://e.org/{source_id}", "arxiv", "2026-01-01T00:00:00+00:00",
        "retrieved", SHA, None, None,
    )  # fmt: skip


def _evidence(claims: tuple[OnlineClaim, ...] = ()) -> ContentCheckedOnlineEvidence:
    return ContentCheckedOnlineEvidence(
        "Does retrieval augmented generation reduce hallucination?",
        (_source("a"), _source("b")),
        (
            OnlineExcerpt("a#1", "a", RAG_TEXT, None, None),
            OnlineExcerpt("b#1", "b", LIMIT_TEXT, None, None),
        ),
        claims,
    )


def _reply(*claims: Any) -> str:
    return json.dumps(list(claims))


def _claim(text: str, *citations: tuple[str, str]) -> dict[str, Any]:
    return {
        "claim": text,
        "citations": [{"excerpt_id": e, "stance": s} for e, s in citations],
    }


def test_a_grounded_claim_is_kept_with_a_computed_status() -> None:
    llm = FakeLLM(_reply(_claim("Retrieval reduced hallucination rates.", ("a#1", "supports"))))
    drawn = draw_online_claims(_evidence(), llm)
    assert drawn.dropped == ()
    (claim,) = drawn.evidence.claims
    assert claim.claim_id == "drawn-1" and claim.status == "supported"
    assert claim.citations == (OnlineCitation("a#1", "supports"),)


def test_supporting_and_contradicting_excerpts_make_a_contested_claim() -> None:
    both = _claim(
        "Retrieval augmented generation reduces hallucination.",
        ("a#1", "supports"),
        ("b#1", "contradicts"),
    )
    (claim,) = draw_online_claims(_evidence(), FakeLLM(_reply(both))).evidence.claims
    assert claim.status == "contested"
    only_against = _claim("Retrieval did not reduce hallucination.", ("b#1", "contradicts"))
    (claim,) = draw_online_claims(_evidence(), FakeLLM(_reply(only_against))).evidence.claims
    assert claim.status == "contradicted"
    unsure = _claim("Retrieval and hallucination rates.", ("a#1", "inconclusive"))
    (claim,) = draw_online_claims(_evidence(), FakeLLM(_reply(unsure))).evidence.claims
    assert claim.status == "insufficient_evidence"


def test_the_model_cannot_choose_the_status() -> None:
    proposal = _claim("Retrieval reduced hallucination rates.", ("a#1", "contradicts"))
    proposal["status"] = "supported"
    (claim,) = draw_online_claims(_evidence(), FakeLLM(_reply(proposal))).evidence.claims
    assert claim.status == "contradicted"


def test_a_citation_to_an_excerpt_that_does_not_exist_is_dropped() -> None:
    fabricated = _claim("Retrieval reduced hallucination rates.", ("zzz#9", "supports"))
    mixed = _claim(
        "Retrieval reduced hallucination rates.", ("zzz#9", "supports"), ("a#1", "supports")
    )
    drawn = draw_online_claims(_evidence(), FakeLLM(_reply(fabricated)))
    assert drawn.evidence.claims == ()
    assert "no citation names a retrieved excerpt" in drawn.dropped[0]
    (claim,) = draw_online_claims(_evidence(), FakeLLM(_reply(mixed))).evidence.claims
    assert [c.excerpt_id for c in claim.citations] == ["a#1"]


def test_an_unknown_stance_is_dropped() -> None:
    odd = _claim("Retrieval reduced hallucination rates.", ("a#1", "strongly agrees"))
    drawn = draw_online_claims(_evidence(), FakeLLM(_reply(odd)))
    assert drawn.evidence.claims == () and len(drawn.dropped) == 1


def test_a_claim_whose_words_are_not_in_the_cited_excerpt_is_dropped() -> None:
    invented = _claim("Caffeine consumption lowers cholesterol markers.", ("a#1", "supports"))
    drawn = draw_online_claims(_evidence(), FakeLLM(_reply(invented)))
    assert drawn.evidence.claims == ()
    assert "not found in the excerpts it cites" in drawn.dropped[0]


def test_one_bad_proposal_does_not_discard_the_good_ones() -> None:
    good = _claim("Retrieval reduced hallucination rates.", ("a#1", "supports"))
    bad = _claim("Totally unrelated astronomy statement.", ("a#1", "supports"))
    drawn = draw_online_claims(_evidence(), FakeLLM(_reply(bad, good, "not an object")))
    assert [c.text for c in drawn.evidence.claims] == ["Retrieval reduced hallucination rates."]
    assert len(drawn.dropped) == 2


def test_duplicate_overlong_and_excess_claims_are_bounded() -> None:
    text = "Retrieval reduced hallucination rates."
    same = _claim(text, ("a#1", "supports"))
    long_claim = _claim("retrieval hallucination " * 40, ("a#1", "supports"))
    assert len(long_claim["claim"]) > MAX_CLAIM_CHARS
    drawn = draw_online_claims(_evidence(), FakeLLM(_reply(same, same, long_claim)))
    assert len(drawn.evidence.claims) == 1 and len(drawn.dropped) == 2
    many = [
        _claim(f"Retrieval reduced hallucination rates variant {word}.", ("a#1", "supports"))
        for word in ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf")
    ]
    drawn = draw_online_claims(_evidence(), FakeLLM(_reply(*many)))
    assert len(drawn.evidence.claims) == MAX_DRAWN_CLAIMS
    assert len(drawn.dropped) == len(many) - MAX_DRAWN_CLAIMS


def test_fenced_or_chatty_model_output_is_still_read() -> None:
    body = _reply(_claim("Retrieval reduced hallucination rates.", ("a#1", "supports")))
    drawn = draw_online_claims(_evidence(), FakeLLM(f"Sure! ```json\n{body}\n``` Done."))
    assert len(drawn.evidence.claims) == 1


@pytest.mark.parametrize("reply", ["no list here", "[not json]", "{}", ""])
def test_unreadable_output_raises_instead_of_inventing_claims(reply: str) -> None:
    with pytest.raises(ClaimDrawingError):
        draw_online_claims(_evidence(), FakeLLM(reply))


def test_a_model_failure_propagates() -> None:
    with pytest.raises(LocalLLMError):
        draw_online_claims(_evidence(), FakeLLM(LocalLLMError("offline")))


def test_core_claims_are_kept_and_nothing_to_read_never_calls_the_model() -> None:
    core = OnlineClaim("c1", "Core says so.", "supported", (OnlineCitation("a#1", "supports"),))
    llm = FakeLLM(_reply())
    assert draw_online_claims(_evidence((core,)), llm).evidence.claims == (core,)
    empty = ContentCheckedOnlineEvidence("Q?", (), (), ())
    assert draw_online_claims(empty, llm).evidence is empty
    assert llm.prompts == []


def test_the_prompt_names_the_question_and_each_excerpt_id_and_demands_json() -> None:
    prompt = build_claim_prompt(_evidence())
    assert "Does retrieval augmented generation reduce hallucination?" in prompt
    assert "[a#1]" in prompt and "[b#1]" in prompt and "JSON array only" in prompt


def test_drawn_claims_flow_into_a_cited_report() -> None:
    good = _claim("Retrieval reduced hallucination rates.", ("a#1", "supports"))
    evidence = draw_online_claims(_evidence(), FakeLLM(_reply(good))).evidence
    report = build_online_research_report(evidence, search_run_id="run-1")
    assert report.research_state == "partial_answer"
    assert report.conclusion_rows[0].supporting_evidence_ids == ("a#1",)
    assert report.conclusion_rows[0].certainty.value == "unavailable"


def _stub_core(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake(question: str, **kwargs: Any) -> OnlineResearchEvidenceResult:
        calls.append(question)
        return OnlineResearchEvidenceResult(_evidence(), "run-9")

    monkeypatch.setattr(cli, "online_research_evidence", fake)
    return calls


def _stub_model(monkeypatch: pytest.MonkeyPatch, reply: str | Exception) -> list[tuple[str, str]]:
    made: list[tuple[str, str]] = []

    def factory(*, model: str, host: str) -> FakeLLM:
        made.append((model, host))
        return FakeLLM(reply)

    monkeypatch.setattr(cli, "OllamaLLM", factory)
    return made


def test_cli_without_the_flag_draws_nothing_and_needs_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_core(monkeypatch)
    made = _stub_model(monkeypatch, _reply())
    result = CliRunner().invoke(app, ["online-report", "Q?"])
    assert result.exit_code == 0 and made == []
    assert json.loads(result.stdout)["conclusion_rows"] == []


def test_cli_draw_claims_needs_a_model_and_does_not_touch_the_network_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("KE_AI_LLM_MODEL", raising=False)
    calls = _stub_core(monkeypatch)
    result = CliRunner().invoke(app, ["online-report", "Q?", "--draw-claims"])
    assert result.exit_code == 1 and calls == [] and result.stdout == ""


def test_cli_draw_claims_reports_cited_claims_and_discloses_what_was_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_core(monkeypatch)
    good = _claim("Retrieval reduced hallucination rates.", ("a#1", "supports"))
    bad = _claim("Totally unrelated astronomy statement.", ("a#1", "supports"))
    made = _stub_model(monkeypatch, _reply(good, bad))
    result = CliRunner().invoke(
        app, ["online-report", "Q?", "--draw-claims", "--llm-model", "m1", "--ollama-host", "h"]
    )
    assert result.exit_code == 0 and made == [("m1", "h")]
    payload = json.loads(result.stdout)
    assert payload["conclusion_rows"][0]["conclusion"].startswith("[supported]")
    assert DRAWN_CLAIMS_LIMITATION in payload["limitations"]
    assert any(m.startswith("Model proposal 2") for m in payload["missing_evidence"])


@pytest.mark.parametrize(
    "reply", [LocalLLMError("Ollama is not running"), "I cannot help with that"]
)
def test_cli_model_failure_writes_no_report(
    monkeypatch: pytest.MonkeyPatch, reply: str | Exception
) -> None:
    _stub_core(monkeypatch)
    _stub_model(monkeypatch, reply)
    result = CliRunner().invoke(app, ["online-report", "Q?", "--draw-claims", "--llm-model", "m"])
    assert result.exit_code == 1 and result.stdout == ""


@pytest.mark.parametrize(
    "bad_citation",
    [
        {"excerpt_id": [], "stance": "supports"},
        {"excerpt_id": "a#1", "stance": {}},
        {"excerpt_id": {"x": 1}, "stance": ["supports"]},
        {"excerpt_id": None, "stance": None},
        "a#1",
    ],
)
def test_a_malformed_citation_is_dropped_without_aborting_the_other_proposals(
    bad_citation: Any,
) -> None:
    broken = {"claim": "Retrieval reduced hallucination rates.", "citations": [bad_citation]}
    good = _claim("Retrieval reduced hallucination rates overall.", ("a#1", "supports"))
    drawn = draw_online_claims(_evidence(), FakeLLM(_reply(broken, good)))
    assert [c.text for c in drawn.evidence.claims] == [
        "Retrieval reduced hallucination rates overall."
    ]
    assert drawn.dropped == ("proposal 1: no citation names a retrieved excerpt",)


def test_the_report_credits_drawn_claims_to_the_model_not_to_core() -> None:
    good = _claim("Retrieval reduced hallucination rates.", ("a#1", "supports"))
    evidence = draw_online_claims(_evidence(), FakeLLM(_reply(good))).evidence
    report = build_online_research_report(
        evidence, search_run_id="r", model_drawn_claims_note=DRAWN_CLAIMS_LIMITATION
    )
    assert report.limitations[0] == DRAWN_CLAIMS_LIMITATION
    assert not any("no LLM synthesis" in text for text in report.limitations)
    rationale = report.conclusion_rows[0].certainty_rationale
    assert "Core recorded" not in rationale and "A local model proposed" in rationale


def test_without_the_note_the_report_still_credits_core() -> None:
    claim = OnlineClaim("c1", "A claim.", "supported", (OnlineCitation("a#1", "supports"),))
    report = build_online_research_report(_evidence((claim,)), search_run_id="r")
    assert "no LLM synthesis" in report.limitations[0]
    assert "Core recorded" in report.conclusion_rows[0].certainty_rationale


def test_cli_drawn_claims_report_has_one_provenance_limitation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_core(monkeypatch)
    good = _claim("Retrieval reduced hallucination rates.", ("a#1", "supports"))
    _stub_model(monkeypatch, _reply(good))
    result = CliRunner().invoke(app, ["online-report", "Q?", "--draw-claims", "--llm-model", "m"])
    payload = json.loads(result.stdout)
    assert payload["limitations"].count(DRAWN_CLAIMS_LIMITATION) == 1
    assert not any("no LLM synthesis" in t for t in payload["limitations"])
    assert "Core recorded" not in payload["conclusion_rows"][0]["certainty_rationale"]


def test_cli_when_the_model_draws_nothing_the_report_stays_a_core_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_core(monkeypatch)
    _stub_model(monkeypatch, _reply())
    result = CliRunner().invoke(app, ["online-report", "Q?", "--draw-claims", "--llm-model", "m"])
    payload = json.loads(result.stdout)
    assert DRAWN_CLAIMS_LIMITATION in payload["limitations"]
    assert any("no LLM synthesis" in t for t in payload["limitations"])
