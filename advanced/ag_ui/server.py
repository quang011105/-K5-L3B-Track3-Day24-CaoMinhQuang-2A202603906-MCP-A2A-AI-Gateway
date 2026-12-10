"""Bonus 2: AG-UI SSE backend wrapping `solve_case` without modifying it."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import uvicorn
from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import AGUI_MEDIA_TYPE, EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

SolverFn = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], Any]

_CASE_RE = re.compile(r"\b(L3[AB]_[A-Z0-9_-]{2,40}|CASE_[A-Z0-9_-]{1,40})\b")
_INDEX_HTML_PATH = Path(__file__).with_name("index.html")


class ObservingGateway:
    """Wraps ResilientGateway to emit AG-UI TOOL_CALL_* events (summary only, no raw PII)."""

    def __init__(self, inner: Any, queue: asyncio.Queue[BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def forget_case(self, case_id: str) -> None:
        if hasattr(self._inner, "forget_case"):
            self._inner.forget_case(case_id)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id = f"tc_{secrets.token_hex(6)}"
        args_payload = json.dumps({"case_id": case_id, **arguments}, ensure_ascii=False)
        self._queue.put_nowait(
            ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name)
        )
        self._queue.put_nowait(ToolCallArgsEvent(tool_call_id=call_id, delta=args_payload))
        self._queue.put_nowait(ToolCallEndEvent(tool_call_id=call_id))

        retries_before = getattr(getattr(self._inner, "stats", None), "retries", 0)
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            self._queue.put_nowait(
                ToolCallResultEvent(
                    message_id=f"msg_{secrets.token_hex(6)}",
                    tool_call_id=call_id,
                    content=json.dumps({"error": str(exc)}, ensure_ascii=False),
                    role="tool",
                )
            )
            raise

        retries_after = getattr(getattr(self._inner, "stats", None), "retries", 0)
        data = evidence.get("data") or {}
        summary = {
            "evidence_ref": evidence.get("evidence_ref"),
            "domain": evidence.get("domain"),
            "found": data.get("found", True),
            "retries": max(0, retries_after - retries_before),
        }
        self._queue.put_nowait(
            ToolCallResultEvent(
                message_id=f"msg_{secrets.token_hex(6)}",
                tool_call_id=call_id,
                content=json.dumps(summary, ensure_ascii=False),
                role="tool",
            )
        )
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, "")


class ObservingTrace:
    """Wraps TraceWriter to write to a separate trace file and emit STEP_* + STATE_DELTA."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue
        self._open_steps: list[str] = []

    def emit(
        self,
        *,
        case_id: str,
        event_type: str,
        actor: str,
        target: str | None = None,
        decision_code: str | None = None,
        tool_name: str | None = None,
        evidence_refs: list[str] | None = None,
        attributes: dict[str, str | int | float | bool | None] | None = None,
    ) -> dict[str, Any]:
        event = self._inner.emit(
            case_id=case_id,
            event_type=event_type,
            actor=actor,
            target=target,
            decision_code=decision_code,
            tool_name=tool_name,
            evidence_refs=evidence_refs,
            attributes=attributes,
        )

        if event_type == "task_assigned" and target:
            self._open_steps.append(target)
            self._queue.put_nowait(StepStartedEvent(step_name=target))
        elif event_type == "handoff" and actor in self._open_steps:
            self._open_steps.remove(actor)
            self._queue.put_nowait(StepFinishedEvent(step_name=actor))
        elif event_type == "verification_completed" and actor in self._open_steps:
            self._open_steps.remove(actor)
            self._queue.put_nowait(StepFinishedEvent(step_name=actor))

        safe_item = {
            "event_type": event["event_type"],
            "actor": event["actor"],
            "target": event.get("target"),
            "decision_code": event.get("decision_code"),
            "tool_name": event.get("tool_name"),
            "evidence_refs": event.get("evidence_refs", []),
            "occurred_at": event["occurred_at"],
        }
        self._queue.put_nowait(
            StateDeltaEvent(
                delta=[{"op": "add", "path": "/timeline/-", "value": safe_item}]
            )
        )
        return event

    def close_open_steps(self) -> None:
        while self._open_steps:
            step = self._open_steps.pop()
            self._queue.put_nowait(StepFinishedEvent(step_name=step))


