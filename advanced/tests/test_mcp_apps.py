"""In-process MCP Client tests for Bonus 1 (MCP Apps: case-review)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
from mcp import Client
from mcp.server.apps import APP_MIME_TYPE

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from advanced.mcp_apps.server import REVIEW_UI_URI, create_case_review_server  # noqa: E402


def _seed_workspace(tmp_path: Path) -> None:
    outputs = tmp_path / "outputs"
    traces = tmp_path / "traces"
    outputs.mkdir(parents=True)
    traces.mkdir(parents=True)

    output = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": "L3A_TEST_001",
        "assessment": {
            "primary_issue": "late_delivery_logistics",
            "case_status": "action_required",
            "confidence": 0.9,
        },
        "affected_entities": {
            "order_ids": ["ord_1"],
            "item_ids": ["ord_1#1"],
            "seller_ids": ["sel_1"],
            "payment_references": [],
            "shipment_ids": ["shp_1"],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "CARRIER_TRANSIT_DELAY", "rank": 1}],
            "responsible_parties": [{"party_type": "logistics_provider", "party_id": "carrier_1"}],
        },
        "evidence_refs": [
            "ev_TEST_linked_ref_0000000000000001",
            "ev_TEST_unlinked_ref_00000000000002",
        ],
        "data_conflicts": [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 14.1,
            "refund_lines": [
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": 14.1,
                    "entity_id": "ord_1",
                }
            ],
        },
        "resolution_actions": ["REFUND_FREIGHT"],
    }
    (outputs / "L3A_TEST_001.json").write_text(json.dumps(output), encoding="utf-8")

    trace_events = [
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_0000000000000001",
            "case_id": "L3A_TEST_001",
            "event_type": "tool_result_consumed",
            "occurred_at": "2026-12-10T07:00:00Z",
            "actor": "order-agent",
            "tool_name": "get_order",
            "evidence_refs": ["ev_TEST_linked_ref_0000000000000001"],
        },
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_0000000000000002",
            "case_id": "L3A_TEST_001",
            "event_type": "verification_completed",
            "occurred_at": "2026-12-10T07:00:01Z",
            "actor": "verifier",
            "decision_code": "PASS",
        },
    ]
    (traces / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in trace_events) + "\n", encoding="utf-8"
    )


def test_mcp_apps_tools_metadata_and_resource(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    server = create_case_review_server(tmp_path)

    async def _run() -> None:
        async with Client(server) as client:
            tools_res = await client.list_tools()
            by_name = {t.name: t for t in tools_res.tools}
            assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(by_name)

            review_meta = (by_name["review_case"].meta or {}).get("ui") or {}
            assert review_meta.get("resourceUri") == REVIEW_UI_URI

            flag_meta = (by_name["flag_case"].meta or {}).get("ui") or {}
            assert flag_meta.get("visibility") == ["app"]

            resource = await client.read_resource(REVIEW_UI_URI)
            assert len(resource.contents) == 1
            item = resource.contents[0]
            assert item.mime_type == APP_MIME_TYPE
            assert "ui/initialize" in item.text
            assert "innerHTML" not in item.text

    anyio.run(_run)


def test_review_case_detects_unlinked_evidence_and_rejects_traversal(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    server = create_case_review_server(tmp_path)

    async def _run() -> None:
        async with Client(server) as client:
            res = await client.call_tool("review_case", {"case_id": "L3A_TEST_001"})
            assert not res.is_error
            assert res.content and "L3A_TEST_001" in res.content[0].text
            sc = res.structured_content
            assert sc is not None
            assert sc["unlinked_evidence_refs"] == ["ev_TEST_unlinked_ref_00000000000002"]
            by_ref = {e["ref"]: e for e in sc["evidence_refs"]}
            assert by_ref["ev_TEST_linked_ref_0000000000000001"]["linked"] is True
            assert by_ref["ev_TEST_linked_ref_0000000000000001"]["consumed_by"] == ["order-agent"]
            assert by_ref["ev_TEST_unlinked_ref_00000000000002"]["linked"] is False

            bad = await client.call_tool("review_case", {"case_id": "../secrets"})
            assert bad.is_error

    anyio.run(_run)


def test_flag_case_is_idempotent_and_read_only_on_outputs(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    before = (tmp_path / "outputs" / "L3A_TEST_001.json").read_text(encoding="utf-8")
    server = create_case_review_server(tmp_path)

    async def _run() -> None:
        async with Client(server) as client:
            first = await client.call_tool(
                "flag_case",
                {"case_id": "L3A_TEST_001", "reason_code": "DATA_CONFLICT_CHECK"},
            )
            assert not first.is_error
            assert first.structured_content["already_flagged"] is False

            second = await client.call_tool(
                "flag_case",
                {"case_id": "L3A_TEST_001", "reason_code": "DATA_CONFLICT_CHECK"},
            )
            assert not second.is_error
            assert second.structured_content["already_flagged"] is True

            flagged = await client.call_tool("list_flagged", {})
            assert flagged.structured_content["count"] == 1

    anyio.run(_run)

    lines = (tmp_path / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert (tmp_path / "outputs" / "L3A_TEST_001.json").read_text(encoding="utf-8") == before

