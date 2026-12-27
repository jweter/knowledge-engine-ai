from __future__ import annotations

import dataclasses
import json
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from knowledge_engine_ai.copilot.discovery_policy import DiscoveryAugmentationResult
from knowledge_engine_ai.copilot.grounded_completion import (
    AcquisitionRouteResult,
    GroundedCompletionResult,
)
from knowledge_engine_ai.copilot.intent import ISAValidationResult
from knowledge_engine_ai.copilot.progress_report import ResearchProgressStage
from knowledge_engine_ai.copilot.stage_updates import ResearchStageUpdate
from knowledge_engine_ai.ke_client import (
    FederatedCandidateSummary,
    FederatedDiscoveryResult,
    FederatedProviderStatus,
)
from knowledge_engine_ai.models import EvidenceReport, parse_evidence_report
from knowledge_engine_ai.orchestrator.close_gate import SessionCloseResult
from knowledge_engine_ai.orchestrator.observability import EventTrace, SessionTrace
from knowledge_engine_ai.orchestrator.parallel_retrieval import (
    ParallelRetrievalResult,
    RetrievalBranchResult,
)
from knowledge_engine_ai.orchestrator.workflow import WorkflowResult
from knowledge_engine_ai.research_pipeline_benchmark import (
    BENCHMARK_SCHEMA_VERSION,
    ResearchBenchmarkRun,
    build_research_benchmark_run,
    compute_evidence_store_revision,
    execute_research_benchmark,
)
from knowledge_engine_ai.sessions.models import SessionStatus

QUESTION = (
    "In healthy adults, does listening to music during exercise improve endurance "
    "performance compared with exercising without music?"
)


@dataclass(frozen=True)
class _Result:
    session_id: str
    question: str
    workflow: WorkflowResult
    discovery: DiscoveryAugmentationResult | None
    grounded_completion: GroundedCompletionResult | None
    close_result: SessionCloseResult
    trace: SessionTrace
    narrative_releaseable: bool
    used_reretrieved_evidence: bool


def _report() -> EvidenceReport:
    return parse_evidence_report(
        {
            "schema_version": 1,
            "question": QUESTION,
            "sources_path": "sources.csv",
            "evidence_path": "evidence.jsonl",
            "evidence_summary": {
                "total": 1,
                "draft": 0,
                "reviewed": 1,
                "needs_revision": 0,
                "rejected": 0,
                "unspecified": 0,
                "readiness_note": "ready",
            },
            "papers": [
                {
                    "rank": 1,
                    "paper_id": 12,
                    "title": "Music and endurance",
                    "authors": "A. Researcher",
                    "year": "2024",
                    "journal": "Exercise Journal",
                    "doi": "10.1000/music-endurance",
                    "source_url": "https://example.org/paper",
                    "license_type": "CC BY",
                    "metadata_source": "sources.csv",
                    "retrieval_score": -1.0,
                    "retrieval_snippet": "Music improved time to exhaustion.",
                    "why_matched": "matched",
                    "citation": "A. Researcher (2024)",
                    "evidence_records": [
                        {
                            "evidence_record_id": "ev-music-1",
                            "claim_text": "Music improved time to exhaustion.",
                            "evidence_direction": "supports",
                        }
                    ],
                }
            ],
            "disclaimer": "retrieval plus recorded evidence only",
        }
    )


def _workflow(
    *,
    indexed_ids: tuple[str, ...],
    primary_cache_hit: bool = False,
    contradiction_cache_hit: bool = False,
) -> WorkflowResult:
    primary = RetrievalBranchResult(
        query=QUESTION, report=None, error=None, cache_hit=primary_cache_hit
    )
    contradiction = RetrievalBranchResult(
        query=f"{QUESTION} contradiction",
        report=None,
        error=None,
        cache_hit=contradiction_cache_hit,
    )
    parallel = ParallelRetrievalResult(
        question=QUESTION,
        primary=primary,
        contradiction=contradiction,
        external_discovery_result=None,
        external_discovery_error=None,
        primary_evidence_record_ids=frozenset(indexed_ids),
        contradiction_evidence_record_ids=frozenset(),
        contradiction_only_evidence_record_ids=frozenset(),
    )
    return WorkflowResult(
        session_id="session-music",
        question=QUESTION,
        evidence_report=None,
        parallel_retrieval=parallel,
        steps=(),
    )