def answer_followup_from_output(question: str, output: dict[str, Any]) -> str:
    """Deterministic QA strictly grounded in the already-computed case output."""
    q = question.lower()
    cid = output.get("case_id", "")
    assessment = output.get("assessment", {})
    fin = output.get("financial_resolution", {})
    rca = output.get("root_cause_analysis", {})
    conflicts = output.get("data_conflicts", [])
    refs = output.get("evidence_refs", [])
    actions = output.get("resolution_actions", [])

    if any(k in q for k in ("hoàn", "tiền", "bao nhiêu", "refund", "brl", "amount")):
        amt = fin.get("recommended_refund_brl", 0.0)
        cur = fin.get("currency", "BRL")
        lines = fin.get("refund_lines") or []
        if lines:
            detail = "; ".join(
                f"{ln['reason_code']}: {ln['amount_brl']:.2f} {cur} (entity={ln['entity_id']})"
                for ln in lines
            )
            return f"Case {cid} đề xuất hoàn {amt:.2f} {cur}. Chi tiết: {detail}."
        return f"Case {cid} không hoàn tiền ({amt:.2f} {cur})."

    if any(k in q for k in ("ai chịu", "trách nhiệm", "lỗi của ai", "responsible", "party")):
        parties = rca.get("responsible_parties") or []
        if not parties:
            return f"Case {cid} không xác định bên chịu trách nhiệm."
        desc = ", ".join(
            f"{p['party_type']}" + (f" ({p['party_id']})" if p.get("party_id") else "")
            for p in parties
        )
        return f"Bên chịu trách nhiệm cho case {cid}: {desc}."

    if any(k in q for k in ("bằng chứng", "evidence", "ref")):
        if not refs:
            return f"Case {cid} không trích dẫn evidence_ref nào."
        return f"Case {cid} trích dẫn {len(refs)} bằng chứng: {', '.join(refs)}."

    if any(k in q for k in ("xung đột", "conflict")):
        if not conflicts:
            return f"Case {cid} không ghi nhận xung đột nguồn dữ liệu (data_conflicts rỗng)."
        desc = "; ".join(
            f"{c['field']} ({'/'.join(c['sources'])} → chọn {c['selected_source']}, {c['resolution_code']})"
            for c in conflicts
        )
        return f"Case {cid} có xung đột nguồn: {desc}."

    return (
        f"Tóm tắt case {cid}: vấn đề chính `{assessment.get('primary_issue')}` "
        f"(trạng thái `{assessment.get('case_status')}`, confidence `{assessment.get('confidence')}`), "
        f"hoàn tiền `{fin.get('recommended_refund_brl', 0.0):.2f} {fin.get('currency', 'BRL')}`, "
        f"hành động `{', '.join(actions) or 'không có'}`."
    )


def _extract_last_user_message(run_input: RunAgentInput) -> str:
    for msg in reversed(run_input.messages or []):
        role = getattr(msg, "role", None)
        if role == "user":
            content = getattr(msg, "content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return " ".join(
                    getattr(part, "text", "") for part in content if getattr(part, "text", None)
                )
    return ""


def _resolve_case_id(run_input: RunAgentInput, user_text: str) -> str | None:
    fwd = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
    if isinstance(fwd.get("case_id"), str) and CASE_ID_PATTERN.fullmatch(fwd["case_id"]):
        return fwd["case_id"]
    match = _CASE_RE.search(user_text)
    if match:
        return match.group(1)
    return None


