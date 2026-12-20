from __future__ import annotations

import hashlib

import pytest

from knowledge_engine_ai.copilot.online_evidence_adapter import (
    ContentCheckedOnlineEvidence,
    OnlineCitation,
    OnlineClaim,
    OnlineExcerpt,
    OnlineProviderCoverage,
    OnlineSource,
)
from knowledge_engine_ai.copilot.online_report import (
    MAX_REPORT_CLAIMS,
    build_online_research_report,
)
from knowledge_engine_ai.copilot.research_report import ResearchReport


def _src(i: str, status: str = "retrieved") -> OnlineSource:
    ok = status == "retrieved"
    return OnlineSource(
        i, f"https://e.org/{i}", "p", "2026-01-01T00:00:00+00:00", status,
        hashlib.sha256(i.encode()).hexdigest() if ok else None,
        None if ok else "timeout", None,
    )  # fmt: skip


def _ev(
    claims: tuple[OnlineClaim, ...], extra: tuple[OnlineSource, ...] = ()
) -> ContentCheckedOnlineEvidence:
    return ContentCheckedOnlineEvidence(
        "Q?",
        (_src("a"), _src("b")) + extra,
        (OnlineExcerpt("a#1", "a", "x", None, None), OnlineExcerpt("b#1", "b", "y", None, None)),
        claims,
    )


def test_two_source_support_cannot_establish_scientific_certainty() -> None:
    c = OnlineClaim(
        "c1",
        "T",
        "supported",
        (OnlineCitation("a#1", "supports"), OnlineCitation("b#1", "supports")),
    )
    r = build_online_research_report(_ev((c,)), search_run_id="run1")
    row = r.conclusion_rows[0]
    assert row.certainty.value == "unavailable"
    assert "independence" in row.certainty_rationale
    assert row.supporting_evidence_ids == ("a#1", "b#1")
    assert r.research_state == "partial_answer" and r.session_id == "run1"
    assert r.acquired_during_run_evidence_ids == ("a#1", "b#1")
    assert row.missing_direct_evidence


def test_contested_single_source_and_empty_are_disclosed() -> None:
    contested = OnlineClaim(
        "c1",
        "T",
        "contested",
        (OnlineCitation("a#1", "supports"), OnlineCitation("b#1", "contradicts")),
    )
    single = OnlineClaim("c2", "U", "supported", (OnlineCitation("a#1", "supports"),))
    r = build_online_research_report(
        _ev((contested, single), (_src("z", "failed"),)), search_run_id="r"
    )
    assert [x.certainty.value for x in r.conclusion_rows] == ["unavailable", "unavailable"]
    assert r.conclusion_rows[0].contradicting_or_null_evidence_ids == ("b#1",)
    assert r.acquired_during_run_evidence_ids == ("a#1", "b#1")
    only_contra = OnlineClaim("c3", "V", "contradicted", (OnlineCitation("b#1", "contradicts"),))
    assert build_online_research_report(
        _ev((only_contra,)), search_run_id="r"
    ).acquired_during_run_evidence_ids == ("b#1",)
    assert any("Source z failed: timeout" in m for m in r.missing_evidence)
    empty = build_online_research_report(_ev(()), search_run_id="r")
    assert empty.research_state == "insufficient_evidence"
    assert any("no claims" in m for m in empty.missing_evidence)


def test_bounded_and_serializable_and_rejects_blank_run_id() -> None:
    claims = tuple(
        OnlineClaim(f"c{i}", "T", "supported", (OnlineCitation("a#1", "supports"),))
        for i in range(MAX_REPORT_CLAIMS + 3)
    )
    r = build_online_research_report(_ev(claims), search_run_id="r")
    assert len(r.conclusion_rows) == MAX_REPORT_CLAIMS
    assert r.conclusion_rows[0].certainty.value == "unavailable"
    assert any("3 claims omitted" in m for m in r.missing_evidence)
    assert '"schema_version": 1' in r.to_json()
    with pytest.raises(ValueError):
        build_online_research_report(_ev(()), search_run_id=" ")


def _provider_src(i: str, provider: str, status: str = "retrieved") -> OnlineSource:
    base = _src(i, status)
    return OnlineSource(
        base.source_id, base.url, provider, base.retrieved_at, base.status,
        base.content_sha256, base.failure_reason, base.title,
    )  # fmt: skip


