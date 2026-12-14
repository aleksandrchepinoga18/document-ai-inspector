"""Internal E1.1 orchestration of the published-profile validation service."""

import asyncio
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from itertools import pairwise
from threading import BoundedSemaphore
from typing import Literal, TypedDict
from uuid import UUID, uuid4

from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, SQLAlchemyError, TimeoutError as PoolTimeout

from backend.comparison import validation
from backend.comparison.evidence_agent import (
    MAX_AGENT_CALLS, AgentMode, AgentPacket, AgentResolution, AgentState, EvidenceAgent,
)
from backend.documents.errors import DocumentError
from backend.references.service import Identity
from backend.retrieval.indexer import Embeddings
from backend.retrieval.policy import RetrievalCriteria
from backend.retrieval.qdrant import Qdrant
from backend.retrieval.search import search_references
from backend.rule_engine.contracts import Evaluation
from backend.rule_engine.engine import CompiledProgram


_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="validation-graph")
_WORK_SLOTS = BoundedSemaphore(2)
_MAX_STEPS = 9
_RUN_TIMEOUT_SECONDS = 90


@dataclass(frozen=True)
class RunIssue:
    stage: str | None
    code: str


@dataclass(frozen=True)
class ValidationRun:
    run_id: UUID
    status: Literal["completed", "failed"]
    report: validation.ValidationReport | None = None
    error: RunIssue | None = None
    warnings: tuple[RunIssue, ...] = ()
    reference_candidates: tuple[UUID, ...] = ()
    agent: AgentResolution | None = None


class _RunInput(TypedDict, total=False):
    run_id: UUID
    status: Literal["running", "completed", "failed"]


class _RunOutput(_RunInput, total=False):
    reference_candidates: tuple[UUID, ...]
    warnings: tuple[RunIssue, ...]
    error: RunIssue
    report: validation.ValidationReport
    agent: AgentResolution


class _State(_RunOutput, total=False):
    request: validation.ValidationRequest
    identity: Identity
    snapshot: validation._Snapshot
    plan: CompiledProgram
    evidence: validation._Evidence
    evaluation: Evaluation
    results: tuple[validation.RequirementResult, ...]
    search_query: str | None
    agent_state: AgentState


@dataclass(frozen=True)
class _Invocation:
    actor: Identity | None
    request: validation.ValidationRequest | Mapping[str, object]
    query: str | None


def _validate_request(_state: _State, invocation: _Invocation) -> _State:
    data = invocation.request
    if isinstance(data, validation.ValidationRequest):
        data = data.model_dump()
    request = validation.ValidationRequest.model_validate(data)
    query = invocation.query
    if query is not None:
        if not isinstance(query, str) or len(query) > 4000 or not query.strip() or "\0" in query:
            raise DocumentError("validation_search_query_invalid", "Invalid reference search query.", 422)
        query = query.strip()
    return {"request": request, "search_query": query}


def _resolve_identity(state: _State, invocation: _Invocation) -> _State:
    actor = invocation.actor
    validation._validation_subject(actor, state["request"])
    assert actor is not None
    return {"identity": actor}


def _plan(state: _State, _invocation: _Invocation) -> _State:
    return {"plan": validation._compile(state["snapshot"].manifest)}


def _execute(state: _State, _invocation: _Invocation) -> _State:
    return {"evaluation": validation.evaluate_program(state["plan"], state["evidence"].inputs)}


def _resolve_uncertainty(state: _State, _invocation: _Invocation) -> _State:
    return {"results": validation._resolve_uncertainty(
        state["snapshot"].manifest, state["evidence"], state["evaluation"],
    )}


