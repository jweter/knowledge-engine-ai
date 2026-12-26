"""AI-FRD-5: research freshness / rerun reasoning -- a first bounded slice.

`docs/roadmap/federated_discovery_orchestration_adoption.md`'s AI-FRD-5:
"Given an earlier Research Session, help decide whether a new federated
search is warranted and explain what changed after Core reruns it." The
client-boundary prerequisites this milestone needs were already built --
`ke_client.federated_discover_history()` lists every past run for a tracked
`research_question_id`, and `ke_client.federated_coverage_report()` fetches
one specific past run's full candidate snapshot -- but nothing yet decided
whether a rerun is warranted or diffed two runs' facts. This module is that
reasoning, expressed as two independent, deterministic, pure functions over
data those two `ke_client` wrappers already return:

- `assess_rerun_need` looks only at a tracked question's run history
  (`FederatedDiscoverHistoryResult`, i.e. each run's `SearchCoverageReport`)
  and recommends whether a fresh `federated_discover()` call is warranted --
  never recorded, degraded, or stale enough to trust as-is.
- `diff_candidate_snapshots` looks at two *specific* past runs' full
  candidate snapshots (`FederatedCoverageReportResult`, from two
  `federated_coverage_report()` point lookups) and reports which candidates
  are newly discovered and which publication-status flag newly flipped to
  asserted-`True` between them.

Both are deterministic rules, never an LLM judgment call -- the same
"no model dynamically deciding execution" discipline `discovery_policy.py`
already established for AI-FRD-3/AI-FRD-4's trigger. Nothing here merges,
votes on, or picks an authoritative provider value; a candidate is "newly
flagged" if *any* provider newly asserts the flag `True`, mirroring
`discovery_policy.py`'s and `ke_client.py`'s own "absent is not negative,
per-provider observations are preserved unmerged" contract.

Deliberately out of scope for this slice (see AI-FRD-5's own exit
criteria and this milestone's "next continuation" note in
`docs/project-status.yaml`): neither function is wired into
`run_research_question`, a Research Session, or synthesis. Nothing here
decides that a correction/retraction *invalidates* a prior narrative, and
no prior answer text is versioned or rewritten -- that judgment belongs to
a future slice once this bounded reasoning has a caller inside a session.
`ke-ai research-freshness` (see `cli.py`) is this slice's first caller, the
same "build the tested primitive, add a standalone CLI caller, wire into
`run_research_question` later" sequencing AI-FRD-3/AI-FRD-4 already used.

A later slice (2026-08-22, `docs/roadmap/answer_session_versioning_design.md`'s
"the crosswalk" section) added `crosswalk_publication_status_flips` and its
`session_retrieval_dois` helper below -- the detection layer that decides
*whether* a `PublicationStatusFlip` this module already computes actually
touches one specific session's own cited narrative, as opposed to a
discovery lead that session never promoted to a claim.

A still later slice (2026-08-22, later still) added
`apply_narrative_touching_flips` below -- the "invalidates versus qualifies"
trigger the design doc's "What this does not do" named as the next small,
coherent step: for one batch of already-crosswalked `NarrativeTouchingFlip`s,
decide which are `retracted`/`withdrawn` (invalidates -- call
`SessionRepository.record_narrative_invalidation`, at most once per session)
versus `corrected`/`expression_of_concern` (qualifies -- reported back to the
caller, not persisted; the `AnswerFreshness` read-side projection that would
track a durable `pending_flips` list does not exist yet). Still deliberately
out of scope: the `AnswerFreshness` projection itself, and any caller that
mints a version-*N+1* session (`SessionRepository.supersede_session` remains
uncalled by this module). `assess_rerun_need`/`diff_candidate_snapshots`/
`session_retrieval_dois`/`crosswalk_publication_status_flips` are pure,
deterministic, and take already-fetched data -- no `SessionRepository` call,
no `ke` subprocess -- the same "caller owns the I/O" boundary
`observability.build_session_trace` already follows.
`apply_narrative_touching_flips` is deliberately the one exception in this
module: it is the trigger itself, so it reads one session's current state
and, when warranted, writes to `SessionRepository` -- but it still never
calls `ke`, never runs the crosswalk itself, and never decides *when* a
freshness check happens at all, matching this module's existing "reasoning
lives here, I/O orchestration lives with the caller" split for everything
upstream of it.

A still later slice (2026-08-22, later still) added the `AnswerFreshness`
read-side projection the design doc's "What a caller (Web, later) sees
when asking 'is this answer still fresh'" section sketches, and
`build_answer_freshness` below, which assembles it. Same "caller owns the
I/O" boundary as everything above: it takes an already-fetched `session`,
an already-computed `rerun_recommended` (`assess_rerun_need`'s result, or
`None` when no `research_question_id` was ever tracked), the already-
crosswalked `pending_flips` for this session (typically
`crosswalk_publication_status_flips`'s own result -- both invalidating and
qualifying flips found for this session, regardless of whether an
invalidating one has already been persisted via
`apply_narrative_touching_flips`), and the other sessions in this
session's own `research_question_id` thread (typically
`SessionRepository.list_sessions_for_research_question`'s result) to
derive `superseded_by_session_id` -- a forward pointer no single session
row stores itself, since only the *replacing* session's own
`supersedes_session_id` field is ever written, per
`list_sessions_for_research_question`'s own docstring. `pending_flips` is
typed here as `NarrativeTouchingFlip` rather than the design sketch's bare
`PublicationStatusFlip`, keeping the `doi`/`cited_evidence_record_ids`
context a caller needs to render *why* a flip is pending, not just that
one exists. `cli.py`'s `session-freshness` command now builds and reports
one, from the same session/recommendation/touching-flips values it already
computes for its own pre-existing output -- the first real caller,
matching this module's "build the tested primitive, add a standalone CLI
caller" precedent. It still does not decide *when* a freshness check runs,
and still does not mint a version-*N+1* session or surface this projection
to `knowledge-engine-web`, per the design doc's own "What this does not
do" and "No Web-facing API or UI for `AnswerFreshness`" notes.

A still later slice (2026-08-22, later still) added `mint_next_version`
below -- the design doc's own "next small, coherent slice" once the
`AnswerFreshness` projection existed: "a caller that mints a version-*N+1*
session ... and calls `supersede_session()` on the prior version once
*N+1* reaches `COMPLETED`" (see the design doc's "Relationship to
AI-FRD-5's exit criteria" section). Unlike everything else in this module,
`mint_next_version` is not a pure function over already-fetched data -- it
is itself the orchestrator for one version transition, the same "this is
the trigger itself, so it does I/O" exception `apply_narrative_touching_flips`
already is. It calls `run_research_question` a second time (same question
text, same `research_question_id` thread, `answer_version=prior + 1`,
`supersedes_session_id=prior.session_id`) -- version *N+1* is a brand-new
session with its own full workflow/synthesis/verification/close-gate run,
never a second synthesis event folded into the prior session, per the
design doc's "Why a whole new session, not a second event in the same
session." Only once that new run's own `close_result.status` reaches
`COMPLETED` does the prior version get superseded
(`SessionRepository.supersede_session`); a version-*N+1* run that ends
`BLOCKED` instead leaves the prior version exactly as it was --
`COMPLETED`, un-superseded -- per "Interaction with session close gates."
Deliberately does not decide *when* to mint a new version at all (a
person, a scheduled policy, `ke-ai session-freshness`'s own
recommendation) -- that remains the still-open product/policy question the
design doc's "What this does not do" section names.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from knowledge_engine_ai.copilot.discovery_policy import FederatedDiscoveryPolicy
from knowledge_engine_ai.copilot.run_research_question import (
    ResearchQuestionResult,
    run_research_question,
)
from knowledge_engine_ai.ke_client import (
    FederatedCandidateRecord,
    FederatedCoverageReportResult,
    FederatedDiscoverHistoryResult,
    SearchCoverageReport,
)
from knowledge_engine_ai.llm import LocalLLM
from knowledge_engine_ai.orchestrator.parallel_retrieval import ExternalDiscoveryCallable
from knowledge_engine_ai.orchestrator.verification import CITATION_PATTERN
from knowledge_engine_ai.sessions.models import ResearchEvent, ResearchSession, SessionStatus
from knowledge_engine_ai.sessions.repository import (
    NarrativeAlreadyInvalidatedError,
    SessionRepository,
    UnknownSessionError,
)

# A conservative, documented, overridable default -- not a claim about how
# quickly the scholarly literature actually changes. Callers with a
# different tolerance (e.g. a person requesting freshness ad hoc) should
# pass their own `max_age_seconds`.
DEFAULT_MAX_AGE_SECONDS: float = float(7 * 24 * 60 * 60)  # 7 days

_PUBLICATION_STATUS_FLAGS: tuple[str, ...] = (
    "retracted",
    "corrected",
    "expression_of_concern",
    "withdrawn",
)


class ResearchFreshnessError(ValueError):
    """A `SearchCoverageReport.created_at` timestamp could not be parsed."""


@dataclasses.dataclass(frozen=True)
class RerunRecommendation:
    """Whether a fresh federated-discovery run is warranted, and the specific reason why.

    `last_run`/`age_seconds` are `None` only when `history.runs` is empty --
    no prior recorded search for this tracked question is itself the
    reason a rerun (really, a first run) is recommended.
    """

    recommended: bool
    reason: str
    last_run: SearchCoverageReport | None
    age_seconds: float | None


def assess_rerun_need(
    history: FederatedDiscoverHistoryResult,
    *,
    now: datetime,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> RerunRecommendation:
    """Recommend whether to run `federated_discover()` again for this tracked question.

    Two independent, deterministic triggers, evaluated in order:

    1. No run has ever been recorded, or the most recent recorded run did
       not complete (`completeness != "complete"`) -- a rerun may recover
       providers that did not finish, regardless of age.
    2. The most recent *complete* run is older than `max_age_seconds`.

    A complete, recent run recommends against rerunning -- provider count
    and candidate count are never read here; only Core's own recorded
    `completeness` and `created_at` are, matching this project's
    "provider diversity is a retrieval signal, not a confidence shortcut"
    rule applied to freshness reasoning too.
    """

    if not history.runs:
        return RerunRecommendation(
            recommended=True,
            reason=("No federated-discovery run has ever been recorded for this tracked question."),
            last_run=None,
            age_seconds=None,
        )

    last_run = _most_recent_run(history.runs)
    age_seconds = _age_seconds(last_run.created_at, now)

    if last_run.completeness != "complete":
        return RerunRecommendation(
            recommended=True,
            reason=(
                f"The most recent recorded run ({last_run.search_run_id}) finished with "
                f"completeness={last_run.completeness!r}, not 'complete'; a rerun may "
                "recover the providers that did not finish."
            ),
            last_run=last_run,
            age_seconds=age_seconds,
        )

    if age_seconds > max_age_seconds:
        return RerunRecommendation(
            recommended=True,
            reason=(
                f"The most recent recorded run ({last_run.search_run_id}) completed "
                f"{age_seconds:.0f}s ago, past the configured {max_age_seconds:.0f}s "
                "freshness threshold."
            ),
            last_run=last_run,
            age_seconds=age_seconds,
        )

    return RerunRecommendation(
        recommended=False,
        reason=(
            f"The most recent recorded run ({last_run.search_run_id}) completed fully "
            f"{age_seconds:.0f}s ago, within the configured {max_age_seconds:.0f}s "
            "freshness threshold."
        ),
        last_run=last_run,
        age_seconds=age_seconds,
    )


@dataclasses.dataclass(frozen=True)
class PublicationStatusFlip:
    """One candidate whose publication-status flag newly reads asserted-`True`.

    `flag` is one of `_PUBLICATION_STATUS_FLAGS`. "Newly" means at least one
    provider observation in `current` asserts the flag `True` while no
    provider observation for the same candidate in `previous` did --
    `previous` reporting `False` or `None` (not reported) are treated alike
    as "not yet flagged," matching `discovery_policy.py`'s own
    "absent is not negative, but also not a status to diff against" posture.
    """

    canonical_id: str
    title: str
    flag: str


@dataclasses.dataclass(frozen=True)
class CandidateFreshnessDiff:
    """What changed between two specific past runs' full candidate snapshots.

    `newly_discovered` and `newly_flagged` are independent: a candidate can
    appear in `newly_discovered` only (first time this question's search
    ever recorded it) or in `newly_flagged` only (already known, now
    carries a new publication-status assertion) -- never both, since a
    brand-new candidate has nothing in `previous` to diff a flag against.
    """

    newly_discovered: tuple[FederatedCandidateRecord, ...]
    newly_flagged: tuple[PublicationStatusFlip, ...]


def diff_candidate_snapshots(
    previous: FederatedCoverageReportResult,
    current: FederatedCoverageReportResult,
) -> CandidateFreshnessDiff:
    """Diff two point-lookup snapshots by Core's own `canonical_id`.

    Both snapshots ordinarily come from two `federated_coverage_report()`
    calls for the same tracked question's two most recent runs (oldest as
    `previous`, newest as `current`), but this function does not itself
    fetch, order, or select runs -- that remains the caller's job (see
    `assess_rerun_need` above for the separate "is a rerun warranted"
    question, and `cli.py`'s `research-freshness` command for a caller that
    does both). A run recorded before Core's candidate-snapshot follow-up
    existed carries an honest empty `candidates` tuple (not a fabricated
    one); diffing against it reports every current candidate as newly
    discovered, which is the accurate description of "we have no earlier
    snapshot to compare against," not a false positive.
    """

    previous_by_id = {candidate.canonical_id: candidate for candidate in previous.candidates}
    current_by_id = {candidate.canonical_id: candidate for candidate in current.candidates}

    newly_discovered = tuple(
        candidate
        for canonical_id, candidate in current_by_id.items()
        if canonical_id not in previous_by_id
    )

    newly_flagged: list[PublicationStatusFlip] = []
    for canonical_id, candidate in current_by_id.items():
        previous_candidate = previous_by_id.get(canonical_id)
        if previous_candidate is None:
            continue
        for flag in _PUBLICATION_STATUS_FLAGS:
            if _any_observation_asserts(candidate, flag) and not _any_observation_asserts(
                previous_candidate, flag
            ):
                newly_flagged.append(
                    PublicationStatusFlip(
                        canonical_id=canonical_id, title=candidate.title, flag=flag
                    )
                )

    return CandidateFreshnessDiff(
        newly_discovered=newly_discovered,
        newly_flagged=tuple(newly_flagged),
    )


@dataclasses.dataclass(frozen=True)
class NarrativeTouchingFlip:
    """One `PublicationStatusFlip` the crosswalk confirmed actually touches a session's narrative.

    "Touches" means: the flagged candidate's DOI matches a DOI from the
    session's own retrieval step, *and* at least one evidence record from
    that same paper was actually cited (`[evidence_record_id]`,
    `verification.CITATION_PATTERN`) in the session's persisted narrative --
    not merely retrieved as a discovery lead. `cited_evidence_record_ids`
    names every one of the session's own evidence-record ids from that DOI
    that was cited (there can be more than one paper->evidence-record edge
    for the same DOI); it is never empty on a returned `NarrativeTouchingFlip`.
    """

    flip: PublicationStatusFlip
    doi: str
    cited_evidence_record_ids: tuple[str, ...]


def _usable_retrieval_doi(doi: str | None) -> bool:
    # Never repair a corrupted identifier into a different publication's DOI.
    if not doi:
        return False
    return not any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in "\u2028\u2029" for c in doi)


def session_retrieval_dois(events: Sequence[ResearchEvent]) -> dict[str, str]:
    """Map each of a session's own retrieved evidence-record ids to its paper's DOI.

    Built from `ResearchEvent.source_dois` -- additive, parallel to the
    pre-existing `source_ids` (see `sessions/models.py`), populated by the
    two retrieval-step events `orchestrator/workflow.py` records. Identified
    structurally (any event whose `source_ids`/`source_dois` pair up), not
    by workflow-node name, so this stays correct even if a future retrieval
    branch is added under a new node. An event from before `source_dois`
    existed contributes nothing here (empty `source_dois`), which is the
    correct "DOI unknown for this old record," never "no DOI" -- and an
    event whose paper had no DOI contributes an empty string, filtered out
    below, since an empty DOI can never legitimately match a flagged
    candidate's own DOI.

    A caller feeds this a session's *own* full event log
    (`SessionRepository.list_events(session_id)`), not this function --
    matching `assess_rerun_need`/`diff_candidate_snapshots`'s "caller owns
    the repository/CLI call" boundary above.
    """

    dois: dict[str, str] = {}
    for event in events:
        for evidence_record_id, doi in zip(event.source_ids, event.source_dois, strict=False):
            if _usable_retrieval_doi(doi) and evidence_record_id not in dois:
                dois[evidence_record_id] = doi
    return dois


def crosswalk_publication_status_flips(
    flips: tuple[PublicationStatusFlip, ...],
    *,
    current: FederatedCoverageReportResult,
    retrieval_dois: Mapping[str, str],
    narrative: str,
) -> tuple[NarrativeTouchingFlip, ...]:
    """Which of `flips` actually touch `narrative`'s cited evidence, per "the crosswalk."

    For each flip: 1) look up its `canonical_id` in `current.candidates` to
    get the flagged candidate's own DOI (a flip whose candidate is missing
    from `current`, or whose candidate carries no DOI, cannot be crosswalked
    and is skipped -- Core's own `canonical_id`/`doi` are read verbatim,
    never re-derived); 2) find every one of the session's own retrieval-step
    evidence-record ids that share that DOI (`retrieval_dois`, typically
    built by `session_retrieval_dois()` above); 3) keep only the ones that
    were actually cited in `narrative` (`CITATION_PATTERN.findall`, the
    same pattern `verification.py`/`session_report.py` already share). A
    flip with a DOI match but no citation match is a discovery lead the
    session never promoted to a claim -- a freshness signal only,
    correctly absent from the returned tuple, per the design doc's own
    "the retracted/corrected work was a discovery lead S never promoted to
    a cited claim" rule. Order-preserving over `flips`; does not itself
    decide invalidates-versus-qualifies -- that split reads
    `NarrativeTouchingFlip.flip.flag` (see "Invalidates versus qualifies"
    in the design doc) and is intentionally left to the still-future
    trigger-wiring slice.
    """

    candidates_by_id = {candidate.canonical_id: candidate for candidate in current.candidates}
    cited_evidence_record_ids = frozenset(CITATION_PATTERN.findall(narrative))

    evidence_record_ids_by_doi: dict[str, list[str]] = {}
    for evidence_record_id, doi in retrieval_dois.items():
        if _usable_retrieval_doi(doi):
            evidence_record_ids_by_doi.setdefault(doi, []).append(evidence_record_id)

    touching: list[NarrativeTouchingFlip] = []
    for flip in flips:
        candidate = candidates_by_id.get(flip.canonical_id)
        if candidate is None or not candidate.doi:
            continue
        matching_ids = evidence_record_ids_by_doi.get(candidate.doi, ())
        cited_matching_ids = tuple(
            evidence_record_id
            for evidence_record_id in matching_ids
            if evidence_record_id in cited_evidence_record_ids
        )
        if cited_matching_ids:
            touching.append(
                NarrativeTouchingFlip(
                    flip=flip,
                    doi=candidate.doi,
                    cited_evidence_record_ids=cited_matching_ids,
                )
            )

    return tuple(touching)


_INVALIDATING_FLAGS: frozenset[str] = frozenset({"retracted", "withdrawn"})
_QUALIFYING_FLAGS: frozenset[str] = frozenset({"corrected", "expression_of_concern"})
_NARRATIVE_INVALIDATED_NODE = "narrative_invalidated"
_TRIGGER_EXECUTOR_TYPE = "deterministic_policy"


@dataclasses.dataclass(frozen=True)
class NarrativeFreshnessTriggerResult:
    """What `apply_narrative_touching_flips` did with one batch of `NarrativeTouchingFlip`s.

    Implements `docs/roadmap/answer_session_versioning_design.md`'s
    "Invalidates versus qualifies" split: `retracted`/`withdrawn` flips
    invalidate (a claim resting on that record can no longer be treated as
    supported by it at all); `corrected`/`expression_of_concern` flips
    qualify (the claim may still stand, but must carry a visible caveat).
    Both are version-transition triggers per the design doc; only the
    invalidating half is durably recorded by this call. `qualifying` is
    returned for an immediate caller (logging, an ad hoc report) to act on,
    not persisted -- the `AnswerFreshness` read-side projection that would
    track a durable `pending_flips` list does not exist yet (see the design
    doc's own "What this does not do").

    `invalidating`/`qualifying` report every touching flip found in this
    call's input, regardless of whether `narrative_invalidated_event` ended
    up set -- `narrative_invalidated_at` is set at most once per session
    (`SessionRepository.record_narrative_invalidation`'s own guard), so a
    second invalidating flip in the same batch, or a call against a session
    an earlier batch already invalidated, is still reported here but
    recorded nowhere new. `already_invalidated` distinguishes that case
    (invalidating flips were found, but the session was already
    invalidated before this call) from "an event was newly appended this
    call" (`narrative_invalidated_event is not None`) and from "no
    invalidating flip was present at all" (`invalidating == ()`).
    """

    invalidating: tuple[NarrativeTouchingFlip, ...]
    qualifying: tuple[NarrativeTouchingFlip, ...]
    already_invalidated: bool
    narrative_invalidated_event: ResearchEvent | None


def apply_narrative_touching_flips(
    session_repository: SessionRepository,
    touching_flips: Sequence[NarrativeTouchingFlip],
    *,
    session_id: str,
    now: str | None = None,
) -> NarrativeFreshnessTriggerResult:
    """Decide invalidates-versus-qualifies for one batch of crosswalked flips, and act on it.

    `crosswalk_publication_status_flips` above already decided *which*
    flips touch a session's own cited narrative; this function decides what
    to *do* about each one, per the design doc's "Invalidates versus
    qualifies" section:

    - `retracted`/`withdrawn` -- calls
      `SessionRepository.record_narrative_invalidation`, naming the
      specific `canonical_id`/`doi`/`flag`/cited evidence-record ids in the
      appended event's `notes`, exactly as
      "Releaseability reacts to an invalidating flip immediately" specifies.
      Only the *first* invalidating flip in `touching_flips` is ever
      recorded -- `narrative_invalidated_at` is set at most once per
      session by design, and this function checks the session's current
      state first so a batch containing more than one invalidating flip,
      or a call against a session an earlier freshness-check pass already
      invalidated, never raises `NarrativeAlreadyInvalidatedError`. That
      precheck and the `record_narrative_invalidation` call below are not
      one atomic transaction, so this function also catches
      `NarrativeAlreadyInvalidatedError` around the call itself and treats
      it exactly like the precheck already-invalidated case, in case a
      concurrent freshness-check pass invalidates the same session in
      between: the guarantee that this function never raises
      `NarrativeAlreadyInvalidatedError` holds regardless of interleaving.
    - `corrected`/`expression_of_concern` -- nothing is persisted; see
      `NarrativeFreshnessTriggerResult`'s own docstring for why.

    Never touches `session.status` (`record_narrative_invalidation` itself
    already leaves it untouched, per the design doc) and never calls
    `supersede_session`, which belongs to a later, separate slice (minting
    a version-*N+1* session once one reaches `COMPLETED`).

    Does not itself run the crosswalk, fetch a session's events/narrative,
    or decide *when* a freshness check happens -- `touching_flips` is the
    caller's own `crosswalk_publication_status_flips()` result, matching
    this module's "caller owns the I/O" boundary for everything upstream of
    this function.
    """

    invalidating = tuple(flip for flip in touching_flips if flip.flip.flag in _INVALIDATING_FLAGS)
    qualifying = tuple(flip for flip in touching_flips if flip.flip.flag in _QUALIFYING_FLAGS)
    unrecognized = sorted(
        {
            flip.flip.flag
            for flip in touching_flips
            if flip.flip.flag not in _INVALIDATING_FLAGS and flip.flip.flag not in _QUALIFYING_FLAGS
        }
    )
    if unrecognized:
        raise ValueError(
            f"Unrecognized publication-status flag(s) in touching_flips: {unrecognized!r}; "
            f"expected one of {sorted(_INVALIDATING_FLAGS | _QUALIFYING_FLAGS)!r}."
        )

    if not invalidating:
        return NarrativeFreshnessTriggerResult(
            invalidating=(),
            qualifying=qualifying,
            already_invalidated=False,
            narrative_invalidated_event=None,
        )

    session = session_repository.get_session(session_id)
    if session is None:
        raise UnknownSessionError(f"No session with session_id {session_id!r}.")

    if session.narrative_invalidated_at is not None:
        return NarrativeFreshnessTriggerResult(
            invalidating=invalidating,
            qualifying=qualifying,
            already_invalidated=True,
            narrative_invalidated_event=None,
        )

    occurred_at = now if now is not None else _now_iso()
    first = invalidating[0]
    event = ResearchEvent(
        event_id=str(uuid.uuid4()),
        session_id=session_id,
        timestamp=occurred_at,
        workflow_node=_NARRATIVE_INVALIDATED_NODE,
        executor_type=_TRIGGER_EXECUTOR_TYPE,
        notes=(
            f"canonical_id={first.flip.canonical_id!r} doi={first.doi!r} "
            f"flag={first.flip.flag!r} "
            f"cited_evidence_record_ids={list(first.cited_evidence_record_ids)!r}"
        ),
    )
    try:
        session_repository.record_narrative_invalidation(event, invalidated_at=occurred_at)
    except NarrativeAlreadyInvalidatedError:
        # The `narrative_invalidated_at is None` precheck above and this
        # call are not one atomic transaction, so a concurrent
        # freshness-check pass (scheduled or request-driven) can invalidate
        # the same session in between: this call's own precheck sees
        # `None`, then loses the race and lands here instead of persisting.
        # That is exactly the "already invalidated" outcome the precheck
        # was trying to detect, just discovered a moment later -- treat it
        # the same way rather than letting the guard's raise escape this
        # function's own documented "never raises
        # `NarrativeAlreadyInvalidatedError`" guarantee.
        return NarrativeFreshnessTriggerResult(
            invalidating=invalidating,
            qualifying=qualifying,
            already_invalidated=True,
            narrative_invalidated_event=None,
        )

    return NarrativeFreshnessTriggerResult(
        invalidating=invalidating,
        qualifying=qualifying,
        already_invalidated=False,
        narrative_invalidated_event=event,
    )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _any_observation_asserts(candidate: FederatedCandidateRecord, flag: str) -> bool:
    return any(bool(getattr(observation, flag)) for observation in candidate.observations)


def _most_recent_run(runs: tuple[SearchCoverageReport, ...]) -> SearchCoverageReport:
    return max(runs, key=lambda run: _parse_timestamp(run.created_at))


def _age_seconds(created_at: str, now: datetime) -> float:
    return (now - _parse_timestamp(created_at)).total_seconds()


def _parse_timestamp(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ResearchFreshnessError(
            f"Could not parse `SearchCoverageReport.created_at` as an ISO 8601 timestamp: {value!r}"
        ) from exc


@dataclasses.dataclass(frozen=True)
class AnswerFreshness:
    """What a caller sees when asking "is this session's answer still fresh."

    Implements the sketch in
    `docs/roadmap/answer_session_versioning_design.md`'s "What a caller
    (Web, later) sees when asking 'is this answer still fresh'" section,
    with `pending_flips` typed as `NarrativeTouchingFlip` rather than the
    sketch's bare `PublicationStatusFlip` (see this module's docstring for
    why). A pure value object -- see `build_answer_freshness` for how one
    is assembled; nothing on this class queries anything itself.
    """

    session_id: str
    research_question_id: str | None
    answer_version: int
    status: SessionStatus
    supersedes_session_id: str | None
    superseded_by_session_id: str | None
    narrative_invalidated_at: str | None
    rerun_recommended: RerunRecommendation | None
    pending_flips: tuple[NarrativeTouchingFlip, ...]

    @property
    def releaseable(self) -> bool:
        """Mirrors the design doc's two-field check: `COMPLETED` and not since invalidated.

        Deliberately does not consult `pending_flips`: a *qualifying*
        pending flip leaves `releaseable` `True` (the narrative may still
        be shown, with the caveat `pending_flips` itself names), per the
        design doc's "Flagged, rerun recommended" state -- only an
        *invalidating* flip changes releaseability, and it does so by
        setting `narrative_invalidated_at` (via
        `apply_narrative_touching_flips`/
        `SessionRepository.record_narrative_invalidation`), not by this
        property inspecting flags itself.
        """

        return self.status is SessionStatus.COMPLETED and self.narrative_invalidated_at is None


def build_answer_freshness(
    session: ResearchSession,
    *,
    rerun_recommended: RerunRecommendation | None,
    pending_flips: tuple[NarrativeTouchingFlip, ...] = (),
    other_sessions_in_thread: Sequence[ResearchSession] = (),
) -> AnswerFreshness:
    """Assemble one `AnswerFreshness` from already-fetched data.

    Pure read-side projection, the same "caller owns the repository call"
    boundary `observability.build_session_trace` already follows: this
    function does not call `SessionRepository` or `ke_client` itself.

    - `rerun_recommended` is typically `assess_rerun_need`'s result for
      `session.research_question_id`'s run history, or `None` when the
      session has no tracked question at all (mirrors `cli.py`'s own
      "no research_question_id -> nothing to check" case).
    - `pending_flips` is typically `crosswalk_publication_status_flips`'s
      result for this session -- every touching flip found, invalidating
      or qualifying alike, regardless of whether an invalidating one has
      already been persisted to `session.narrative_invalidated_at`. A
      flip already resolved by a newer, `COMPLETED` version-*N+1* session
      is still "pending" here in the sense that this call has no way to
      know that on its own; a caller that mints version-*N+1* sessions
      (not yet built) would be the one to stop passing an already-resolved
      flip forward.
    - `other_sessions_in_thread` is typically
      `SessionRepository.list_sessions_for_research_question`'s result
      (any subset containing `session` itself is harmless -- it is simply
      never a match for "supersedes *this* session"). Used only to derive
      `superseded_by_session_id`: the first other session, if any, whose
      own `supersedes_session_id` equals `session.session_id`. At most one
      is expected to match in practice (a thread's version-*N+1* session is
      unique), but this does not itself validate that invariant.
    """

    superseded_by_session_id = next(
        (
            other.session_id
            for other in other_sessions_in_thread
            if other.session_id != session.session_id
            and other.supersedes_session_id == session.session_id
        ),
        None,
    )
    return AnswerFreshness(
        session_id=session.session_id,
        research_question_id=session.research_question_id,
        answer_version=session.answer_version,
        status=session.status,
        supersedes_session_id=session.supersedes_session_id,
        superseded_by_session_id=superseded_by_session_id,
        narrative_invalidated_at=session.narrative_invalidated_at,
        rerun_recommended=rerun_recommended,
        pending_flips=pending_flips,
    )


class SessionNotCompletedError(ValueError):
    """`mint_next_version` was called against a session that is not `COMPLETED`.

    Per the design doc's "Interaction with session close gates," only a
    session that itself reached `COMPLETED` (a released answer) is a
    meaningful subject for version-*N+1* minting -- the same precondition
    `SessionRepository.supersede_session` already enforces on the
    superseded side, checked here up front so a caller does not spend a
    full retrieval/synthesis run only to have supersession fail at the end.
    """


class MissingResearchQuestionIdError(ValueError):
    """`mint_next_version` was called against a session with no `research_question_id`.

    Version *N+1* must join the same thread as its predecessor
    (`ResearchSession.research_question_id`, the join key
    `SessionRepository.list_sessions_for_research_question` and Core's own
    `federated_discover_history`/`federated_coverage_report` key on). A
    session that predates AI-FRD-5's thread-identity threading has no
    thread to join.
    """


_ANSWER_SUPERSEDED_NODE = "answer_superseded"


@dataclasses.dataclass(frozen=True)
class VersionTransitionResult:
    """What `mint_next_version` did: a new session, and whether it superseded the prior one.

    `new_result` is the full `ResearchQuestionResult` of the version-*N+1*
    run -- always produced, since minting a version means actually running
    the composed pipeline again, not merely reserving an id or a row.
    `superseded` is `True` only when `new_result.close_result.status is
    SessionStatus.COMPLETED` and `SessionRepository.supersede_session` was
    actually called on the prior version; per the design doc's
    "Interaction with session close gates," a version-*N+1* run that ends
    `BLOCKED` instead leaves the prior version exactly as it was --
    `COMPLETED`, un-superseded -- `superseded=False`,
    `supersede_event=None` -- rather than retroactively invalidating a
    still-good prior answer because its replacement did not (yet) pan out.
    """

    new_result: ResearchQuestionResult
    superseded: bool
    supersede_event: ResearchEvent | None


def mint_next_version(
    session_repository: SessionRepository,
    prior_session_id: str,
    *,
    sources: Path,
    evidence: Path,
    llm: LocalLLM,
    limit: int = 5,
    external_discovery: ExternalDiscoveryCallable | None = None,
    discovery_policy: FederatedDiscoveryPolicy | None = None,
    ke_executable: str = "ke",
    timeout_seconds: float | None = None,
) -> VersionTransitionResult:
    """Mint a version-*N+1* session for `prior_session_id`'s thread, and supersede on success.

    Implements the design doc's "Why a whole new session, not a second
    event in the same session" and "Interaction with session close gates":
    version *N+1* is produced by a second, independent
    `run_research_question` call -- the prior session's own question text,
    the same `research_question_id` thread, `answer_version=prior.answer_version
    + 1`, `supersedes_session_id=prior_session_id` -- never a second
    synthesis event folded into the prior session. `prior_session_id`'s own
    session row is never rewritten; it is moved `COMPLETED -> SUPERSEDED`
    (an explicit `answer_superseded` `ResearchEvent` plus the status flip,
    via `SessionRepository.supersede_session`) only *after* the new version
    itself reaches `COMPLETED`. If the new version ends `BLOCKED` instead,
    the prior version is deliberately left exactly as it was -- `COMPLETED`,
    un-superseded -- so a degraded re-verification attempt never silently
    demotes a still-good prior answer; see `VersionTransitionResult`.

    Requires the prior session to be `COMPLETED` (raises
    `SessionNotCompletedError` otherwise) and to carry a
    `research_question_id` (raises `MissingResearchQuestionIdError`
    otherwise). Raises `UnknownSessionError` if `prior_session_id` does not
    exist.

    Does not itself decide *when* to mint a new version -- that remains the
    caller's job (a person, `ke-ai session-freshness`'s own
    `RerunRecommendation`, a future scheduled policy), matching this
    module's "reasoning/trigger logic lives here, the decision of when to
    invoke it lives with the caller" boundary throughout.
    """

    prior = session_repository.get_session(prior_session_id)
    if prior is None:
        raise UnknownSessionError(f"No session with session_id {prior_session_id!r}.")
    if prior.status is not SessionStatus.COMPLETED:
        raise SessionNotCompletedError(
            f"Session {prior_session_id!r} has status {prior.status.value!r}; only a "
            "COMPLETED session is a meaningful subject for version-minting."
        )
    if prior.research_question_id is None:
        raise MissingResearchQuestionIdError(
            f"Session {prior_session_id!r} has no research_question_id; it predates "
            "AI-FRD-5's thread-identity threading, so there is no thread for a new "
            "version to join."
        )

    new_result = run_research_question(
        prior.user_question_original,
        session_repository=session_repository,
        sources=sources,
        evidence=evidence,
        llm=llm,
        limit=limit,
        external_discovery=external_discovery,
        discovery_policy=discovery_policy,
        research_question_id=prior.research_question_id,
        answer_version=prior.answer_version + 1,
        supersedes_session_id=prior_session_id,
        ke_executable=ke_executable,
        timeout_seconds=timeout_seconds,
    )

    if new_result.close_result.status is not SessionStatus.COMPLETED:
        return VersionTransitionResult(
            new_result=new_result, superseded=False, supersede_event=None
        )

    occurred_at = _now_iso()
    supersede_event = ResearchEvent(
        event_id=str(uuid.uuid4()),
        session_id=prior_session_id,
        timestamp=occurred_at,
        workflow_node=_ANSWER_SUPERSEDED_NODE,
        executor_type=_TRIGGER_EXECUTOR_TYPE,
        notes=(
            f"superseded_by_session_id={new_result.session_id!r} "
            f"answer_version={prior.answer_version + 1}"
        ),
    )
    session_repository.supersede_session(supersede_event, updated_at=occurred_at)
    return VersionTransitionResult(
        new_result=new_result, superseded=True, supersede_event=supersede_event
    )


__all__ = [
    "DEFAULT_MAX_AGE_SECONDS",
    "AnswerFreshness",
    "CandidateFreshnessDiff",
    "MissingResearchQuestionIdError",
    "NarrativeFreshnessTriggerResult",
    "NarrativeTouchingFlip",
    "PublicationStatusFlip",
    "RerunRecommendation",
    "ResearchFreshnessError",
    "SessionNotCompletedError",
    "VersionTransitionResult",
    "apply_narrative_touching_flips",
    "assess_rerun_need",
    "build_answer_freshness",
    "crosswalk_publication_status_flips",
    "diff_candidate_snapshots",
    "mint_next_version",
    "session_retrieval_dois",
]