def _discovery() -> DiscoveryAugmentationResult:
    federated = FederatedDiscoveryResult(
        search_run_id="search-run-music",
        query_text=QUESTION,
        completeness="partial",
        provider_statuses=(
            FederatedProviderStatus(
                provider="pubmed",
                outcome="success",
                attempted=True,
                result_count=4,
                reason=None,
            ),
            FederatedProviderStatus(
                provider="semantic_scholar",
                outcome="failed",
                attempted=True,
                result_count=0,
                reason="rate limited",
            ),
        ),
        candidates=(
            FederatedCandidateSummary(
                canonical_id="doi:10.1000/music-endurance",
                title="Music and endurance",
                doi="10.1000/music-endurance",
                publication_year=2024,
                providers=("pubmed",),
            ),
            FederatedCandidateSummary(
                canonical_id="pmid:12345",
                title="Exercise music trial",
                doi=None,
                publication_year=2021,
                providers=("pubmed",),
            ),
        ),
        provider_disagreements=None,
        search_run_created_at="2026-08-28T11:00:00Z",
    )
    return DiscoveryAugmentationResult(
        triggered=True,
        trigger_reason="insufficient_evidence_record_coverage",
        evidence_record_coverage=0,
        federated_discovery=federated,
        federated_discovery_attempted=True,
        acquisition_plan_attempted=True,
    )


def _completion(*, reuse: bool = False) -> GroundedCompletionResult:
    return GroundedCompletionResult(
        attempted=True,
        search_run_id="search-run-music",
        research_question_id="rq-music",
        already_indexed_paper_ids=(12,) if reuse else (),
        acquisition_routes=(
            AcquisitionRouteResult(
                route="pmc_oa",
                candidate_ids=("doi:10.1000/music-endurance",),
                attempted=True,
                paper_ids=(12,),
                import_run_id="import-1",
                persisted_count=0 if reuse else 1,
                reused_count=1 if reuse else 0,
            ),
        ),
        paper_ids=(12,),
        draft_item_count=3,
        classified_item_count=2,
        staged_record_ids=("ev-music-1",),
        grounded_record_ids=("ev-music-1",),
        promoted_record_ids=("ev-music-1",),
        reretrieval_report=_report(),
    )


def _trace() -> SessionTrace:
    events = (
        EventTrace(
            event_id="retrieval",
            workflow_node="retrieval_and_evidence_intelligence",
            executor_type="deterministic_tool",
            tool_name="ke evidence-report",
            model_name=None,
            succeeded=True,
            duration_ms=200,
            notes=None,
            source_ids=(),
        ),
        EventTrace(
            event_id="contradiction",
            workflow_node="contradiction_oriented_retrieval",
            executor_type="deterministic_tool",
            tool_name="ke evidence-report",
            model_name=None,
            succeeded=True,
            duration_ms=200,
            notes=None,
            source_ids=(),
        ),
        EventTrace(
            event_id="discovery",
            workflow_node="federated_discovery",
            executor_type="deterministic_tool",
            tool_name="ke federated-discover",
            model_name=None,
            succeeded=True,
            duration_ms=500,
            notes=None,
            source_ids=(),
        ),
        EventTrace(
            event_id="acquisition",
            workflow_node="grounded_acquisition",
            executor_type="deterministic_tool",
            tool_name="ke general-question-acquire-pmc",
            model_name=None,
            succeeded=True,
            duration_ms=700,
            notes=None,
            source_ids=(),
        ),
        EventTrace(
            event_id="extraction",
            workflow_node="grounded_extraction",
            executor_type="deterministic_tool",
            tool_name="ke evidence-review-automate",
            model_name=None,
            succeeded=True,
            duration_ms=900,
            notes=None,
            source_ids=(),
        ),
        EventTrace(
            event_id="reretrieval",
            workflow_node="grounded_reretrieval",
            executor_type="deterministic_tool",
            tool_name="ke evidence-report",
            model_name=None,
            succeeded=True,
            duration_ms=250,
            notes=None,
            source_ids=("ev-music-1",),
        ),
        EventTrace(
            event_id="synthesis",
            workflow_node="synthesis",
            executor_type="local_llm",
            tool_name=None,
            model_name="test-model",
            succeeded=True,
            duration_ms=300,
            notes=None,
            source_ids=("ev-music-1",),
        ),
    )
    return SessionTrace(
        session_id="session-music",
        question=QUESTION,
        events=events,
        failed_events=(),
        total_duration_ms=sum(event.duration_ms or 0 for event in events),
        evidence_record_ids=("ev-music-1",),
    )