def _bounded_operation(operation: Callable[[_State, _Invocation], _State], stage: str, timeout: float):
    async def attempt(state: _State, invocation: _Invocation) -> _State:
        if not _WORK_SLOTS.acquire(blocking=False):
            return {"status": "failed", "error": RunIssue(stage, "validation_busy")}
        try:
            task = _WORKERS.submit(operation, state, invocation)
        except BaseException:
            _WORK_SLOTS.release()
            raise
        # A timed-out synchronous read can still be running. Hold its slot until it exits.
        task.add_done_callback(lambda _: _WORK_SLOTS.release())
        return await asyncio.wrap_future(task)

    async def run(state: _State, invocation: _Invocation) -> _State:
        try:
            async with asyncio.timeout(timeout):
                try:
                    return await attempt(state, invocation)
                except OperationalError as exc:
                    sqlstate = getattr(exc.orig, "sqlstate", None)
                    if stage != "resolve_publication_and_documents" or not (
                        exc.connection_invalidated or sqlstate is None or sqlstate.startswith("08")
                    ):
                        raise
                    # The initial read-only transaction has ended. Retry once within the same budget.
                    return await attempt(state, invocation)
        except TimeoutError:
            code = "validation_operation_timeout"
        except DocumentError as exc:
            code = exc.code
        except PoolTimeout:
            code = "validation_database_timeout"
        except SQLAlchemyError as exc:
            sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
            code = "validation_database_timeout" if sqlstate == "57014" else "validation_database_failed"
        except ValidationError:
            code = "validation_request_invalid" if stage == "validate_request" else "validation_internal_error"
        except OSError:
            code = "validation_storage_unavailable"
        except Exception:
            code = "validation_internal_error"
        return {"status": "failed", "error": RunIssue(stage, code)}

    return run


def _node(operation: Callable[[_State, _Invocation], _State], stage: str, timeout: float):
    run_operation = _bounded_operation(operation, stage, timeout)

    async def run(state: _State, runtime: Runtime[_Invocation]) -> _State:
        return await run_operation(state, runtime.context)

    return run


def _step_limit(max_steps: int, agent_mode: AgentMode, agent_budget: int) -> int:
    if agent_mode != "disabled" and max_steps == _MAX_STEPS:
        # Start, choose/execute pairs, one exhaustion check, one replay, and finish.
        return max_steps + 4 + 2 * agent_budget
    return max_steps


def _validation_run(state: _State) -> ValidationRun:
    run_id = state["run_id"]
    if state["status"] == "failed":
        return ValidationRun(run_id, "failed", error=state["error"])
    return ValidationRun(run_id, "completed", state["report"], warnings=state.get("warnings", ()),
                         reference_candidates=state.get("reference_candidates", ()), agent=state.get("agent"))


