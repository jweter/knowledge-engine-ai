"""`ke-ai` -- Knowledge Engine AI's CLI. Retrieval + Evidence Intelligence.

Every retrieval and Evidence Intelligence line printed traces back to a
real `ke evidence-report`/`ke evidence-intelligence` field. `--synthesize`
is the one opt-in exception: a local, offline LLM narrates that same
already-computed evidence into a paragraph -- see `docs/ai_design.md`'s
"Decision: local LLM" section and `knowledge_engine_ai/synthesis.py`.

`research` (AI-O12) is a second, separate path: it runs the full composed
orchestrator -- durable session, parallel retrieval, Skeptic-verified
synthesis, ISA close gate, full trace -- rather than `ask`'s direct
retrieval-plus-narration call. See
`knowledge_engine_ai/copilot/run_research_question.py`.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape

from knowledge_engine_ai.copilot.citation_provenance import build_citation_provenance_index
from knowledge_engine_ai.copilot.discovery_policy import (
    DiscoveryAugmentationResult,
    DiscoveryPolicyError,
    FederatedDiscoveryPolicy,
)
from knowledge_engine_ai.copilot.online_claims import (
    DRAWN_CLAIMS_LIMITATION,
    draw_online_claims,
)
from knowledge_engine_ai.copilot.online_report import build_online_research_report
from knowledge_engine_ai.copilot.research_freshness import (
    DEFAULT_MAX_AGE_SECONDS,
    AnswerFreshness,
    CandidateFreshnessDiff,
    NarrativeFreshnessTriggerResult,
    NarrativeTouchingFlip,
    RerunRecommendation,
    ResearchFreshnessError,
    apply_narrative_touching_flips,
    assess_rerun_need,
    build_answer_freshness,
    crosswalk_publication_status_flips,
    diff_candidate_snapshots,
    session_retrieval_dois,
)
from knowledge_engine_ai.copilot.run_research_question import (
    ResearchQuestionResult,
    run_research_question,
)
from knowledge_engine_ai.execution import ExecutionBudget
from knowledge_engine_ai.ke_client import (
    CitationSnowballResult,
    FederatedCoverageReportResult,
    FederatedDiscoveryResult,
    KeCommandError,
    citation_snowball,
    enriched_evidence_report,
    federated_coverage_report,
    federated_discover,
    federated_discover_history,
    online_research_evidence,
)
from knowledge_engine_ai.llm import DEFAULT_OLLAMA_HOST, LocalLLMError, OllamaLLM
from knowledge_engine_ai.models import EvidenceReport
from knowledge_engine_ai.orchestrator.observability import render_session_trace
from knowledge_engine_ai.sessions.models import ResearchEvent
from knowledge_engine_ai.sessions.repository import SessionRepository, new_connection
from knowledge_engine_ai.synthesis import synthesize_answer

app = typer.Typer(add_completion=False)
console = Console()


# Without this empty callback, Typer collapses a single-command app so
# `ask` gets swallowed as the QUESTION argument instead of staying a
# subcommand name. Keep it once a second command is added.
@app.callback()
def _callback() -> None:
    pass


QuestionArgument = Annotated[str, typer.Argument(help="Natural-language research question.")]
SourcesOption = Annotated[
    Path,
    typer.Option("--sources", help="Corpus sources.csv metadata overlay.", exists=True),
]
EvidenceOption = Annotated[
    Path,
    typer.Option("--evidence", help="Evidence records JSONL file.", exists=True),
]
LimitOption = Annotated[int, typer.Option("--limit", "-n", min=1, max=100)]
FormatOption = Annotated[
    str,
    typer.Option("--format", help="Output format: 'text' (default) or 'json'."),
]
SynthesizeOption = Annotated[
    bool,
    typer.Option(
        "--synthesize",
        help=(
            "Have a local, offline LLM (served by Ollama) narrate the retrieved evidence into "
            "one grounded paragraph, citing each evidence_record_id. Requires --llm-model or "
            "KE_AI_LLM_MODEL. Off by default: real inference, not free."
        ),
    ),
]
LlmModelOption = Annotated[
    str | None,
    typer.Option(
        "--llm-model",
        help=(
            "Ollama model name for --synthesize, e.g. 'qwen2.5:1.5b' or 'qwen3:8b' "
            "(must already be pulled: `ollama pull <name>`). Falls back to KE_AI_LLM_MODEL "
            "if not given."
        ),
    ),
]
OllamaHostOption = Annotated[
    str | None,
    typer.Option(
        "--ollama-host",
        help=f"Ollama server URL. Falls back to KE_AI_OLLAMA_HOST, then {DEFAULT_OLLAMA_HOST}.",
    ),
]
BroadenSearchOnGapOption = Annotated[
    bool,
    typer.Option(
        "--broaden-search-on-gap",
        help=(
            "Opt in to AI-FRD-3/AI-FRD-4: when corpus retrieval finds thin evidence "
            "coverage, autonomously run one bounded federated-discovery search and "
            "one bounded citation-snowball expansion via Core, recorded as durable "
            "session events. Requires --discovery-ledger-root. Off by default -- see "
            "docs/roadmap/federated_discovery_orchestration_adoption.md. Discovered "
            "candidates are never treated as Evidence Records or cited in the "
            "narrative; provider count is never treated as evidence quality."
        ),
    ),
]
DiscoveryLedgerRootOption = Annotated[
    Path | None,
    typer.Option(
        "--discovery-ledger-root",
        help=(
            "Directory Core's federated-discovery/citation-snowball run ledgers "
            "persist to. Required when --broaden-search-on-gap is set."
        ),
    ),
]
SessionDbOption = Annotated[
    Path | None,
    typer.Option(
        "--session-db",
        help=(
            "SQLite database path for durable Research Copilot sessions. Falls back to "
            "KE_AI_SESSION_DB_PATH, then './research_sessions.db' in the current directory."
        ),
    ),
]
TimeoutSecondsOption = Annotated[
    float | None,
    typer.Option(
        "--timeout-seconds",
        min=0.0,
        help=(
            "Overall wall-clock execution budget for retrieval, discovery, and grounded "
            "completion before synthesis draws on the same deadline. Unset means unbounded, "
            "matching prior behavior."
        ),
    ),
]
MinSynthesisSecondsOption = Annotated[
    float | None,
    typer.Option(
        "--min-synthesis-seconds",
        min=0.0,
        help=(
            "BT-4 (issue #87): reserve at least this many seconds of --timeout-seconds for "
            "synthesis, so a cold or slow upstream run cannot consume the entire budget and "
            "leave synthesis with none. Requires --timeout-seconds."
        ),
    ),
]


DiscoveryQueryArgument = Annotated[
    str, typer.Argument(help="Provider-neutral free-text discovery query.")
]
LedgerRootOption = Annotated[
    Path,
    typer.Option(
        "--ledger-root",
        help="Directory Core's federated search-run ledger persists JSON run records to.",
    ),
]
DiscoveryProvidersOption = Annotated[
    str | None,
    typer.Option(
        "--providers",
        help=(
            "Comma-separated provider subset (e.g. 'pubmed,openalex'). "
            "Defaults to every provider Core has configured."
        ),
    ),
]
OpenAlexApiKeyOption = Annotated[
    str | None,
    typer.Option(
        "--openalex-api-key",
        envvar="KE_AI_OPENALEX_API_KEY",
        help="Optional OpenAlex API key, forwarded to `ke federated-discover`.",
    ),
]
SemanticScholarApiKeyOption = Annotated[
    str | None,
    typer.Option(
        "--semantic-scholar-api-key",
        envvar="KE_AI_SEMANTIC_SCHOLAR_API_KEY",
        help="Optional Semantic Scholar API key, forwarded to `ke federated-discover`.",
    ),
]


SnowballSeedsOption = Annotated[
    str,
    typer.Option(
        "--seeds",
        help=(
            "Comma-separated seed identifiers (Semantic Scholar paper ID, DOI, "
            "arXiv ID, or PMID -- anything the provider's own lookup accepts)."
        ),
    ),
]
SnowballLedgerRootOption = Annotated[
    Path,
    typer.Option(
        "--ledger-root",
        help="Directory Core's citation-snowball ledger persists JSON run records to.",
    ),
]
SnowballProviderOption = Annotated[
    str,
    typer.Option(
        "--provider",
        help=(
            "Which citation-graph provider to traverse: 'semantic_scholar' "
            "(default, no credential required) or 'openalex' (requires "
            "--openalex-api-key/KE_AI_OPENALEX_API_KEY; forwarded to `ke "
            "citation-snowball`)."
        ),
    ),
]
SnowballDirectionsOption = Annotated[
    str,
    typer.Option(
        "--directions",
        help=(
            "Comma-separated traversal directions: 'references', 'citations', "
            "or both. Defaults to both."
        ),
    ),
]
SnowballMaxDepthOption = Annotated[
    int,
    typer.Option("--max-depth", min=1, max=3, help="Breadth-first expansion depth from the seeds."),
]
SnowballLimitPerTraversalOption = Annotated[
    int,
    typer.Option(
        "--limit-per-traversal",
        min=1,
        max=1000,
        help="Maximum works requested per single provider traversal call.",
    ),
]
SnowballMaxCandidatesOption = Annotated[
    int,
    typer.Option(
        "--max-candidates",
        min=1,
        help="Hard cap on total newly discovered candidates before the run truncates.",
    ),
]


ResearchQuestionIdArgument = Annotated[
    str,
    typer.Argument(
        help=(
            "The tracked `research_question_id` a prior `federated-discover "
            "--research-question-id` run was tagged with."
        )
    ),
]
FreshnessLedgerRootOption = Annotated[
    Path,
    typer.Option(
        "--ledger-root",
        help="Directory Core's federated search-run ledger persists JSON run records to.",
    ),
]
MaxAgeSecondsOption = Annotated[
    float,
    typer.Option(
        "--max-age-seconds",
        min=0.0,
        help=(
            "How old the most recent complete run may be before a rerun is recommended. "
            f"Defaults to {DEFAULT_MAX_AGE_SECONDS:.0f}s (7 days)."
        ),
    ),
]
SessionIdArgument = Annotated[
    str,
    typer.Argument(help="The `session_id` of a durable Research Copilot session."),
]
ApplySessionFreshnessOption = Annotated[
    bool,
    typer.Option(
        "--apply",
        help=(
            "Persist an invalidating (retracted/withdrawn) touching flip via "
            "SessionRepository.record_narrative_invalidation(). Off by default: this command "
            "only reports what it found; nothing is written to --session-db unless this flag "
            "is passed explicitly."
        ),
    ),
]


@app.command()
def ask(
    question: QuestionArgument,
    sources: SourcesOption,
    evidence: EvidenceOption,
    limit: LimitOption = 5,
    output_format: FormatOption = "text",
    synthesize: SynthesizeOption = False,
    llm_model: LlmModelOption = None,
    ollama_host: OllamaHostOption = None,
) -> None:
    """Retrieve ranked, source-linked evidence for a research question.

    Runs `ke evidence-report --format json`, then attaches each matched
    evidence record's Evidence Intelligence (`ke evidence-intelligence
    --format json`) where the record already has a graph claim. Retrieval
    plus already-computed, already-stored signals only -- no cross-claim
    synthesis, no new confidence judgment, unless `--synthesize` is
    passed. `--format json` is the structured, machine-readable sibling
    of the default text summary, for a consumer (e.g.
    `knowledge-engine-web`) that needs to parse results programmatically
    rather than scrape text.
    """

    if output_format not in ("text", "json"):
        raise typer.BadParameter("--format must be 'text' or 'json'.")

    try:
        report = enriched_evidence_report(question, sources=sources, evidence=evidence, limit=limit)
    except KeCommandError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    synthesis: str | None = None
    if synthesize:
        model = llm_model or os.environ.get("KE_AI_LLM_MODEL")
        if model is None:
            console.print("[red]Error:[/red] --synthesize requires --llm-model or KE_AI_LLM_MODEL.")
            raise typer.Exit(1)
        host = ollama_host or os.environ.get("KE_AI_OLLAMA_HOST") or DEFAULT_OLLAMA_HOST
        try:
            llm = OllamaLLM(model=model, host=host)
            synthesis = synthesize_answer(report, llm)
        except LocalLLMError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc

    if output_format == "json":
        payload = dataclasses.asdict(report)
        if synthesize:
            payload["synthesis"] = synthesis
        # Avoid Rich's word-wrapping corrupting JSON output with inserted
        # newlines, matching `ke evidence-report --format json`'s same fix.
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return

    _print_report(report)
    if synthesize:
        console.print()
        console.print("[bold]AI-generated synthesis[/bold] (local model, not a new judgment call):")
        if synthesis is None:
            console.print(
                "[yellow]No evidence with a stated claim was retrieved to narrate.[/yellow]"
            )
        else:
            # `synthesis` is model-generated text that may contain literal
            # "[...]" citations -- escape it so Rich renders those brackets
            # verbatim instead of treating them as markup tags.
            console.print(escape(synthesis))


def _print_report(report: EvidenceReport) -> None:
    console.print(f"[bold]Question:[/bold] {report.question}")
    summary = report.evidence_summary
    console.print(
        f"[bold]Evidence summary:[/bold] {summary.total} records "
        f"({summary.draft} draft, {summary.reviewed} reviewed) -- {summary.readiness_note}"
    )
    console.print()

    if not report.papers:
        console.print("[yellow]No relevant papers found.[/yellow]")
        return

    for paper in report.papers:
        console.print(f"[bold]{paper.rank}. {paper.title}[/bold]")
        console.print(f"   DOI: {paper.doi} -- {paper.year}")
        console.print(f"   Matched: {paper.why_matched}")
        console.print(f"   Evidence records: {len(paper.evidence_records)}")
        for record in paper.evidence_records:
            if record.claim_text:
                console.print(f"     - {record.claim_text}")
            intelligence = record.evidence_intelligence
            if intelligence is not None:
                consensus_score = intelligence.evidence_consensus.score
                confidence_score = intelligence.claim_confidence.score
                consensus_text = (
                    str(consensus_score) if consensus_score is not None else "not yet assessable"
                )
                confidence_text = (
                    str(confidence_score) if confidence_score is not None else "not yet assessable"
                )
                console.print(
                    f"       Evidence Quality: {intelligence.evidence_quality.score}/100 -- "
                    f"Evidence Consensus: {consensus_text} "
                    f"({intelligence.evidence_consensus.reliability}) -- "
                    f"Claim Confidence: {confidence_text} "
                    f"({intelligence.claim_confidence.reliability})"
                )
        console.print()

    console.print(f"[dim]{report.disclaimer}[/dim]")


@app.command()
def research(
    question: QuestionArgument,
    sources: SourcesOption,
    evidence: EvidenceOption,
    llm_model: LlmModelOption = None,
    ollama_host: OllamaHostOption = None,
    session_db: SessionDbOption = None,
    limit: LimitOption = 5,
    output_format: FormatOption = "text",
    broaden_search_on_gap: BroadenSearchOnGapOption = False,
    discovery_ledger_root: DiscoveryLedgerRootOption = None,
    openalex_api_key: OpenAlexApiKeyOption = None,
    semantic_scholar_api_key: SemanticScholarApiKeyOption = None,
    timeout_seconds: TimeoutSecondsOption = None,
    min_synthesis_seconds: MinSynthesisSecondsOption = None,
) -> None:
    """Run the composed AI-O12 orchestrator pipeline for one research question.

    Unlike `ask --synthesize`, which calls `enriched_evidence_report` and
    `synthesize_answer` directly, this command runs the full composed
    pipeline: a durable session is created (AI-O2), primary and
    contradiction-oriented retrieval run together (AI-O5), the answer is
    synthesized and independently Skeptic-verified (AI-O6), resolved into
    sourced claims (AI-O7), the session's Research ISA close gate is
    evaluated (AI-O2/AI-O12), and a full trace is assembled (AI-O9) --
    every step recorded as a durable, inspectable `ResearchEvent`, not
    just printed and discarded. This is this repo's own first caller of
    that composed pipeline, exercising it before `knowledge-engine-web`
    ever does (AI-O14).

    `--broaden-search-on-gap` (AI-FRD-3/AI-FRD-4, off by default) opts this
    run into the coverage-gap discovery policy: see
    `knowledge_engine_ai/copilot/discovery_policy.py`'s docstring for the
    full trigger/budget/provenance policy this flag activates.

    `--timeout-seconds` and `--min-synthesis-seconds` (BT-4, issue #87) opt
    this run into `run_research_question`'s synthesis budget reservation:
    without a reservation, a cold or slow upstream stage can consume the
    entire timeout and leave synthesis with none. Both are unset by default,
    preserving the prior unbounded/single-shared-budget behavior exactly.
    """

    if output_format not in ("text", "json"):
        raise typer.BadParameter("--format must be 'text' or 'json'.")

    model = llm_model or os.environ.get("KE_AI_LLM_MODEL")
    if model is None:
        console.print("[red]Error:[/red] research requires --llm-model or KE_AI_LLM_MODEL.")
        raise typer.Exit(1)
    host = ollama_host or os.environ.get("KE_AI_OLLAMA_HOST") or DEFAULT_OLLAMA_HOST
    llm = OllamaLLM(model=model, host=host)

    db_path = session_db or Path(os.environ.get("KE_AI_SESSION_DB_PATH", "research_sessions.db"))
    session_repository = SessionRepository(new_connection(str(db_path)))

    discovery_policy: FederatedDiscoveryPolicy | None = None
    if broaden_search_on_gap:
        if discovery_ledger_root is None:
            console.print(
                "[red]Error:[/red] --broaden-search-on-gap requires --discovery-ledger-root."
            )
            raise typer.Exit(1)
        try:
            discovery_policy = FederatedDiscoveryPolicy(
                ledger_root=discovery_ledger_root,
                openalex_api_key=openalex_api_key,
                semantic_scholar_api_key=semantic_scholar_api_key,
            )
        except DiscoveryPolicyError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc

    try:
        result = run_research_question(
            question,
            session_repository=session_repository,
            sources=sources,
            evidence=evidence,
            llm=llm,
            limit=limit,
            discovery_policy=discovery_policy,
            timeout_seconds=timeout_seconds,
            min_synthesis_seconds=min_synthesis_seconds,
        )
    except (KeCommandError, ValueError) as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    if output_format == "json":
        payload = {
            "session_id": result.session_id,
            "question": result.question,
            "narrative": result.narrative,
            "narrative_releaseable": result.narrative_releaseable,
            "synthesis_error": result.synthesis_error,
            "verification": (
                None
                if result.verification is None
                else {
                    "is_clean": result.verification.is_clean,
                    "hallucinated_citations": list(result.verification.hallucinated_citations),
                    "ungrounded_numbers": list(result.verification.ungrounded_numbers),
                    "missed_qualifiers": list(result.verification.missed_qualifiers),
                }
            ),
            "close_status": result.close_result.status.value,
            "close_complete": result.close_result.validation.complete,
            "unresolved_required_criteria": list(
                result.close_result.validation.unresolved_required_criteria
            ),
            "discovery": _discovery_payload(result.discovery),
            "trace": render_session_trace(result.trace),
        }
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return

    _print_research_result(result)


def _discovery_payload(discovery: DiscoveryAugmentationResult | None) -> dict[str, object] | None:
    """Render `DiscoveryAugmentationResult` for `research --format json`.

    Only summary facts (run IDs, completeness, candidate *counts*) are
    surfaced here, deliberately not the candidate list itself -- `ke-ai
    discover`/`ke-ai citation-snowball` already exist for inspecting
    candidates directly, and `research`'s own JSON payload should not
    grow into a second, divergent shape for the same discovery data.
    """

    if discovery is None:
        return None
    federated = discovery.federated_discovery
    snowball = discovery.citation_snowball
    return {
        "triggered": discovery.triggered,
        "trigger_reason": discovery.trigger_reason,
        "evidence_record_coverage": discovery.evidence_record_coverage,
        "federated_discovery_search_run_id": federated.search_run_id if federated else None,
        "federated_discovery_completeness": federated.completeness if federated else None,
        "federated_discovery_candidate_count": len(federated.candidates) if federated else None,
        "federated_discovery_error": discovery.federated_discovery_error,
        "citation_snowball_seed_dois": list(discovery.citation_snowball_seed_dois),
        "citation_snowball_run_id": snowball.snowball_run_id if snowball else None,
        "citation_snowball_completeness": snowball.completeness if snowball else None,
        "citation_snowball_candidate_count": len(snowball.candidates) if snowball else None,
        "citation_snowball_error": discovery.citation_snowball_error,
        "citation_snowball_skipped_reason": discovery.citation_snowball_skipped_reason,
    }


def _print_research_result(result: ResearchQuestionResult) -> None:
    console.print(f"[bold]Session:[/bold] {result.session_id}")
    console.print(f"[bold]Question:[/bold] {result.question}")
    console.print()

    if result.narrative is None:
        if result.synthesis_error is not None:
            console.print(f"[red]Synthesis failed:[/red] {escape(result.synthesis_error)}")
        else:
            console.print(
                "[yellow]No evidence with a stated claim was retrieved to narrate.[/yellow]"
            )
    elif result.narrative_releaseable:
        console.print("[bold]Synthesized answer[/bold] (local model, Skeptic-verified):")
        console.print(escape(result.narrative))
        console.print()
        verification = result.verification
        if verification is None:  # pragma: no cover - narrative implies verification ran.
            raise AssertionError("A narrative was produced without a verification result.")
        if verification.is_clean:
            console.print(
                "[green]Skeptic verification: clean[/green] -- no hallucinated citations, "
                "ungrounded numbers, or omitted qualifying evidence found."
            )
        else:
            console.print("[yellow]Skeptic verification flagged issues:[/yellow]")
            if verification.hallucinated_citations:
                console.print(
                    f"  Hallucinated citations: {', '.join(verification.hallucinated_citations)}"
                )
            if verification.ungrounded_numbers:
                console.print(f"  Ungrounded numbers: {', '.join(verification.ungrounded_numbers)}")
            if verification.missed_qualifiers:
                console.print(
                    f"  Missed qualifying evidence: {', '.join(verification.missed_qualifiers)}"
                )
    else:
        console.print(
            "[yellow]Draft narrative withheld:[/yellow] deterministic verification or the "
            "Research ISA close gate did not pass. Inspect the durable session for details."
        )

    console.print()
    status = result.close_result.status.value
    status_color = "green" if result.close_result.validation.complete else "yellow"
    console.print(f"[bold]Session status:[/bold] [{status_color}]{status}[/{status_color}]")
    if not result.close_result.validation.complete:
        unresolved = ", ".join(result.close_result.validation.unresolved_required_criteria)
        console.print(f"  Unresolved required criteria: {unresolved}")

    if result.discovery is not None:
        console.print()
        _print_discovery_augmentation(result.discovery)

    console.print()
    console.print(escape(render_session_trace(result.trace)))


def _print_discovery_augmentation(discovery: DiscoveryAugmentationResult) -> None:
    console.print(f"[bold]Coverage-gap discovery policy:[/bold] {escape(discovery.trigger_reason)}")
    if not discovery.triggered:
        return

    federated = discovery.federated_discovery
    if federated is not None:
        console.print(
            f"  Federated discovery: search_run_id={federated.search_run_id} "
            f"completeness={federated.completeness} "
            f"{len(federated.candidates)} candidate(s) -- discovery leads only, not evidence."
        )
    elif discovery.federated_discovery_error is not None:
        console.print(
            f"  [yellow]Federated discovery failed:[/yellow] "
            f"{escape(discovery.federated_discovery_error)}"
        )

    snowball = discovery.citation_snowball
    if snowball is not None:
        console.print(
            f"  Citation snowball: snowball_run_id={snowball.snowball_run_id} "
            f"completeness={snowball.completeness} "
            f"{len(snowball.candidates)} candidate(s) from "
            f"{len(discovery.citation_snowball_seed_dois)} seed(s) -- discovery leads only, "
            "not evidence."
        )
    elif discovery.citation_snowball_error is not None:
        console.print(
            f"  [yellow]Citation snowball failed:[/yellow] "
            f"{escape(discovery.citation_snowball_error)}"
        )
    elif discovery.citation_snowball_skipped_reason is not None:
        console.print(
            f"  Citation snowball skipped: {escape(discovery.citation_snowball_skipped_reason)}"
        )


@app.command()
def discover(
    query: DiscoveryQueryArgument,
    ledger_root: LedgerRootOption,
    limit: LimitOption = 20,
    providers: DiscoveryProvidersOption = None,
    openalex_api_key: OpenAlexApiKeyOption = None,
    semantic_scholar_api_key: SemanticScholarApiKeyOption = None,
    output_format: FormatOption = "text",
) -> None:
    """Run one federated discovery search via Core's `ke federated-discover`.

    This repository's `ke_client.federated_discover()` (the one supported
    subprocess boundary for invoking Core, per `docs/agent-development-policy.md`)
    was implemented, unit-tested, and live-verified against the real `ke`
    binary, but had no caller inside this repository -- only
    `knowledge-engine-web`'s `/discover` route used it. This command is that
    caller: a direct, bounded way to run and inspect one federated discovery
    search from `knowledge-engine-ai` itself, without a full Research Copilot
    session. It is deliberately *not* wired into `run_research_question`'s
    own planning -- that is AI-FRD-3's (Discovery-plan compiler) job once
    Research Copilot can decide *when* broader provider coverage is needed,
    a judgment this command does not make. See
    `docs/roadmap/federated_discovery_orchestration_adoption.md`.

    Every provider's status printed is Core's own recorded outcome -- never
    inferred from result count -- and provider-metadata disagreement (when
    Core's snapshot includes it) is shown as a metadata-quality fact, never
    reinterpreted as scientific contradiction or evidence strength.
    """

    if output_format not in ("text", "json"):
        raise typer.BadParameter("--format must be 'text' or 'json'.")

    provider_names = _parse_discovery_providers(providers)

    try:
        result = federated_discover(
            query,
            ledger_root=ledger_root,
            limit=limit,
            providers=provider_names,
            openalex_api_key=openalex_api_key,
            semantic_scholar_api_key=semantic_scholar_api_key,
        )
    except KeCommandError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    if output_format == "json":
        sys.stdout.write(json.dumps(dataclasses.asdict(result), indent=2, sort_keys=True) + "\n")
        return

    _print_discovery_result(result)


def _parse_discovery_providers(providers: str | None) -> tuple[str, ...] | None:
    if providers is None:
        return None
    names = tuple(name.strip() for name in providers.split(",") if name.strip())
    if not names:
        raise typer.BadParameter("--providers must name at least one provider when given.")
    return names


def _print_discovery_result(result: FederatedDiscoveryResult) -> None:
    console.print(f"[bold]Search run:[/bold] {result.search_run_id}")
    if result.search_run_created_at is not None:
        console.print(f"[bold]Search run started:[/bold] {result.search_run_created_at}")
    completeness_color = {
        "complete": "green",
        "partial": "yellow",
        "failed": "red",
    }.get(result.completeness, "white")
    console.print(
        f"[bold]Coverage:[/bold] "
        f"[{completeness_color}]{result.completeness}[/{completeness_color}] "
        f"({len(result.candidates)} deduplicated candidate(s))"
    )
    for status in result.provider_statuses:
        reason = f" ({status.reason})" if status.reason else ""
        console.print(f"  {status.provider}: {status.outcome}{reason}")
    console.print()

    if result.provider_disagreements is None:
        console.print("[dim]This search run predates provider-disagreement reporting.[/dim]")
    else:
        disagreement_count = sum(
            len(candidate.disagreements) > 0 for candidate in result.provider_disagreements
        )
        console.print(
            f"[bold]Provider metadata disagreements:[/bold] {disagreement_count} candidate(s) "
            "-- metadata-quality facts, not scientific contradiction."
        )
    console.print()

    if not result.candidates:
        console.print("[yellow]No candidates found by any searched provider.[/yellow]")
        return

    for candidate in result.candidates:
        year = f" ({candidate.publication_year})" if candidate.publication_year else ""
        doi = f" -- DOI {candidate.doi}" if candidate.doi else ""
        console.print(f"[bold]{escape(candidate.title)}[/bold]{year}{doi}")
        console.print(f"  observed by: {', '.join(candidate.providers)}")
        for flag in candidate.observation_flags:
            notes = []
            if flag.retracted:
                notes.append("retracted")
            if flag.withdrawn:
                notes.append("withdrawn")
            if flag.expression_of_concern:
                notes.append("expression of concern")
            if flag.corrected:
                notes.append("corrected")
            if flag.preprint:
                version = f" v{flag.preprint_version}" if flag.preprint_version else ""
                notes.append(f"preprint{version}")
            if notes:
                console.print(f"    [yellow]{flag.provider}: {', '.join(notes)}[/yellow]")

    console.print()
    console.print(
        "[bold]Discovery only -- these are not Evidence Records and were not acquired.[/bold]"
    )


@app.command("citation-snowball")
def citation_snowball_command(
    seeds: SnowballSeedsOption,
    ledger_root: SnowballLedgerRootOption,
    provider: SnowballProviderOption = "semantic_scholar",
    directions: SnowballDirectionsOption = "references,citations",
    max_depth: SnowballMaxDepthOption = 1,
    limit_per_traversal: SnowballLimitPerTraversalOption = 25,
    max_candidates: SnowballMaxCandidatesOption = 100,
    openalex_api_key: OpenAlexApiKeyOption = None,
    semantic_scholar_api_key: SemanticScholarApiKeyOption = None,
    output_format: FormatOption = "text",
) -> None:
    """Run one bounded citation-snowball expansion via Core's `ke citation-snowball` (AI-FRD-4).

    This repository's `ke_client.citation_snowball()` wrapper was
    implemented and unit-tested, but -- like `federated_discover()` before
    `discover` above was added -- had no caller inside this repository. This
    command is that caller: a direct, bounded way to run and inspect one
    citation-snowball expansion from `knowledge-engine-ai` itself, without a
    full Research Copilot session. It is deliberately *not* wired into
    `run_research_question`'s own planning -- deciding *when* a Research
    Session should run a snowball and from which seeds remains open policy
    work, the same way AI-FRD-3's discovery-plan compiler exists without
    being called from planning yet. See
    `docs/roadmap/federated_discovery_orchestration_adoption.md`.

    Every candidate's `providers`/`observation_flags` are Core's own
    provider-native observations -- this command does not re-derive or vote
    on them, the same discipline `discover` above follows.
    """

    if output_format not in ("text", "json"):
        raise typer.BadParameter("--format must be 'text' or 'json'.")

    parsed_seeds = tuple(seed.strip() for seed in seeds.split(",") if seed.strip())
    if not parsed_seeds:
        raise typer.BadParameter("--seeds must name at least one seed identifier.")
    parsed_directions = tuple(
        direction.strip() for direction in directions.split(",") if direction.strip()
    )
    if not parsed_directions:
        raise typer.BadParameter("--directions must name at least one direction.")

    try:
        result = citation_snowball(
            parsed_seeds,
            ledger_root=ledger_root,
            provider=provider,
            directions=parsed_directions,
            max_depth=max_depth,
            limit_per_traversal=limit_per_traversal,
            max_candidates=max_candidates,
            openalex_api_key=openalex_api_key,
            semantic_scholar_api_key=semantic_scholar_api_key,
        )
    except KeCommandError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    if output_format == "json":
        sys.stdout.write(json.dumps(dataclasses.asdict(result), indent=2, sort_keys=True) + "\n")
        return

    _print_citation_snowball_result(result)


def _print_citation_snowball_result(result: CitationSnowballResult) -> None:
    console.print(f"[bold]Snowball run:[/bold] {result.snowball_run_id}")
    console.print(f"[bold]Provider:[/bold] {result.provider}")
    console.print(f"[bold]Seeds:[/bold] {', '.join(result.seed_identifiers)}")
    completeness_color = {
        "complete": "green",
        "partial": "yellow",
        "failed": "red",
    }.get(result.completeness, "white")
    truncated_note = " (truncated at --max-candidates)" if result.truncated else ""
    console.print(
        f"[bold]Coverage:[/bold] "
        f"[{completeness_color}]{result.completeness}[/{completeness_color}]"
        f"{truncated_note} ({len(result.candidates)} discovered candidate(s))"
    )
    console.print()

    if not result.candidates:
        console.print("[yellow]No candidates found by the traversal.[/yellow]")
        return

    for candidate in result.candidates:
        year = f" ({candidate.publication_year})" if candidate.publication_year else ""
        doi = f" -- DOI {candidate.doi}" if candidate.doi else ""
        console.print(f"[bold]{escape(candidate.title)}[/bold]{year}{doi}")
        console.print(f"  observed by: {', '.join(candidate.providers)}")
        for flag in candidate.observation_flags:
            notes = []
            if flag.retracted:
                notes.append("retracted")
            if flag.withdrawn:
                notes.append("withdrawn")
            if flag.expression_of_concern:
                notes.append("expression of concern")
            if flag.corrected:
                notes.append("corrected")
            if flag.preprint:
                version = f" v{flag.preprint_version}" if flag.preprint_version else ""
                notes.append(f"preprint{version}")
            if notes:
                console.print(f"    [yellow]{flag.provider}: {', '.join(notes)}[/yellow]")

    console.print()
    console.print(
        "[bold]Citation-snowball discovery only -- these are not Evidence Records and "
        "were not acquired.[/bold]"
    )


@app.command("online-report")
def online_report_command(
    question: QuestionArgument,
    max_sources: Annotated[int, typer.Option("--max-sources", min=1, max=10)] = 3,
    providers: Annotated[
        str | None,
        typer.Option("--providers", help="Comma-separated Core online providers."),
    ] = None,
    timeout_seconds: Annotated[
        float,
        typer.Option(
            "--timeout-seconds",
            min=1.0,
            help="Wall-clock budget shared by Core retrieval and validation.",
        ),
    ] = 90.0,
    provenance_output: Annotated[
        Path | None,
        typer.Option(
            "--provenance-output",
            help=(
                "Write the citation-to-source mapping (source URL, provider, hash, "
                "excerpt text) as JSON. Without it the report's citation IDs cannot "
                "be resolved after the temporary evidence is removed."
            ),
        ),
    ] = None,
    draw_claims: Annotated[
        bool,
        typer.Option(
            "--draw-claims",
            help=(
                "Draw claims from the retrieved excerpts with a local Ollama model "
                "(--llm-model or KE_AI_LLM_MODEL). Without it Core supplies no claims and "
                "the report cites nothing. Proposals with unknown citations or wording absent "
                "from the cited text are dropped and listed."
            ),
        ),
    ] = False,
    llm_model: LlmModelOption = None,
    ollama_host: OllamaHostOption = None,
) -> None:
    """Opt-in one-request Research Report from Core online evidence (JSON on stdout).

    Needs no indexed corpus, and Ollama only with --draw-claims. Composes
    `ke_client.online_research_evidence()` with the deterministic online report
    projection. On bridge failure, rejection, unreadable model output, or time-budget
    exhaustion nothing is written to stdout and the exit code is 1; no report is
    fabricated. An empty bundle yields an explicit insufficient-evidence report.
    """

    model = llm_model or os.environ.get("KE_AI_LLM_MODEL")
    if draw_claims and model is None:
        sys.stderr.write("Error: --draw-claims requires --llm-model or KE_AI_LLM_MODEL.\n")
        raise typer.Exit(1)
    try:
        result = online_research_evidence(
            question,
            max_sources=max_sources,
            providers=providers,
            execution_budget=ExecutionBudget.from_timeout(timeout_seconds),
        )
        evidence = result.evidence
        rejected: tuple[str, ...] = ()
        if draw_claims and model is not None:
            host = ollama_host or os.environ.get("KE_AI_OLLAMA_HOST") or DEFAULT_OLLAMA_HOST
            drawn = draw_online_claims(evidence, OllamaLLM(model=model, host=host))
            evidence, rejected = drawn.evidence, drawn.dropped
        model_drew = draw_claims and not result.evidence.claims and bool(evidence.claims)
        report = build_online_research_report(
            evidence,
            search_run_id=result.search_run_id,
            model_drawn_claims_note=DRAWN_CLAIMS_LIMITATION if model_drew else None,
        )
        if draw_claims:
            report = dataclasses.replace(
                report,
                limitations=(
                    report.limitations
                    if model_drew
                    else (*report.limitations, DRAWN_CLAIMS_LIMITATION)
                ),
                missing_evidence=(
                    *report.missing_evidence,
                    *(f"Model {reason}" for reason in rejected),
                ),
            )
    except (KeCommandError, ValueError, LocalLLMError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        raise typer.Exit(1) from exc
    if provenance_output is not None:
        sources = [dataclasses.asdict(x) for x in result.evidence.sources]
        excerpts = [dataclasses.asdict(x) for x in result.evidence.excerpts]
        provenance = {
            "search_run_id": result.search_run_id,
            "sources": sources,
            "excerpts": excerpts,
            # The same excerpt_id -> {source_id, url, provider, retrieved_at, title} join that
            # run_online_research_question() returns, so a shell caller and a Python caller
            # resolve citations identically. Additive: the raw lists above are unchanged.
            "citation_provenance": build_citation_provenance_index(sources, excerpts),
        }
        try:
            provenance_output.write_text(
                json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            sys.stderr.write("Error: could not write the provenance file.\n")
            raise typer.Exit(1) from exc
    sys.stdout.write(report.to_json())


@app.command("research-freshness")
def research_freshness_command(
    research_question_id: ResearchQuestionIdArgument,
    ledger_root: FreshnessLedgerRootOption,
    max_age_seconds: MaxAgeSecondsOption = DEFAULT_MAX_AGE_SECONDS,
    output_format: FormatOption = "text",
) -> None:
    """Assess whether a fresh federated-discovery search is warranted (AI-FRD-5).

    `copilot/research_freshness.py`'s `assess_rerun_need`/
    `diff_candidate_snapshots` were implemented and unit-tested, but --
    like `discover`/`citation-snowball` before this command existed for
    them -- had no caller inside this repository. This command is that
    caller: it looks up this tracked question's full run history via
    `ke_client.federated_discover_history()`, decides whether a rerun is
    warranted, and -- when at least two runs are recorded -- fetches the
    two most recent runs' full candidate snapshots via
    `ke_client.federated_coverage_report()` and reports what specifically
    changed between them (newly discovered candidates, newly asserted
    retraction/correction/expression-of-concern/withdrawal flags).

    Deliberately *not* wired into `run_research_question` or a Research
    Session -- deciding that a correction or retraction invalidates a
    prior narrative, and versioning prior answer text accordingly, remains
    open work (see AI-FRD-5's exit criteria in
    `docs/roadmap/federated_discovery_orchestration_adoption.md`). This
    command only reasons over Core's own already-recorded run history; it
    never runs a new federated-discovery search itself.
    """

    if output_format not in ("text", "json"):
        raise typer.BadParameter("--format must be 'text' or 'json'.")

    try:
        history = federated_discover_history(research_question_id, ledger_root=ledger_root)
    except KeCommandError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    try:
        recommendation = assess_rerun_need(
            history, now=datetime.now(UTC), max_age_seconds=max_age_seconds
        )
    except ResearchFreshnessError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    diff: CandidateFreshnessDiff | None = None
    if len(history.runs) >= 2:
        sorted_runs = sorted(history.runs, key=lambda run: run.created_at)
        previous_run_id = sorted_runs[-2].search_run_id
        current_run_id = sorted_runs[-1].search_run_id
        try:
            previous_snapshot = federated_coverage_report(previous_run_id, ledger_root=ledger_root)
            current_snapshot = federated_coverage_report(current_run_id, ledger_root=ledger_root)
        except KeCommandError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc
        diff = diff_candidate_snapshots(previous_snapshot, current_snapshot)

    if output_format == "json":
        payload: dict[str, object] = {
            "research_question_id": research_question_id,
            "recommendation": dataclasses.asdict(recommendation),
            "diff": dataclasses.asdict(diff) if diff is not None else None,
        }
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n")
        return

    _print_research_freshness_result(research_question_id, recommendation, diff)


def _print_research_freshness_result(
    research_question_id: str,
    recommendation: RerunRecommendation,
    diff: CandidateFreshnessDiff | None,
) -> None:
    console.print(f"[bold]Research question:[/bold] {research_question_id}")
    verdict_color = "yellow" if recommendation.recommended else "green"
    verdict_text = "rerun recommended" if recommendation.recommended else "no rerun needed"
    console.print(f"[bold]Verdict:[/bold] [{verdict_color}]{verdict_text}[/{verdict_color}]")
    console.print(f"  {escape(recommendation.reason)}")
    console.print()

    if diff is None:
        console.print("[dim]Fewer than two recorded runs -- no candidate-level diff to show.[/dim]")
        return

    if not diff.newly_discovered:
        console.print("[bold]Newly discovered candidates:[/bold] none")
    else:
        console.print(f"[bold]Newly discovered candidates:[/bold] {len(diff.newly_discovered)}")
        for candidate in diff.newly_discovered:
            year = f" ({candidate.publication_year})" if candidate.publication_year else ""
            console.print(f"  {escape(candidate.title)}{year}")

    console.print()
    if not diff.newly_flagged:
        console.print("[bold]Newly flagged publication status:[/bold] none")
    else:
        console.print(f"[bold]Newly flagged publication status:[/bold] {len(diff.newly_flagged)}")
        for flip in diff.newly_flagged:
            console.print(f"  [yellow]{escape(flip.title)} -- {flip.flag}[/yellow]")

    console.print()
    console.print(
        "[bold]This is discovery-run reasoning only -- it does not decide whether prior "
        "synthesis should be invalidated or re-run.[/bold]"
    )


_INVALIDATING_PUBLICATION_FLAGS = frozenset({"retracted", "withdrawn"})


@app.command("session-freshness")
def session_freshness_command(
    session_id: SessionIdArgument,
    ledger_root: FreshnessLedgerRootOption,
    session_db: SessionDbOption = None,
    max_age_seconds: MaxAgeSecondsOption = DEFAULT_MAX_AGE_SECONDS,
    apply: ApplySessionFreshnessOption = False,
    output_format: FormatOption = "text",
) -> None:
    """AI-FRD-5: run a real end-to-end freshness check for one Research Session.

    The first caller of `copilot/research_freshness.py`'s full reasoning
    chain against a real, durable session rather than a bare
    `research_question_id`: loads `session_id` from `--session-db`, reads
    its `research_question_id` and its own retrieval/synthesis event log,
    then composes `assess_rerun_need` -> (when at least two runs are
    recorded) `diff_candidate_snapshots` -> `session_retrieval_dois` ->
    `crosswalk_publication_status_flips` to find which, if any, newly
    flagged publication-status changes actually touch a claim this
    session's own persisted narrative cites -- as opposed to a discovery
    lead the session never promoted to a citation.

    Read-only by default: every touching flip found is reported, split
    into what would invalidate (`retracted`/`withdrawn`) versus what would
    qualify (`corrected`/`expression_of_concern`) the narrative, but
    nothing is written to `--session-db`. Pass `--apply` to also call
    `apply_narrative_touching_flips`, which persists the first invalidating
    touching flip (if any) as a `narrative_invalidated` `ResearchEvent` and
    sets `ResearchSession.narrative_invalidated_at` -- idempotent: a
    session already invalidated by an earlier `--apply` run, or a batch
    with more than one invalidating flip, records nothing further.

    Deliberately does not itself decide *when* a freshness check should
    run (a scheduled job, a person, a Web page load remains an open
    product/policy question -- see
    `docs/roadmap/answer_session_versioning_design.md`'s "What this does
    not do") -- this command is the on-demand, explicitly-invoked case,
    the same "build the tested primitive, add a standalone CLI caller"
    precedent `ke-ai research-freshness` and `ke-ai discover` already
    established. Also does not mint a version-*N+1* session or call
    `SessionRepository.supersede_session` -- that remains a separate,
    not-yet-built slice per the design doc's own "next continuation."

    A session baseline that has recorded fewer than two federated-discover
    runs for its `research_question_id` has nothing to diff yet -- see
    `RerunRecommendation`'s "never recorded"/"first run" reasons -- so no
    crosswalk runs and no flip can be reported for it until a second run
    exists. A session created before `research_question_id` threading
    existed, or one that never triggered federated discovery at all, has
    no tracked question to check at all -- this command reports that
    plainly and exits without error rather than fabricating a check.

    Also builds and reports `research_freshness.build_answer_freshness`'s
    `AnswerFreshness` projection for this session -- `answer_version`,
    `status`, `releaseable` (the design doc's two-field
    `COMPLETED`-and-not-invalidated check), `narrative_invalidated_at`
    (re-read after a possible `--apply` write, not the value from before
    this run), and `superseded_by_session_id` (looked up across every
    other session in this session's own `research_question_id` thread via
    `SessionRepository.list_sessions_for_research_question`). Still does
    not mint a version-*N+1* session or call `supersede_session` -- see
    `docs/roadmap/answer_session_versioning_design.md`'s own "next
    continuation" note.
    """

    if output_format not in ("text", "json"):
        raise typer.BadParameter("--format must be 'text' or 'json'.")

    db_path = session_db or Path(os.environ.get("KE_AI_SESSION_DB_PATH", "research_sessions.db"))
    session_repository = SessionRepository(new_connection(str(db_path)))

    session = session_repository.get_session(session_id)
    if session is None:
        console.print(f"[red]Error:[/red] No session with session_id {session_id!r}.")
        raise typer.Exit(1)

    if session.research_question_id is None:
        message = (
            "This session has no research_question_id (predates AI-FRD-5's threading, or "
            "federated discovery never ran for it) -- there is no tracked question history "
            "to check freshness against."
        )
        if output_format == "json":
            sys.stdout.write(
                json.dumps(
                    {
                        "session_id": session_id,
                        "research_question_id": None,
                        "checked": False,
                        "reason": message,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        else:
            console.print(f"[yellow]{message}[/yellow]")
        return

    events = session_repository.list_events(session_id)
    narrative = _latest_narrative(events)

    try:
        history = federated_discover_history(session.research_question_id, ledger_root=ledger_root)
    except KeCommandError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    try:
        recommendation = assess_rerun_need(
            history, now=datetime.now(UTC), max_age_seconds=max_age_seconds
        )
    except ResearchFreshnessError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    diff: CandidateFreshnessDiff | None = None
    touching: tuple[NarrativeTouchingFlip, ...] = ()
    current_snapshot: FederatedCoverageReportResult | None = None
    if len(history.runs) >= 2:
        sorted_runs = sorted(history.runs, key=lambda run: run.created_at)
        previous_run_id = sorted_runs[-2].search_run_id
        current_run_id = sorted_runs[-1].search_run_id
        try:
            previous_snapshot = federated_coverage_report(previous_run_id, ledger_root=ledger_root)
            current_snapshot = federated_coverage_report(current_run_id, ledger_root=ledger_root)
        except KeCommandError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(1) from exc
        diff = diff_candidate_snapshots(previous_snapshot, current_snapshot)

        if narrative is not None and diff.newly_flagged:
            retrieval_dois = session_retrieval_dois(events)
            touching = crosswalk_publication_status_flips(
                diff.newly_flagged,
                current=current_snapshot,
                retrieval_dois=retrieval_dois,
                narrative=narrative,
            )

    trigger_result: NarrativeFreshnessTriggerResult | None = None
    if apply and touching:
        trigger_result = apply_narrative_touching_flips(
            session_repository, touching, session_id=session_id
        )

    # Re-fetch after a possible `--apply` write so `AnswerFreshness` reflects
    # `narrative_invalidated_at` as it now stands, not the value read before
    # `apply_narrative_touching_flips` ran.
    current_session = session_repository.get_session(session_id) or session
    other_sessions_in_thread = session_repository.list_sessions_for_research_question(
        session.research_question_id
    )
    freshness = build_answer_freshness(
        current_session,
        rerun_recommended=recommendation,
        pending_flips=touching,
        other_sessions_in_thread=other_sessions_in_thread,
    )

    if output_format == "json":
        payload: dict[str, object] = {
            "session_id": session_id,
            "research_question_id": session.research_question_id,
            "answer_version": session.answer_version,
            "narrative_invalidated_at_before": session.narrative_invalidated_at,
            "checked": True,
            "recommendation": dataclasses.asdict(recommendation),
            "diff": dataclasses.asdict(diff) if diff is not None else None,
            "touching_flips": [
                {
                    "canonical_id": flip.flip.canonical_id,
                    "title": flip.flip.title,
                    "flag": flip.flip.flag,
                    "invalidates": flip.flip.flag in _INVALIDATING_PUBLICATION_FLAGS,
                    "doi": flip.doi,
                    "cited_evidence_record_ids": list(flip.cited_evidence_record_ids),
                }
                for flip in touching
            ],
            "applied": apply,
            "trigger_result": (
                None
                if trigger_result is None
                else {
                    "invalidating_count": len(trigger_result.invalidating),
                    "qualifying_count": len(trigger_result.qualifying),
                    "already_invalidated": trigger_result.already_invalidated,
                    "narrative_invalidated_event_id": (
                        trigger_result.narrative_invalidated_event.event_id
                        if trigger_result.narrative_invalidated_event is not None
                        else None
                    ),
                }
            ),
            "answer_freshness": {
                "status": freshness.status.value,
                "supersedes_session_id": freshness.supersedes_session_id,
                "superseded_by_session_id": freshness.superseded_by_session_id,
                "narrative_invalidated_at": freshness.narrative_invalidated_at,
                "releaseable": freshness.releaseable,
                "pending_flip_count": len(freshness.pending_flips),
            },
        }
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n")
        return

    _print_session_freshness_result(
        session_id=session_id,
        research_question_id=session.research_question_id,
        narrative_present=narrative is not None,
        recommendation=recommendation,
        diff=diff,
        touching=touching,
        apply=apply,
        trigger_result=trigger_result,
        freshness=freshness,
    )


def _latest_narrative(events: list[ResearchEvent]) -> str | None:
    """The most recently recorded successful synthesis narrative, if any.

    Mirrors `copilot/run_research_question.py`'s `_SYNTHESIS_NODE`/
    `validation_status` convention: a synthesis event's `notes` holds the
    narrative text only when `validation_status == "succeeded"`; a failed
    synthesis attempt's `notes` holds an error message instead, never
    narrative text. Iterates from the most recent event backward since a
    session's event log is append-only and ordered by `sequence_number`.
    """

    for event in reversed(events):
        if event.workflow_node == "synthesis" and event.validation_status == "succeeded":
            return event.notes
    return None


def _print_session_freshness_result(
    *,
    session_id: str,
    research_question_id: str,
    narrative_present: bool,
    recommendation: RerunRecommendation,
    diff: CandidateFreshnessDiff | None,
    touching: tuple[NarrativeTouchingFlip, ...],
    apply: bool,
    trigger_result: NarrativeFreshnessTriggerResult | None,
    freshness: AnswerFreshness,
) -> None:
    console.print(f"[bold]Session:[/bold] {session_id}")
    console.print(f"[bold]Research question:[/bold] {research_question_id}")
    verdict_color = "yellow" if recommendation.recommended else "green"
    verdict_text = "rerun recommended" if recommendation.recommended else "no rerun needed"
    console.print(f"[bold]Verdict:[/bold] [{verdict_color}]{verdict_text}[/{verdict_color}]")
    console.print(f"  {escape(recommendation.reason)}")
    console.print()

    releaseable_color = "green" if freshness.releaseable else "red"
    releaseable_text = "yes" if freshness.releaseable else "no"
    console.print(
        f"[bold]Answer freshness:[/bold] version {freshness.answer_version}, "
        f"status={freshness.status.value}, "
        f"releaseable=[{releaseable_color}]{releaseable_text}[/{releaseable_color}], "
        f"pending_flips={len(freshness.pending_flips)}"
    )
    if freshness.narrative_invalidated_at is not None:
        console.print(
            f"  [red]narrative_invalidated_at:[/red] {freshness.narrative_invalidated_at}"
        )
    if freshness.superseded_by_session_id is not None:
        console.print(f"  [dim]superseded by session:[/dim] {freshness.superseded_by_session_id}")
    console.print()

    if diff is None:
        console.print("[dim]Fewer than two recorded runs -- no candidate-level diff to show.[/dim]")
        return

    if not narrative_present:
        console.print(
            "[dim]No completed synthesis narrative found for this session -- "
            "nothing to crosswalk citations against.[/dim]"
        )
        return

    if not touching:
        console.print("[bold]Flips touching this session's cited narrative:[/bold] none")
    else:
        console.print(
            f"[bold]Flips touching this session's cited narrative:[/bold] {len(touching)}"
        )
        for flip in touching:
            invalidates = flip.flip.flag in _INVALIDATING_PUBLICATION_FLAGS
            kind = "invalidates" if invalidates else "qualifies"
            color = "red" if invalidates else "yellow"
            console.print(
                f"  [{color}]{escape(flip.flip.title)} -- {flip.flip.flag} ({kind})[/{color}]"
            )
            console.print(f"    DOI {flip.doi} -- cited as {list(flip.cited_evidence_record_ids)}")

    console.print()
    if not apply:
        if touching:
            console.print(
                "[dim]Run with --apply to persist an invalidating flip via "
                "record_narrative_invalidation(). Nothing was written this run.[/dim]"
            )
        return

    if trigger_result is None:
        console.print("[dim]--apply had nothing to persist (no touching flips found).[/dim]")
        return

    if trigger_result.already_invalidated:
        console.print(
            "[dim]This session's narrative was already marked invalidated by an earlier "
            "check -- nothing new was written.[/dim]"
        )
    elif trigger_result.narrative_invalidated_event is not None:
        console.print(
            f"[bold red]narrative_invalidated_at recorded[/bold red] "
            f"(event {trigger_result.narrative_invalidated_event.event_id})."
        )
    if trigger_result.qualifying:
        console.print(
            f"[yellow]{len(trigger_result.qualifying)} qualifying flip(s) found -- not "
            "persisted to the session; surfaced above via the Answer freshness section's "
            "pending-flip count each time this command runs, not stored durably as its "
            "own record.[/yellow]"
        )