def _close() -> SessionCloseResult:
    return SessionCloseResult(
        session_id="session-music",
        status=SessionStatus.COMPLETED,
        validation=ISAValidationResult(complete=True, unresolved_required_criteria=()),
    )


def _result(*, reuse: bool = False) -> _Result:
    return _Result(
        session_id="session-music",
        question=QUESTION,
        workflow=_workflow(indexed_ids=()),
        discovery=_discovery(),
        grounded_completion=_completion(reuse=reuse),
        close_result=_close(),
        trace=_trace(),
        narrative_releaseable=True,
        used_reretrieved_evidence=True,
    )


def test_benchmark_projects_research_funnel_and_bottleneck_report() -> None:
    run = build_research_benchmark_run(
        _result(),
        scenario_id="fresh-music-endurance",
        run_number=1,
        run_temperature="cold",
        wall_clock_duration_ms=3100,
        evidence_store_revision="sha256:before",
    )

    assert run.schema_version == BENCHMARK_SCHEMA_VERSION
    assert run.final_state.state.value == "provider_degraded"
    assert run.used_reretrieved_evidence is True
    assert run.funnel.provider_attempt_count == 2
    assert run.funnel.provider_degraded_count == 1
    assert run.funnel.discovery_candidate_count == 2
    assert run.funnel.acquisition_route_attempt_count == 1
    assert run.funnel.persisted_paper_count == 1
    assert run.funnel.promoted_evidence_record_count == 1
    assert run.funnel.reretrieval_attempt_count == 1
    assert run.known_time_to_first_grounded_information_ms == 2550
    assert run.bottleneck_report.slowest_stage is not None
    assert run.bottleneck_report.slowest_stage.value == "extraction_promotion"


def test_repeat_suite_reports_speedup_and_reuse() -> None:
    warm = _result(reuse=True)
    warm = dataclasses.replace(
        warm,
        session_id="warm-session",
        workflow=dataclasses.replace(warm.workflow, session_id="warm-session"),
        trace=dataclasses.replace(warm.trace, session_id="warm-session"),
        close_result=dataclasses.replace(warm.close_result, session_id="warm-session"),
    )
    results = iter((_result(), warm))
    ticks = iter((10.0, 14.0, 20.0, 22.0))

    suite = execute_research_benchmark(
        QUESTION,
        scenario_id="fresh-music-endurance",
        run_once=lambda question: next(results),
        repeats=2,
        evidence_store_revision=lambda: "sha256:test",
        clock=lambda: next(ticks),
    )

    assert [run.run_temperature for run in suite.runs] == ["cold", "warm"]
    assert [run.session_id for run in suite.runs] == ["session-music", "warm-session"]
    assert [run.wall_clock_duration_ms for run in suite.runs] == [4000, 2000]
    assert suite.repeat_speedup_ratio == 2.0
    assert suite.warm_run_reuse_observed is True
    assert suite.runs[1].funnel.reuse_hit is True
    assert suite.to_dict()["run_count"] == 2


def test_benchmark_reports_per_branch_indexed_retrieval_cache_hits() -> None:
    result = _result()
    cached_result = dataclasses.replace(
        result,
        workflow=_workflow(
            indexed_ids=(),
            primary_cache_hit=True,
            contradiction_cache_hit=True,
        ),
    )

    run = build_research_benchmark_run(
        cached_result,
        scenario_id="fresh-music-endurance",
        run_number=2,
        run_temperature="warm",
        wall_clock_duration_ms=1200,
    )

    assert run.funnel.primary_indexed_retrieval_cache_hit is True
    assert run.funnel.contradiction_indexed_retrieval_cache_hit is True
    assert run.funnel.reuse_hit is True


