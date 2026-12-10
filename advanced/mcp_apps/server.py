"""Bonus 1: MCP Apps `case-review` server (read-only over outputs/ and traces/)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

REVIEW_UI_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
_HTML_PATH = Path(__file__).with_name("review.html")


def _validate_case_id(case_id: str) -> str:
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError(f"Invalid case_id: {case_id!r}")
    return case_id


def _validate_reason_code(reason_code: str) -> str:
    if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
        raise ValueError(f"Invalid reason_code (expected ^[A-Z][A-Z0-9_]{{2,79}}$): {reason_code!r}")
    return reason_code


def _load_trace_events(trace_path: Path, case_id: str) -> list[dict[str, Any]]:
    if not trace_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("case_id") == case_id:
            events.append(ev)
    return events


def _load_flags(flags_path: Path) -> list[dict[str, Any]]:
    if not flags_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in flags_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def create_case_review_server(root: Path | None = None) -> MCPServer:
    """Build the read-only `case-review` MCP Apps server rooted at `root`."""
    base = (root or Path.cwd()).resolve()
    outputs_dir = base / "outputs"
    trace_path = base / "traces" / "trace.jsonl"
    flags_path = base / "review" / "flags.jsonl"

    apps = Apps()
    apps.add_html_resource(
        REVIEW_UI_URI,
        _HTML_PATH.read_text(encoding="utf-8"),
        name="case_review_ui",
        title="Case Review UI",
        description="Human-in-the-loop review view for Day 24 case outputs and traces.",
        prefers_border=True,
    )

    @apps.tool(
        resource_uri=REVIEW_UI_URI,
        description="Review one case output, its multi-agent trace timeline, and evidence linkage.",
    )
    def review_case(case_id: str) -> CallToolResult:
        cid = _validate_case_id(case_id)
        output_file = (outputs_dir / f"{cid}.json").resolve()
        if output_file.parent != outputs_dir.resolve() or not output_file.is_file():
            raise ValueError(f"Output not found for case_id={cid}")

        output = json.loads(output_file.read_text(encoding="utf-8"))
        events = _load_trace_events(trace_path, cid)

        consumed_by: dict[str, list[str]] = {}
        timeline: list[dict[str, Any]] = []
        for ev in events:
            timeline.append(
                {
                    "actor": ev.get("actor"),
                    "event_type": ev.get("event_type"),
                    "decision_code": ev.get("decision_code"),
                    "tool_name": ev.get("tool_name"),
                    "occurred_at": ev.get("occurred_at"),
                }
            )
            if ev.get("event_type") == "tool_result_consumed":
                actor = str(ev.get("actor") or "unknown")
                for ref in ev.get("evidence_refs") or []:
                    consumed_by.setdefault(ref, [])
                    if actor not in consumed_by[ref]:
                        consumed_by[ref].append(actor)

        evidence_links = [
            {
                "ref": ref,
                "consumed_by": consumed_by.get(ref, []),
                "linked": bool(consumed_by.get(ref)),
                "status": "linked" if consumed_by.get(ref) else "không liên kết",
            }
            for ref in output.get("evidence_refs") or []
        ]
        unlinked_refs = [item["ref"] for item in evidence_links if not item["linked"]]

        assessment = output.get("assessment", {})
        fin = output.get("financial_resolution", {})
        rca = output.get("root_cause_analysis", {})

        structured: dict[str, Any] = {
            "case_id": cid,
            "assessment": assessment,
            "financial_resolution": fin,
            "responsible_parties": rca.get("responsible_parties", []),
            "data_conflicts": output.get("data_conflicts", []),
            "resolution_actions": output.get("resolution_actions", []),
            "timeline": timeline,
            "evidence_refs": evidence_links,
            "unlinked_evidence_refs": unlinked_refs,
        }

        summary = (
            f"Case {cid}: primary_issue={assessment.get('primary_issue')}, "
            f"status={assessment.get('case_status')}, "
            f"confidence={assessment.get('confidence')}, "
            f"refund={fin.get('recommended_refund_brl', 0)} {fin.get('currency', 'BRL')}, "
            f"evidence_refs={len(evidence_links)} (unlinked={len(unlinked_refs)}), "
            f"trace_events={len(timeline)}."
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary)],
            structured_content=structured,
        )

    @apps.tool(
        resource_uri=REVIEW_UI_URI,
        visibility=["app"],
        description="Idempotently flag a case for human follow-up (UI-only, writes review/flags.jsonl).",
    )
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        cid = _validate_case_id(case_id)
        code = _validate_reason_code(reason_code)

        existing = _load_flags(flags_path)
        for row in existing:
            if row.get("case_id") == cid and row.get("reason_code") == code:
                payload = {
                    "case_id": cid,
                    "reason_code": code,
                    "flagged": True,
                    "already_flagged": True,
                    "flagged_at": row.get("flagged_at"),
                }
                return CallToolResult(
                    content=[TextContent(type="text", text=f"Already flagged {cid} ({code}).")],
                    structured_content=payload,
                )

        flags_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "case_id": cid,
            "reason_code": code,
            "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        with flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

        payload = {**record, "flagged": True, "already_flagged": False}
        return CallToolResult(
            content=[TextContent(type="text", text=f"Flagged {cid} with reason {code}.")],
            structured_content=payload,
        )

    server = MCPServer("case-review", extensions=[apps])

    @server.tool(description="List available case IDs in outputs/.")
    def list_cases() -> dict[str, Any]:
        if not outputs_dir.is_dir():
            return {"cases": [], "count": 0}
        ids = sorted(
            p.stem for p in outputs_dir.glob("*.json") if CASE_ID_PATTERN.fullmatch(p.stem)
        )
        return {"cases": ids, "count": len(ids)}

    @server.tool(description="List cases flagged in review/flags.jsonl.")
    def list_flagged() -> dict[str, Any]:
        rows = _load_flags(flags_path)
        return {"flagged": rows, "count": len(rows)}

    return server


if __name__ == "__main__":
    create_case_review_server().run()