class _ValidationPipeline:
    """Shared validation and agent operations for graph and sequential orchestration."""

    def __init__(
        self, service: validation.ValidationService, retrieval: tuple[Qdrant, Embeddings] | None,
        agent_mode: AgentMode, agent_budget: int,
    ):
        self._service = service
        self._retrieval = retrieval
        self._agent = EvidenceAgent(service, retrieval, agent_mode, agent_budget)

    def validation_operations(self):
        return (
            ("validate_request", _validate_request),
            ("resolve_identity", _resolve_identity),
            ("resolve_publication_and_documents", self._snapshot),
            ("search_references", self._search),
            ("plan_checks", _plan),
            ("extract_evidence", self._extract),
            ("execute_checks", _execute),
            ("resolve_uncertainty", _resolve_uncertainty),
            ("finalize_report", self._finalize),
        )

    def agent_operations(self):
        return (
            ("agent_start", self._agent_start), ("agent_choose", self._agent_choose),
            ("agent_execute", self._agent_execute), ("agent_revalidate", self._agent_revalidate),
            ("agent_finish", self._agent_finish),
        )

    @staticmethod
    def after_baseline(state: _State):
        if state["status"] == "failed":
            return "failed"
        return "unknown" if any(item.decision.status == "unknown" for item in state["results"]) else "known"

    @staticmethod
    def after_selection(state: _State):
        if state["status"] == "failed":
            return "failed"
        return "finish" if state["agent_state"].resolution.reason else "execute"

    @staticmethod
    def after_tool(state: _State):
        if state["status"] == "failed":
            return "failed"
        agent = state["agent_state"]
        if agent.resolution.reason:
            return "finish"
        return "revalidate" if agent.recheck_fragment else "choose"

    @staticmethod
    def _packet(state: _State) -> AgentPacket:
        return AgentPacket(state["run_id"], state["request"], state["identity"], state["snapshot"],
                           state["evidence"], state["results"])

    def _agent_start(self, state: _State, _invocation: _Invocation) -> _State:
        return {"agent_state": self._agent.start(self._packet(state))}

    def _agent_choose(self, state: _State, _invocation: _Invocation) -> _State:
        return {"agent_state": self._agent.choose(self._packet(state), state["agent_state"])}

    def _agent_execute(self, state: _State, _invocation: _Invocation) -> _State:
        return {"agent_state": self._agent.execute(self._packet(state), state["agent_state"])}

    def _agent_revalidate(self, state: _State, invocation: _Invocation) -> _State:
        agent = state["agent_state"]
        fragment = agent.recheck_fragment
        assert fragment is not None
        packet = self._packet(state)
        self._service._recheck(packet.identity, packet.request, packet.snapshot)
        evidence = self._extract(state, invocation)["evidence"]
        evaluation = validation.evaluate_program(state["plan"], evidence.inputs)
        results = validation._resolve_uncertainty(packet.snapshot.manifest, evidence, evaluation)
        updates: _State = {"agent_state": replace(agent, recheck_fragment=None, replayed=True)}
        for previous, current in zip(packet.results, results, strict=True):
            if current.rule_id != str(fragment.rule_id):
                if current != previous:
                    return updates
                continue
            facts = (*current.subject_evidence, *current.reference_evidence)
            if current.decision.status == "unknown" or not any(
                fact.pin == fragment.pin and fact.citations == fragment.citations for fact in facts
            ):
                return updates
        resolved = replace(agent.resolution, reason="resolved")
        return {"agent_state": replace(agent, resolution=resolved, recheck_fragment=None, replayed=True),
                "evidence": evidence, "evaluation": evaluation, "results": results}

    def _agent_finish(self, state: _State, _invocation: _Invocation) -> _State:
        resolution = self._agent.finish(self._packet(state), state["agent_state"])
        warnings = state.get("warnings", ())
        if resolution.planner_issue:
            warnings += (RunIssue("agent_choose", resolution.planner_issue),)
        if resolution.reason == "reference_search_unavailable":
            warnings += (RunIssue("agent_execute", resolution.reason),)
        return {"agent": resolution, "warnings": warnings}

    def _snapshot(self, state: _State, _invocation: _Invocation) -> _State:
        return {"snapshot": validation._load_snapshot(
            self._service.primary, state["identity"], state["request"],
        )}

    def _search(self, state: _State, _invocation: _Invocation) -> _State:
        query = state["search_query"]
        if query is None:
            return {}
        if self._retrieval is None:
            return {"warnings": (RunIssue("search_references", "reference_search_unavailable"),)}
        data = state["request"]
        qdrant, embedder = self._retrieval
        try:
            result = search_references(
                self._service.primary, self._service.storage, self._service.settings, qdrant, embedder,
                state["identity"], RetrievalCriteria(data.project_id, data.authority, data.scope), query,
                top_k=10,
            )
        except DocumentError as exc:
            if exc.code != "reference_search_unavailable":
                raise
            return {"warnings": (RunIssue("search_references", exc.code),)}
        # Only the published candidates already covered by final SQL re-admission may leave the graph.
        published = state["snapshot"].references
        candidates = dict.fromkeys(hit.chunk.version_id for hit in result.hits if hit.chunk.version_id in published)
        return {"reference_candidates": tuple(candidates)}

    def _extract(self, state: _State, _invocation: _Invocation) -> _State:
        return {"evidence": validation._extract_evidence(
            state["snapshot"], state["request"], self._service.storage, self._service.settings,
        )}

    def _finalize(self, state: _State, _invocation: _Invocation) -> _State:
        report = validation._build_report(
            state["request"], state["run_id"], state["evaluation"].profile_revision,
            state["evidence"].documents, state["results"],
        )
        validation._serialize_report(report)
        self._service._verify_originals(state["snapshot"])
        self._service._recheck(state["identity"], state["request"], state["snapshot"])
        return {"report": report, "status": "completed"}


