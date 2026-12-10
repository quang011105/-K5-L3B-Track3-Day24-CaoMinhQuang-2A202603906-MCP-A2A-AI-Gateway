"""Event-ordering, JSON-Patch state, follow-up chat, and error tests for Bonus 2 (AG-UI)."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import anyio
from ag_ui.core import RunAgentInput, UserMessage

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from advanced.ag_ui.server import AGUIRunner  # noqa: E402

from student_agent.workflow import solve_case  # noqa: E402


class _MockGateway:
    """In-memory fake gateway matching ResilientGateway interface for offline AG-UI tests."""

    def __init__(self) -> None:
        self._seq = 0

    async def list_tools(self) -> list[str]:
        return ["get_order", "get_order_items", "get_shipment", "get_policy"]

    def forget_case(self, case_id: str) -> None:
        del case_id

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        self._seq += 1
        ref = f"ev_MOCK_agui_test_{self._seq:012d}"
        if tool_name == "get_order":
            return {
                "evidence_ref": ref,
                "domain": "order",
                "data": {
                    "order_id": arguments["order_id"],
                    "customer_id": "cust_secret_pii_123",
                    "order_status": "delivered",
                    "order_delivered_customer_date": "2018-01-08 17:35:24",
                    "order_estimated_delivery_date": "2017-12-18 00:00:00",
                },
            }
        if tool_name == "get_shipment":
            return {
                "evidence_ref": ref,
                "domain": "shipment",
                "data": {
                    "shipment_id": "shp_1",
                    "order_id": arguments["order_id"],
                    "carrier_id": "carrier_loggi",
                    "handed_to_carrier_at": "2017-11-29 18:59:01",
                    "shipping_limit_date": "2017-12-04 03:31:44",
                    "estimated_delivery_date": "2017-12-18 00:00:00",
                    "delivered_at": "2018-01-09 19:35:24",
                },
            }
        if tool_name == "get_order_items":
            return {
                "evidence_ref": ref,
                "domain": "item",
                "data": {
                    "order_id": arguments["order_id"],
                    "found": True,
                    "items": [
                        {
                            "item_id": f"{arguments['order_id']}#1",
                            "seller_id": "sel_1",
                            "shipping_limit_date": "2017-12-04 03:31:44",
                            "price": 100.0,
                            "freight_value": 14.1,
                        }
                    ],
                },
            }
        if tool_name == "get_policy":
            return {
                "evidence_ref": ref,
                "domain": "policy",
                "data": {"topic": arguments["topic"], "rule": "mock"},
            }
        raise ValueError(f"unexpected tool {tool_name}")


def _apply_patch(state: dict[str, Any], ops: list[Any]) -> dict[str, Any]:
    out = copy.deepcopy(state)
    for raw_op in ops:
        op = raw_op.model_dump() if hasattr(raw_op, "model_dump") else raw_op
        if op["op"] == "add" and op["path"] == "/timeline/-":
            out["timeline"].append(op["value"])
        elif op["op"] == "replace" and op["path"] == "/output":
            out["output"] = op["value"]
        elif op["op"] == "replace" and op["path"] == "/status":
            out["status"] = op["value"]
    return out


def _sample_case() -> dict[str, Any]:
    return {
        "case_id": "L3A_MOCK_021",
        "channel": "chat",
        "received_at": "2018-01-11T19:35:24Z",
        "customer_id": "cust_secret_pii_123",
        "referenced_order_ids": ["ord_021"],
        "customer_message": "Order ord_021 arrived 22 days late. I want compensation.",
    }


def _make_runner(tmp_path: Path, solver: Any = solve_case) -> AGUIRunner:
    # Symlink/copy contracts so AGUIRunner can validate output and trace schemas
    target_contracts = tmp_path / "contracts" / "schemas"
    target_contracts.mkdir(parents=True)
    for schema in (ROOT / "contracts" / "schemas").glob("*.json"):
        text = schema.read_text(encoding="utf-8")
        (target_contracts / schema.name).write_text(text, encoding="utf-8")
    return AGUIRunner(
        tmp_path,
        solver=solver,
        gateway_override=_MockGateway(),
        cases_override={"L3A_MOCK_021": _sample_case()},
    )


def test_agui_event_ordering_state_patch_and_followup_chat(tmp_path: Path) -> None:
    runner = _make_runner(tmp_path)

    async def _run() -> None:
        inp = RunAgentInput(
            thread_id="thr_1",
            run_id="run_1",
            state={},
            messages=[UserMessage(id="u1", content="Investigate L3A_MOCK_021")],
            tools=[],
            context=[],
            forwarded_props={"case_id": "L3A_MOCK_021", "mode": "investigate"},
        )
        events = [ev async for ev in runner.stream_events(inp)]
        types = [ev.type.value for ev in events]

        # 1. Start and finish ordering
        assert types[0] == "RUN_STARTED"
        assert types[-1] == "RUN_FINISHED"
        assert "RUN_ERROR" not in types

        # 2. Tool call lifecycle completeness & no PII leakage
        tool_events: dict[str, list[str]] = {}
        for ev in events:
            t = ev.type.value
            if t in ("TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"):
                tool_events.setdefault(ev.tool_call_id, []).append(t)
            if t == "TOOL_CALL_RESULT":
                assert "cust_secret_pii_123" not in ev.content
                parsed = json.loads(ev.content)
                assert {"evidence_ref", "domain", "found"} <= set(parsed)
        assert tool_events
        for seq in tool_events.values():
            assert seq == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]

        # 3. Step matching
        open_steps: list[str] = []
        for ev in events:
            if ev.type.value == "STEP_STARTED":
                open_steps.append(ev.step_name)
            elif ev.type.value == "STEP_FINISHED":
                assert ev.step_name in open_steps
                open_steps.remove(ev.step_name)
        assert open_steps == []

        # 4. Text message ordering
        msg_events: dict[str, list[str]] = {}
        for ev in events:
            if ev.type.value in ("TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"):
                msg_events.setdefault(ev.message_id, []).append(ev.type.value)
        assert msg_events
        for seq in msg_events.values():
            assert seq[0] == "TEXT_MESSAGE_START"
            assert seq[-1] == "TEXT_MESSAGE_END"
            assert "TEXT_MESSAGE_CONTENT" in seq[1:-1]

        # 5. State snapshot + delta reconstruction
        state: dict[str, Any] = {}
        for ev in events:
            if ev.type.value == "STATE_SNAPSHOT":
                state = copy.deepcopy(ev.snapshot)
            elif ev.type.value == "STATE_DELTA":
                state = _apply_patch(state, ev.delta)
        assert state["status"] == "done"
        assert state["output"]["case_id"] == "L3A_MOCK_021"
        tl_types = {item["event_type"] for item in state["timeline"]}
        assert {
            "case_received",
            "task_assigned",
            "handoff",
            "verification_completed",
            "case_finalized",
        } <= tl_types

        # 6. Separate trace file
        assert (tmp_path / "traces" / "agui-trace.jsonl").is_file()
        assert not (tmp_path / "traces" / "trace.jsonl").exists()

        # 7. Follow-up question in same threadId
        followup = RunAgentInput(
            thread_id="thr_1",
            run_id="run_2",
            state=state,
            messages=[UserMessage(id="u2", content="Hoàn bao nhiêu tiền?")],
            tools=[],
            context=[],
            forwarded_props={"mode": "chat"},
        )
        f_events = [ev async for ev in runner.stream_events(followup)]
        assert f_events[0].type.value == "RUN_STARTED"
        assert f_events[-1].type.value == "RUN_FINISHED"
        reply = "".join(
            ev.delta for ev in f_events if ev.type.value == "TEXT_MESSAGE_CONTENT"
        )
        assert "14.10 BRL" in reply

    anyio.run(_run)


def test_agui_solver_exception_ends_with_run_error(tmp_path: Path) -> None:
    async def _broken_solver(case: dict[str, Any], gateway: Any, trace: Any) -> dict[str, Any]:
        del case, gateway, trace
        raise NotImplementedError("solver exploded")

    runner = _make_runner(tmp_path, solver=_broken_solver)

    async def _run() -> None:
        inp = RunAgentInput(
            thread_id="thr_err",
            run_id="run_err",
            state={},
            messages=[UserMessage(id="u1", content="Investigate L3A_MOCK_021")],
            tools=[],
            context=[],
            forwarded_props={"case_id": "L3A_MOCK_021", "mode": "investigate"},
        )
        events = [ev async for ev in runner.stream_events(inp)]
        assert events[0].type.value == "RUN_STARTED"
        assert events[-1].type.value == "RUN_ERROR"
        assert "NotImplementedError" in events[-1].message
        assert all(ev.type.value != "RUN_FINISHED" for ev in events)

    anyio.run(_run)