def _cov(sources: tuple[OnlineSource, ...]) -> ResearchReport:
    return build_online_research_report(
        ContentCheckedOnlineEvidence("Q?", sources, (), ()), search_run_id="r"
    )


def test_successful_retrieval_does_not_establish_provider_coverage() -> None:
    r = _cov((_provider_src("a", "p1"), _provider_src("b", "p2")))
    assert r.provider_coverage_completeness is None
    assert r.degraded_providers == ()
    assert [s.provider for s in r.provider_statuses] == ["p1", "p2"]
    assert [s.outcome for s in r.provider_statuses] == ["retrieved", "retrieved"]
    assert any("not the attempted-provider ledger" in x for x in r.limitations)


def test_mixed_retrieval_surfaces_degraded_provider_and_missing_evidence() -> None:
    r = _cov((_provider_src("a", "p1"), _provider_src("b", "p2", "failed")))
    assert r.provider_coverage_completeness is None
    assert r.degraded_providers == ("p2",)
    assert any("Source b failed" in m for m in r.missing_evidence)
    assert r.provider_statuses[1].outcome == "failed"
    assert r.provider_statuses[1].reason == "timeout"


def test_all_returned_sources_failed_does_not_establish_search_coverage() -> None:
    r = _cov((_provider_src("a", "p1", "unavailable"),))
    assert r.provider_coverage_completeness is None
    assert r.degraded_providers == ("p1",)


def test_no_provider_data_stays_unavailable_not_fabricated() -> None:
    r = _cov(())
    assert r.provider_coverage_completeness is None
    assert r.degraded_providers == ()
    assert r.provider_statuses == ()
    assert any("unavailable" in x for x in r.limitations)


def test_mixed_results_within_single_provider_preserve_failure() -> None:
    r = _cov((_provider_src("a", "p1"), _provider_src("b", "p1", "failed")))
    assert r.provider_coverage_completeness is None
    assert r.degraded_providers == ("p1",)
    assert r.provider_statuses[0].outcome == "failed"


def test_real_provider_ledger_establishes_completeness_and_degradation() -> None:
    evidence = ContentCheckedOnlineEvidence(
        "Q?",
        (_provider_src("a", "p1"),),
        (OnlineExcerpt("a#1", "a", "x", None, None),),
        (),
        (
            OnlineProviderCoverage("p1", "success", True, 3, 120, None),
            OnlineProviderCoverage("p2", "rate_limited", True, 0, None, "HTTP 429"),
            OnlineProviderCoverage("p3", "skipped", False, 0, None, None),
        ),
        "partial",
    )
    r = build_online_research_report(evidence, search_run_id="r")
    assert r.provider_coverage_completeness == "partial"
    assert r.degraded_providers == ("p2",)
    assert [s.provider for s in r.provider_statuses] == ["p1", "p2", "p3"]
    assert r.provider_statuses[1].reason == "HTTP 429"
    assert not any("not the attempted-provider ledger" in x for x in r.limitations)


def test_real_provider_ledger_without_completeness_notes_it_as_unavailable() -> None:
    evidence = ContentCheckedOnlineEvidence(
        "Q?",
        (),
        (),
        (),
        (OnlineProviderCoverage("p1", "success", True, 1, None, None),),
        None,
    )
    r = build_online_research_report(evidence, search_run_id="r")
    assert r.provider_coverage_completeness is None
    assert r.degraded_providers == ()
    assert any("completeness unavailable" in x for x in r.limitations)


def test_duplicate_content_does_not_promote_certainty() -> None:
    from dataclasses import replace

    claim = OnlineClaim(
        "c1",
        "T",
        "supported",
        (OnlineCitation("a#1", "supports"), OnlineCitation("b#1", "supports")),
    )
    evidence = _ev((claim,))
    duplicate = replace(evidence.sources[1], content_sha256=evidence.sources[0].content_sha256)
    evidence = replace(evidence, sources=(evidence.sources[0], duplicate))
    row = build_online_research_report(evidence, search_run_id="r").conclusion_rows[0]
    assert row.certainty.value == "unavailable"
    assert row.supporting_evidence_ids == ("a#1", "b#1")