def test_unknown_or_untimed_grounded_stage_keeps_first_information_time_unknown() -> None:
    trace = _trace()
    events = tuple(
        EventTrace(
            event_id=event.event_id,
            workflow_node=event.workflow_node,
            executor_type=event.executor_type,
            tool_name=event.tool_name,
            model_name=event.model_name,
            succeeded=event.succeeded,
            duration_ms=None if event.workflow_node == "grounded_extraction" else event.duration_ms,
            notes=event.notes,
            source_ids=event.source_ids,
        )
        for event in trace.events
    )
    result = _result()
    result = _Result(
        session_id=result.session_id,
        question=result.question,
        workflow=result.workflow,
        discovery=result.discovery,
        grounded_completion=result.grounded_completion,
        close_result=result.close_result,
        trace=SessionTrace(
            session_id=trace.session_id,
            question=trace.question,
            events=events,
            failed_events=(),
            total_duration_ms=sum(event.duration_ms or 0 for event in events),
            evidence_record_ids=trace.evidence_record_ids,
        ),
        narrative_releaseable=result.narrative_releaseable,
        used_reretrieved_evidence=result.used_reretrieved_evidence,
    )

    run = build_research_benchmark_run(
        result,
        scenario_id="fresh-music-endurance",
        run_number=1,
        run_temperature="cold",
        wall_clock_duration_ms=3100,
    )

    assert run.known_time_to_first_grounded_information_ms is None
    assert run.bottleneck_report.timing_complete is False
    assert run.bottleneck_report.untimed_event_ids == ("extraction",)