class AGUIRunner:
    """Manages thread state and streams AG-UI events for investigation and follow-up chat."""

    def __init__(
        self,
        root: Path,
        *,
        solver: SolverFn = solve_case,
        gateway_override: Any | None = None,
        cases_override: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.solver = solver
        self._gateway_override = gateway_override
        self._cases_override = cases_override
        self._contracts = Contracts(self.root / "contracts" / "schemas")
        self._trace_path = self.root / "traces" / "agui-trace.jsonl"
        self._thread_outputs: dict[str, dict[str, Any]] = {}

    def _load_cases(self) -> dict[str, dict[str, Any]]:
        if self._cases_override is not None:
            return self._cases_override
        return load_case_set(self.root).cases

    def list_case_ids(self) -> list[str]:
        return sorted(self._load_cases().keys())

    async def stream_events(self, run_input: RunAgentInput) -> AsyncIterator[BaseEvent]:
        thread_id = run_input.thread_id
        run_id = run_input.run_id
        user_text = _extract_last_user_message(run_input)
        requested_case_id = _resolve_case_id(run_input, user_text)

        existing_output = self._thread_outputs.get(thread_id)
        if existing_output is None and isinstance(run_input.state, dict):
            state_out = run_input.state.get("output")
            if isinstance(state_out, dict) and state_out.get("case_id"):
                existing_output = state_out

        yield RunStartedEvent(thread_id=thread_id, run_id=run_id)

        # Follow-up chat mode: answer strictly from existing output when no new case_id is asked
        if existing_output is not None and (
            requested_case_id is None
            or (
                requested_case_id == existing_output.get("case_id")
                and not (
                    isinstance(run_input.forwarded_props, dict)
                    and run_input.forwarded_props.get("mode") == "investigate"
                )
            )
        ):
            answer = answer_followup_from_output(user_text, existing_output)
            msg_id = f"msg_{secrets.token_hex(6)}"
            yield TextMessageStartEvent(message_id=msg_id, role="assistant")
            yield TextMessageContentEvent(message_id=msg_id, delta=answer)
            yield TextMessageEndEvent(message_id=msg_id)
            yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)
            return

        if not requested_case_id:
            yield RunErrorEvent(
                message="Vui lòng chọn hoặc nhập case_id hợp lệ (ví dụ L3A_MOCK_021).",
                code="MISSING_CASE_ID",
            )
            return

        cases = self._load_cases()
        if requested_case_id not in cases:
            yield RunErrorEvent(
                message=f"Không tìm thấy case_id '{requested_case_id}' trong bộ dữ liệu.",
                code="UNKNOWN_CASE_ID",
            )
            return

        case = cases[requested_case_id]
        yield StateSnapshotEvent(
            snapshot={
                "status": "running",
                "case_id": requested_case_id,
                "output": None,
                "timeline": [],
            }
        )

        queue: asyncio.Queue[BaseEvent | None] = asyncio.Queue()
        trace_writer = TraceWriter(self._trace_path, self._contracts)
        obs_trace = ObservingTrace(trace_writer, queue)

        result_holder: dict[str, Any] = {}
        error_holder: dict[str, BaseException] = {}

        async def _run_solver() -> None:
            try:
                obs_trace.emit(
                    case_id=requested_case_id,
                    event_type="case_received",
                    actor="coordinator",
                )
                if self._gateway_override is not None:
                    obs_gw = ObservingGateway(self._gateway_override, queue)
                    output = await self.solver(case, obs_gw, obs_trace)
                    obs_gw.forget_case(requested_case_id)
                else:
                    settings = Settings.load(self.root)
                    async with connect_gateway(
                        settings.mcp_endpoint, settings.team_api_key, self._contracts
                    ) as raw:
                        resilient = ResilientGateway(raw)
                        obs_gw = ObservingGateway(resilient, queue)
                        output = await self.solver(case, obs_gw, obs_trace)
                        obs_gw.forget_case(requested_case_id)

                obs_trace.close_open_steps()
                self._contracts.validate_output(output, f"agui/{requested_case_id}")
                obs_trace.emit(
                    case_id=requested_case_id,
                    event_type="case_finalized",
                    actor="coordinator",
                )
                result_holder["output"] = output
            except BaseException as exc:  # noqa: BLE001
                obs_trace.close_open_steps()
                error_holder["exc"] = exc
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(_run_solver())
        while True:
            ev = await queue.get()
            if ev is None:
                break
            yield ev
        await task

        if "exc" in error_holder:
            exc = error_holder["exc"]
            yield RunErrorEvent(
                message=f"{type(exc).__name__}: {exc}",
                code="SOLVER_ERROR",
            )
            return

        output = result_holder["output"]
        self._thread_outputs[thread_id] = output

        yield StateDeltaEvent(
            delta=[
                {"op": "replace", "path": "/output", "value": output},
                {"op": "replace", "path": "/status", "value": "done"},
            ]
        )

        summary = answer_followup_from_output("tóm tắt", output)
        msg_id = f"msg_{secrets.token_hex(6)}"
        yield TextMessageStartEvent(message_id=msg_id, role="assistant")
        yield TextMessageContentEvent(message_id=msg_id, delta=summary)
        yield TextMessageEndEvent(message_id=msg_id)
        yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)


def create_agui_app(
    root: Path | None = None,
    *,
    solver: SolverFn = solve_case,
    gateway_override: Any | None = None,
    cases_override: dict[str, dict[str, Any]] | None = None,
) -> Starlette:
    runner = AGUIRunner(
        root or Path.cwd(),
        solver=solver,
        gateway_override=gateway_override,
        cases_override=cases_override,
    )
    encoder = EventEncoder()

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(_INDEX_HTML_PATH.read_text(encoding="utf-8"))

    async def list_cases(_request: Request) -> JSONResponse:
        return JSONResponse({"cases": runner.list_case_ids()})

    async def agent_run(request: Request) -> StreamingResponse:
        body = await request.json()
        run_input = RunAgentInput.model_validate(body)

        async def _sse() -> AsyncIterator[str]:
            async for event in runner.stream_events(run_input):
                yield encoder.encode(event)

        return StreamingResponse(_sse(), media_type=AGUI_MEDIA_TYPE)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/cases", list_cases),
            Route("/agent/run", agent_run, methods=["POST"]),
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Bonus 2: AG-UI live investigation & chat app")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()
    uvicorn.run(create_agui_app(Path.cwd()), host=args.host, port=args.port)


if __name__ == "__main__":
    main()