def test_duplicate_citations_are_not_counted_twice_per_stance() -> None:
    claim = OnlineClaim(
        "c1",
        "Conflicting evidence",
        "contested",
        (
            OnlineCitation("a#1", "supports"),
            OnlineCitation("a#1", "supports"),
            OnlineCitation("b#1", "contradicts"),
            OnlineCitation("b#1", "contradicts"),
            OnlineCitation("b#1", "inconclusive"),
        ),
    )
    report = build_online_research_report(_ev((claim,)), search_run_id="r")
    row = report.conclusion_rows[0]
    assert row.supporting_evidence_ids == ("a#1",)
    assert row.contradicting_or_null_evidence_ids == ("b#1",)
    assert report.acquired_during_run_evidence_ids == ("a#1", "b#1")


def test_same_excerpt_cited_as_both_supports_and_contradicts_is_rejected() -> None:
    # A single excerpt cannot simultaneously be the cited support and the cited
    # counter-evidence for one claim; that is a malformed citation, not a
    # legitimate "contested" claim (which cites two *different* excerpts).
    claim = OnlineClaim(
        "c1",
        "Conflicting stance on the same excerpt",
        "contested",
        (OnlineCitation("a#1", "supports"), OnlineCitation("a#1", "contradicts")),
    )
    with pytest.raises(ValueError, match="both supporting and contradicting"):
        build_online_research_report(_ev((claim,)), search_run_id="r")


def test_bottom_line_distinguishes_retrieval_from_citation_support() -> None:
    claim = OnlineClaim("c1", "T", "supported", (OnlineCitation("a#1", "supports"),))
    report = build_online_research_report(_ev((claim,)), search_run_id="r")
    assert "1 of 1 claims marked supported" in report.bottom_line
    assert "2 of 2 sources retrieved" in report.bottom_line


def test_report_distinguishes_four_claim_states_without_inventing_certainty() -> None:
    support = OnlineCitation("a#1", "supports")
    counter = OnlineCitation("b#1", "contradicts")
    neutral = OnlineCitation("a#1", "inconclusive")
    claims = (
        OnlineClaim("s", "Support", "supported", (support,)),
        OnlineClaim("m", "Mixed", "contested", (support, counter)),
        OnlineClaim("c", "Counter", "contradicted", (counter,)),
        OnlineClaim("u", "Unknown", "insufficient_evidence", (neutral,)),
        OnlineClaim("n", "None", "insufficient_evidence", ()),
    )
    report = build_online_research_report(_ev(claims), search_run_id="r")
    assert "1 of 4 claims marked supported" in report.bottom_line
    assert "1 contested, 1 contradicted, 1 insufficient evidence" in report.bottom_line
    assert all(row.certainty.value == "unavailable" for row in report.conclusion_rows)
    assert "both supporting and contradicting" in report.conclusion_rows[1].certainty_rationale
    assert "without supporting" in report.conclusion_rows[2].certainty_rationale
    assert "neither supporting nor contradicting" in report.conclusion_rows[3].certainty_rationale
    assert report.conclusion_rows[3].contradicting_or_null_evidence_ids == ("a#1",)
    assert any("Claim u:" in gap for gap in report.missing_evidence)
    assert any("Claim n: no excerpt was cited" in gap for gap in report.missing_evidence)
    assert all(row.question_dimension != "n" for row in report.conclusion_rows)
    assert not any("Claim m:" in gap for gap in report.missing_evidence)


def test_uncited_factual_claim_is_disclosed_without_releasing_its_text() -> None:
    claim = OnlineClaim(
        "uncited", "A one-year trial proves this effect.", "insufficient_evidence", ()
    )
    report = build_online_research_report(_ev((claim,)), search_run_id="r")
    assert report.conclusion_rows == ()
    assert "A one-year trial" not in report.to_json()
    assert any("Claim uncited: no excerpt was cited" in gap for gap in report.missing_evidence)
    assert report.research_state == "insufficient_evidence"


def test_contested_evidence_alone_does_not_upgrade_answer_state() -> None:
    claim = OnlineClaim(
        "c",
        "Mixed",
        "contested",
        (OnlineCitation("a#1", "supports"), OnlineCitation("b#1", "contradicts")),
    )
    report = build_online_research_report(_ev((claim,)), search_run_id="r")
    assert report.research_state == "insufficient_evidence"
    assert "1 contested" in report.bottom_line
    assert report.conclusion_rows[0].certainty.value == "unavailable"