def test_evidence_revision_is_content_addressed(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text('{"evidence_record_id":"ev-1"}\n', encoding="utf-8")

    first = compute_evidence_store_revision(evidence)
    second = compute_evidence_store_revision(evidence)

    assert first == second
    assert first.startswith("sha256:")
    assert len(first) == len("sha256:") + 64


def test_benchmark_rejects_invalid_execution_contracts() -> None:
    with pytest.raises(ValueError, match="question must be non-blank"):
        execute_research_benchmark(" ", scenario_id="x", run_once=lambda question: _result())

    with pytest.raises(ValueError, match="repeats must be at least 1"):
        execute_research_benchmark(
            QUESTION,
            scenario_id="x",
            run_once=lambda question: _result(),
            repeats=0,
        )


@dataclass(frozen=True)
class _StagedResult(_Result):
    progress_report: object | None = None
    stage_updates: tuple[object, ...] = ()


def _fields(result: _Result) -> dict[str, Any]:
    return {field.name: getattr(result, field.name) for field in dataclasses.fields(result)}


def _staged_result(*, stages: tuple[ResearchProgressStage, ...]) -> _StagedResult:
    base = _result()
    updates = tuple(
        ResearchStageUpdate(
            schema_version=1,
            sequence=index,
            session_id=base.session_id,
            stage=stage,
            elapsed_ms=index * 10,
        )
        for index, stage in enumerate(stages, start=1)
    )
    report = types.SimpleNamespace(progress_stage=stages[-1]) if stages else None
    return _StagedResult(**_fields(base), progress_report=report, stage_updates=updates)


def _run(result: _Result) -> ResearchBenchmarkRun:
    return build_research_benchmark_run(
        result,
        scenario_id="stages",
        run_number=1,
        run_temperature="cold",
        wall_clock_duration_ms=1000,
    )


def test_benchmark_records_the_progress_stage_and_in_flight_stage_sequence() -> None:
    stages = (
        ResearchProgressStage.SEARCHING_INDEXED_EVIDENCE,
        ResearchProgressStage.DISCOVERING_SOURCES,
        ResearchProgressStage.ACQUIRING_SOURCES,
        ResearchProgressStage.VALIDATING_EXTRACTING_EVIDENCE,
        ResearchProgressStage.RERETRIEVING,
        ResearchProgressStage.FINAL_ANSWER,
    )
    run = _run(_staged_result(stages=stages))

    assert run.progress_stage == "final_answer"
    assert run.stage_sequence == tuple(stage.value for stage in stages)
    assert run.stage_update_count == 6


def test_benchmark_without_stage_data_reads_as_not_recorded() -> None:
    run = _run(_result())  # a result predating progress_report / stage_updates

    assert run.progress_stage is None
    assert run.stage_sequence == ()
    assert run.stage_update_count == 0


def test_benchmark_ignores_malformed_stage_entries() -> None:
    result = _StagedResult(
        **_fields(_result()),
        progress_report=types.SimpleNamespace(progress_stage=42),
        stage_updates=(
            types.SimpleNamespace(stage=ResearchProgressStage.RERETRIEVING),
            types.SimpleNamespace(stage=None),
            types.SimpleNamespace(),
        ),
    )
    run = _run(result)

    assert run.progress_stage is None
    assert run.stage_sequence == ("reretrieving",)
    assert run.stage_update_count == 1


def test_stage_fields_round_trip_through_json() -> None:
    stages = (
        ResearchProgressStage.SEARCHING_INDEXED_EVIDENCE,
        ResearchProgressStage.FINAL_ANSWER,
    )
    payload = json.loads(json.dumps(_run(_staged_result(stages=stages)).to_dict()))

    assert payload["progress_stage"] == "final_answer"
    assert payload["stage_sequence"] == ["searching_indexed_evidence", "final_answer"]
    assert payload["stage_update_count"] == 2


def test_default_dict_still_carries_the_stage_keys() -> None:
    payload = _run(_result()).to_dict()

    assert payload["progress_stage"] is None
    assert payload["stage_sequence"] == []
    assert payload["stage_update_count"] == 0


@pytest.mark.parametrize(
    ("indexed", "removed_nodes"),
    [
        (True, {"retrieval_and_evidence_intelligence", "contradiction_oriented_retrieval"}),
        (False, {"grounded_reretrieval"}),
    ],
)
def test_missing_evidence_producing_stage_keeps_first_information_time_unknown(
    indexed: bool, removed_nodes: set[str]
) -> None:
    result = _result()
    if indexed:
        result = dataclasses.replace(
            result,
            workflow=_workflow(indexed_ids=("ev-music-1",)),
            used_reretrieved_evidence=False,
        )
    events = tuple(
        event for event in result.trace.events if event.workflow_node not in removed_nodes
    )
    trace = dataclasses.replace(
        result.trace,
        events=events,
        total_duration_ms=sum(event.duration_ms or 0 for event in events),
    )

    run = _run(dataclasses.replace(result, trace=trace))

    assert run.known_time_to_first_grounded_information_ms is None


def test_partially_timed_stage_keeps_first_information_time_unknown() -> None:
    result = _result()
    events = tuple(
        dataclasses.replace(event, duration_ms=None)
        if event.workflow_node == "contradiction_oriented_retrieval"
        else event
        for event in result.trace.events
    )
    trace = dataclasses.replace(
        result.trace,
        events=events,
        total_duration_ms=sum(event.duration_ms or 0 for event in events),
    )

    run = _run(dataclasses.replace(result, trace=trace))

    assert run.bottleneck_report.untimed_event_ids == ("contradiction",)
    assert run.known_time_to_first_grounded_information_ms is None


def test_untimed_stage_after_first_information_preserves_known_time() -> None:
    result = _result()
    events = tuple(
        dataclasses.replace(event, duration_ms=None)
        if event.workflow_node == "synthesis"
        else event
        for event in result.trace.events
    )
    trace = dataclasses.replace(
        result.trace,
        events=events,
        total_duration_ms=sum(event.duration_ms or 0 for event in events),
    )

    run = _run(dataclasses.replace(result, trace=trace))

    assert run.bottleneck_report.untimed_event_ids == ("synthesis",)
    assert run.known_time_to_first_grounded_information_ms == 2550


@pytest.mark.parametrize(
    ("node", "duration_ms", "before_target", "expected_ms"),
    [
        ("opaque_runtime_step", None, True, None),
        ("opaque_runtime_step", 100, True, 2650),
        ("opaque_runtime_step", None, False, 2550),
        ("acquisition_plan", None, False, 2550),
        ("acquisition_plan", 100, False, 2550),
    ],
)
def test_first_information_timing_uses_recorded_event_order(
    node: str, duration_ms: int | None, before_target: bool, expected_ms: int | None
) -> None:
    result = _result()
    target_index = next(
        i
        for i, event in enumerate(result.trace.events)
        if event.workflow_node == "grounded_reretrieval"
    )
    inserted = dataclasses.replace(
        result.trace.events[0],
        event_id="additional-step",
        workflow_node=node,
        duration_ms=duration_ms,
    )
    index = target_index if before_target else target_index + 1
    events = (*result.trace.events[:index], inserted, *result.trace.events[index:])
    trace = dataclasses.replace(
        result.trace,
        events=events,
        total_duration_ms=sum(event.duration_ms or 0 for event in events),
    )

    run = _run(dataclasses.replace(result, trace=trace))

    assert run.known_time_to_first_grounded_information_ms == expected_ms
    assert run.bottleneck_report.event_count == len(events)


def test_indexed_first_information_counts_both_parallel_branches_once() -> None:
    result = _result()
    setup = dataclasses.replace(
        result.trace.events[0],
        event_id="setup",
        workflow_node="opaque_runtime_step",
        duration_ms=100,
    )
    events = (setup, *result.trace.events)
    trace = dataclasses.replace(
        result.trace,
        events=events,
        total_duration_ms=sum(event.duration_ms or 0 for event in events),
    )
    result = dataclasses.replace(
        result,
        workflow=_workflow(indexed_ids=("ev-music-1",)),
        used_reretrieved_evidence=False,
        trace=trace,
    )

    run = _run(result)

    # 100 ms setup + 200 ms overlapping primary/contradiction retrieval.
    assert run.known_time_to_first_grounded_information_ms == 300
    assert run.bottleneck_report.parallel_overlap_adjustment_ms == 200


@pytest.mark.parametrize(
    ("outcome", "attempted", "expected_degraded"),
    [
        ("success", True, 0),
        ("empty", True, 0),
        ("failed", True, 1),
        ("rate_limited", True, 1),
        ("unavailable", True, 1),
        ("skipped", False, 0),
        ("disabled", False, 0),
    ],
)
def test_benchmark_provider_degradation_matches_core_outcomes(
    outcome: str, attempted: bool, expected_degraded: int
) -> None:
    result = _result()
    discovery = _discovery()
    federated = discovery.federated_discovery
    assert federated is not None
    statuses = (
        federated.provider_statuses[0],
        FederatedProviderStatus(
            provider="semantic_scholar",
            outcome=outcome,
            attempted=attempted,
            result_count=1 if outcome == "success" else 0,
            reason=None if outcome in {"success", "empty"} else "test status",
        ),
    )
    discovery = dataclasses.replace(
        discovery,
        federated_discovery=dataclasses.replace(
            federated,
            provider_statuses=statuses,
            completeness="partial" if expected_degraded else "complete",
        ),
    )

    run = _run(dataclasses.replace(result, discovery=discovery))

    assert run.funnel.provider_attempt_count == (2 if attempted else 1)
    assert run.funnel.provider_degraded_count == expected_degraded
    assert dict(run.funnel.provider_outcomes) == (
        {"success": 2} if outcome == "success" else {"success": 1, outcome: 1}
    )
    assert run.final_state.provider_degraded is bool(expected_degraded)
    assert run.to_dict()["funnel"] == run.funnel.to_dict()


@pytest.mark.parametrize(
    "component",
    ["trace_session", "trace_question", "workflow_session", "workflow_question", "close_session"],
)
def test_benchmark_rejects_mixed_run_identity(component: str) -> None:
    result = _result()
    if component == "trace_session":
        result = dataclasses.replace(
            result, trace=dataclasses.replace(result.trace, session_id="other")
        )
    elif component == "trace_question":
        result = dataclasses.replace(
            result, trace=dataclasses.replace(result.trace, question="Different question")
        )
    elif component == "workflow_session":
        result = dataclasses.replace(
            result, workflow=dataclasses.replace(result.workflow, session_id="other")
        )
    elif component == "workflow_question":
        result = dataclasses.replace(
            result, workflow=dataclasses.replace(result.workflow, question="Different question")
        )
    else:
        result = dataclasses.replace(
            result, close_result=dataclasses.replace(result.close_result, session_id="other")
        )
    with pytest.raises(ValueError, match="benchmark result identity"):
        _run(result)


def test_benchmark_rejects_result_for_different_requested_question() -> None:
    with pytest.raises(ValueError, match="requested benchmark question"):
        execute_research_benchmark(
            "Different question",
            scenario_id="different",
            run_once=lambda question: _result(),
            repeats=1,
        )


def test_benchmark_rejects_reusing_session_as_another_run() -> None:
    result = _result()
    with pytest.raises(ValueError, match="repeated benchmark session"):
        execute_research_benchmark(
            QUESTION,
            scenario_id="fresh-music-endurance",
            run_once=lambda question: result,
        )