class PublishedValidationGraph(_ValidationPipeline):
    """Run from trusted server code with an identity resolved by the application."""

    def __init__(
        self, service: validation.ValidationService, *,
        retrieval: tuple[Qdrant, Embeddings] | None = None, operation_timeout: float = 30,
        max_steps: int = _MAX_STEPS, agent_mode: AgentMode = "disabled", agent_budget: int = MAX_AGENT_CALLS,
    ):
        if not 0 < operation_timeout <= 30 or not 1 <= max_steps <= _MAX_STEPS:
            raise ValueError("Invalid validation graph limits.")
        if agent_mode not in {"disabled", "deterministic", "ollama"} or not 1 <= agent_budget <= MAX_AGENT_CALLS:
            raise ValueError("Invalid evidence agent settings.")
        super().__init__(service, retrieval, agent_mode, agent_budget)
        self._max_steps = _step_limit(max_steps, agent_mode, agent_budget)
        nodes = self.validation_operations()
        builder = StateGraph(_State, context_schema=_Invocation, input_schema=_RunInput, output_schema=_RunOutput)
        builder.add_edge(START, nodes[0][0])
        for name, operation in nodes:
            builder.add_node(name, _node(operation, name, operation_timeout))
        for (name, _), (next_name, _) in pairwise(nodes[:-1]):
            builder.add_conditional_edges(name, lambda state: state["status"] == "failed",
                                          {True: END, False: next_name})
        if agent_mode == "disabled":
            builder.add_conditional_edges("resolve_uncertainty", lambda state: state["status"] == "failed",
                                          {True: END, False: "finalize_report"})
        else:
            self._add_agent(builder, operation_timeout)
        builder.add_edge(nodes[-1][0], END)
        self._graph = builder.compile(checkpointer=False)

    async def run(
        self, actor: Identity | None, request: validation.ValidationRequest | Mapping[str, object], *,
        reference_query: str | None = None,
    ) -> ValidationRun:
        run_id = uuid4()
        try:
            # Evidence and identity must stay local even if tracing is enabled in the host.
            with tracing_context(enabled=False):
                async with asyncio.timeout(_RUN_TIMEOUT_SECONDS):
                    state = await self._graph.ainvoke(
                        {"run_id": run_id, "status": "running"},
                        # LangGraph counts its initial input superstep as well.
                        {"recursion_limit": self._max_steps + 1},
                        context=_Invocation(actor, request, reference_query),
                    )
        except GraphRecursionError:
            return ValidationRun(run_id, "failed", error=RunIssue(None, "validation_step_limit"))
        except TimeoutError:
            return ValidationRun(run_id, "failed", error=RunIssue(None, "validation_run_timeout"))
        return _validation_run(state)

    def _add_agent(self, builder: StateGraph, timeout: float) -> None:
        for name, operation in self.agent_operations():
            builder.add_node(name, _node(operation, name, timeout))

        builder.add_conditional_edges("resolve_uncertainty", self.after_baseline, {
            "failed": END, "unknown": "agent_start", "known": "finalize_report",
        })
        builder.add_conditional_edges("agent_choose", self.after_selection, {
            "failed": END, "finish": "agent_finish", "execute": "agent_execute",
        })
        builder.add_conditional_edges("agent_execute", self.after_tool, {
            "failed": END, "finish": "agent_finish", "revalidate": "agent_revalidate", "choose": "agent_choose",
        })
        builder.add_conditional_edges("agent_revalidate", self.after_tool, {
            "failed": END, "finish": "agent_finish", "choose": "agent_choose",
        })
        builder.add_conditional_edges("agent_start", lambda state: state["status"] == "failed",
                                      {True: END, False: "agent_choose"})
        builder.add_conditional_edges("agent_finish", lambda state: state["status"] == "failed",
                                      {True: END, False: "finalize_report"})
