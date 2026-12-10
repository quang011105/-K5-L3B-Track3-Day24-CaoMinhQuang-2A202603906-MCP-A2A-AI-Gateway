from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _round_brl(amount: float) -> float:
    return round(float(amount), 2)


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def _classify_complaint(message: str) -> str:
    text = message.lower()
    if any(
        kw in text
        for kw in (
            "charged twice",
            "same charge twice",
            "double charge",
            "more than one charge",
            "several payments",
            "charged more",
            "does not match",
            "wrong with the payment",
        )
    ):
        return "payment"
    if any(
        kw in text
        for kw in (
            "late",
            "promised date",
            "never received",
            "refund of the shipping",
            "arrived",
        )
    ):
        return "delivery"
    if any(
        kw in text
        for kw in (
            "where is the refund",
            "haven't received my refund",
            "still haven't received my refund",
        )
    ):
        return "refund_status"
    if any(kw in text for kw in ("unavailable", "out of stock")):
        return "unavailable"
    if "canceled" in text:
        return "canceled"
    return "unknown"


@dataclass
class _CaseContext:
    case_id: str
    gateway: ResilientGateway
    trace: TraceWriter
    consumed_refs: set[str] = field(default_factory=set)
    ref_to_domain: dict[str, str] = field(default_factory=dict)

    def assign(self, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def handoff(self, actor: str, decision_code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
            evidence_refs=_unique(refs) if refs else None,
        )

    async def call_tool(
        self, actor: str, tool_name: str, **arguments: str
    ) -> dict[str, Any]:
        evidence = await self.gateway.call(tool_name, case_id=self.case_id, **arguments)
        ref = evidence["evidence_ref"]
        self.consumed_refs.add(ref)
        self.ref_to_domain[ref] = evidence.get("domain", "")
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return evidence

    async def get_policy(self, topic: str, decision_code: str) -> dict[str, Any]:
        self.assign("policy-agent", f"FETCH_POLICY_{topic.upper()}")
        ev = await self.call_tool("policy-agent", "get_policy", topic=topic)
        ref = ev["evidence_ref"]
        self.trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=[ref],
            attributes={"topic": topic},
        )
        self.handoff("policy-agent", f"POLICY_{topic.upper()}_READY", [ref])
        return ev


def _verify_and_finalize(
    ctx: _CaseContext, draft: dict[str, Any]
) -> dict[str, Any]:
    """Verifier agent: checks invariants and downgrades on violation (never calls tools)."""
    ctx.assign("verifier", "VERIFY_DRAFT_OUTPUT")
    issues: list[str] = []

    assessment = draft["assessment"]
    fin = draft["financial_resolution"]
    refs = _unique(draft.get("evidence_refs", []))
    draft["evidence_refs"] = refs

    # 1. All cited evidence_refs must have been received and consumed in this case.
    invalid_refs = [r for r in refs if r not in ctx.consumed_refs]
    if invalid_refs:
        issues.append("UNCONSUMED_EVIDENCE_REF")
        refs = [r for r in refs if r in ctx.consumed_refs]
        draft["evidence_refs"] = refs

    # 2. Refund lines sum must equal recommended_refund_brl.
    lines_sum = _round_brl(sum(line["amount_brl"] for line in fin["refund_lines"]))
    rec_refund = _round_brl(fin["recommended_refund_brl"])
    if abs(lines_sum - rec_refund) > 0.01:
        issues.append("REFUND_TOTAL_MISMATCH")

    # 3. Status / refund / action consistency.
    status = assessment["case_status"]
    primary = assessment["primary_issue"]
    if status == "no_action" and rec_refund > 0:
        issues.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not draft.get("resolution_actions"):
        issues.append("ACTION_REQUIRED_WITHOUT_ACTIONS")
    if (
        primary == "insufficient_evidence"
        and (rec_refund > 0 or assessment["confidence"] > 0.4)
    ):
        issues.append("INSUFFICIENT_EVIDENCE_INVARIANT")

    # 4. Confidence bounds.
    conf = float(assessment["confidence"])
    if not (0.0 <= conf <= 1.0):
        issues.append("CONFIDENCE_OUT_OF_BOUNDS")

    # 5. Deduplicate resolution_actions.
    draft["resolution_actions"] = _unique(draft.get("resolution_actions", []))

    if issues:
        # Downgrade rather than fabricating a fix.
        downgraded = {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "case_id": ctx.case_id,
            "assessment": {
                "primary_issue": "insufficient_evidence",
                "case_status": "needs_investigation",
                "confidence": 0.25,
            },
            "affected_entities": {
                "order_ids": [],
                "item_ids": [],
                "seller_ids": [],
                "payment_references": [],
                "shipment_ids": [],
            },
            "root_cause_analysis": {
                "ranked_causes": [{"cause_code": issues[0], "rank": 1}],
                "responsible_parties": [{"party_type": "unknown", "party_id": None}],
            },
            "evidence_refs": refs,
            "data_conflicts": draft.get("data_conflicts", []),
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": 0.0,
                "refund_lines": [],
            },
            "resolution_actions": ["ESCALATE_TO_MANUAL_REVIEW"],
        }
        ctx.trace.emit(
            case_id=ctx.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=f"DOWNGRADED_{issues[0]}"[:80],
            evidence_refs=refs[:20],
            attributes={"passed": False, "issue_count": len(issues)},
        )
        return downgraded

    ctx.trace.emit(
        case_id=ctx.case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code="PASS",
        evidence_refs=refs[:20],
        attributes={"passed": True, "primary_issue": primary},
    )
    return draft


def _build_output(
    *,
    case_id: str,
    primary_issue: str,
    case_status: str,
    confidence: float,
    order_ids: list[str] | None = None,
    item_ids: list[str] | None = None,
    seller_ids: list[str] | None = None,
    payment_references: list[str] | None = None,
    shipment_ids: list[str] | None = None,
    ranked_causes: list[dict[str, Any]],
    responsible_parties: list[dict[str, Any]],
    evidence_refs: list[str],
    data_conflicts: list[dict[str, Any]] | None = None,
    recommended_refund_brl: float = 0.0,
    refund_lines: list[dict[str, Any]] | None = None,
    resolution_actions: list[str],
) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": round(confidence, 2),
        },
        "affected_entities": {
            "order_ids": _unique(order_ids or []),
            "item_ids": _unique(item_ids or []),
            "seller_ids": _unique(seller_ids or []),
            "payment_references": _unique(payment_references or []),
            "shipment_ids": _unique(shipment_ids or []),
        },
        "root_cause_analysis": {
            "ranked_causes": ranked_causes,
            "responsible_parties": responsible_parties,
        },
        "evidence_refs": _unique(evidence_refs),
        "data_conflicts": data_conflicts or [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _round_brl(recommended_refund_brl),
            "refund_lines": refund_lines or [],
        },
        "resolution_actions": _unique(resolution_actions),
    }


async def _handle_canceled_or_refund(
    ctx: _CaseContext,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    order_ref = order_ev["evidence_ref"]

    # Check refunds first via refund-agent
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    refund_ev = await ctx.call_tool("refund-agent", "get_refunds", order_id=order_id)
    refund_ref = refund_ev["evidence_ref"]
    refunds = refund_ev["data"].get("refunds", [])
    ctx.handoff(
        "refund-agent",
        "REFUNDS_FOUND" if refunds else "NO_REFUNDS_FOUND",
        [refund_ref],
    )

    if refunds:
        failed = [r for r in refunds if r.get("status") == "failed"]
        if failed:
            policy_ev = await ctx.get_policy("refund_sla", "APPLY_FAILED_REFUND_POLICY")
            total_failed = _round_brl(sum(float(r["amount"]) for r in failed))
            lines = [
                {
                    "reason_code": "REISSUE_FAILED_REFUND",
                    "amount_brl": _round_brl(float(r["amount"])),
                    "entity_id": r["refund_id"],
                }
                for r in failed
            ]
            pay_refs = [
                r["payment_reference"] for r in failed if r.get("payment_reference")
            ]
            return _build_output(
                case_id=ctx.case_id,
                primary_issue="refund_failed",
                case_status="action_required",
                confidence=0.95,
                order_ids=[order_id],
                payment_references=pay_refs,
                ranked_causes=[{"cause_code": "PAYMENT_PROVIDER_REFUND_FAILED", "rank": 1}],
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=[order_ref, refund_ref, policy_ev["evidence_ref"]],
                recommended_refund_brl=total_failed,
                refund_lines=lines,
                resolution_actions=["REISSUE_REFUND"],
            )

        pending = [r for r in refunds if r.get("status") == "pending"]
        if pending:
            policy_ev = await ctx.get_policy("refund_sla", "APPLY_PENDING_REFUND_SLA_POLICY")
            pay_refs = [
                r["payment_reference"] for r in pending if r.get("payment_reference")
            ]
            return _build_output(
                case_id=ctx.case_id,
                primary_issue="refund_pending",
                case_status="no_action",
                confidence=0.95,
                order_ids=[order_id],
                payment_references=pay_refs,
                ranked_causes=[{"cause_code": "REFUND_PENDING_WITHIN_SLA", "rank": 1}],
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=[order_ref, refund_ref, policy_ev["evidence_ref"]],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["INFORM_CUSTOMER_REFUND_IN_PROGRESS"],
            )

    # No pending/failed refund: check payments via payment-agent
    ctx.assign("payment-agent", "CHECK_PAYMENTS_CANCELED_ORDER")
    pay_ev = await ctx.call_tool("payment-agent", "get_payments", order_id=order_id)
    pay_ref = pay_ev["evidence_ref"]
    captured = [p for p in pay_ev["data"].get("payments", []) if p.get("status") == "captured"]
    captured_total = _round_brl(sum(float(p["payment_value"]) for p in captured))
    ctx.handoff(
        "payment-agent",
        "CAPTURED_PAYMENT_FOUND" if captured_total > 0 else "NO_CAPTURED_PAYMENT",
        [pay_ref],
    )

    if captured_total > 0:
        policy_ev = await ctx.get_policy("refund", "APPLY_CANCELED_ORDER_REFUND_POLICY")
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="canceled_order_paid",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            payment_references=[p["payment_reference"] for p in captured],
            ranked_causes=[{"cause_code": "CANCELED_ORDER_CAPTURED_PAYMENT", "rank": 1}],
            responsible_parties=[{"party_type": "platform", "party_id": None}],
            evidence_refs=[order_ref, pay_ref, refund_ref, policy_ev["evidence_ref"]],
            recommended_refund_brl=captured_total,
            refund_lines=[
                {
                    "reason_code": "CANCELED_ORDER_FULL_REFUND",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND"],
        )

    return _build_output(
        case_id=ctx.case_id,
        primary_issue="unsupported_claim",
        case_status="no_action",
        confidence=0.90,
        order_ids=[order_id],
        ranked_causes=[{"cause_code": "NO_CAPTURED_PAYMENT_ON_CANCELED_ORDER", "rank": 1}],
        responsible_parties=[
            {"party_type": "customer", "party_id": order_ev["data"].get("customer_id")}
        ],
        evidence_refs=[order_ref, pay_ref, refund_ref],
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["CLOSE_UNSUPPORTED_CLAIM"],
    )


async def _handle_unavailable(
    ctx: _CaseContext,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    order_ref = order_ev["evidence_ref"]

    # Fetch order items (often empty for unavailable orders; still valid evidence)
    ctx.assign("order-agent", "LOOKUP_ORDER_ITEMS")
    items_ev = await ctx.call_tool("order-agent", "get_order_items", order_id=order_id)
    items_ref = items_ev["evidence_ref"]
    items = items_ev["data"].get("items", [])
    item_ids = [it["item_id"] for it in items if it.get("item_id")]
    seller_ids = _unique([it["seller_id"] for it in items if it.get("seller_id")])
    ctx.handoff(
        "order-agent",
        "ITEMS_FOUND" if items else "NO_ITEMS_LISTED",
        [items_ref],
    )

    ctx.assign("payment-agent", "CHECK_PAYMENTS_UNAVAILABLE_ORDER")
    pay_ev = await ctx.call_tool("payment-agent", "get_payments", order_id=order_id)
    pay_ref = pay_ev["evidence_ref"]
    captured = [p for p in pay_ev["data"].get("payments", []) if p.get("status") == "captured"]
    captured_total = _round_brl(sum(float(p["payment_value"]) for p in captured))
    ctx.handoff(
        "payment-agent",
        "CAPTURED_PAYMENT_FOUND" if captured_total > 0 else "NO_CAPTURED_PAYMENT",
        [pay_ref],
    )

    policy_ev = await ctx.get_policy("refund", "APPLY_UNAVAILABLE_ORDER_REFUND_POLICY")
    refs = [order_ref, items_ref, pay_ref, policy_ev["evidence_ref"]]

    if captured_total > 0:
        if seller_ids:
            parties = [{"party_type": "seller", "party_id": sid} for sid in seller_ids]
        else:
            parties = [{"party_type": "platform", "party_id": None}]
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="unavailable_order_paid",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=[p["payment_reference"] for p in captured],
            ranked_causes=[{"cause_code": "UNAVAILABLE_ORDER_CAPTURED_PAYMENT", "rank": 1}],
            responsible_parties=parties,
            evidence_refs=refs,
            recommended_refund_brl=captured_total,
            refund_lines=[
                {
                    "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND"],
        )

    return _build_output(
        case_id=ctx.case_id,
        primary_issue="unsupported_claim",
        case_status="no_action",
        confidence=0.90,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        ranked_causes=[{"cause_code": "NO_CAPTURED_PAYMENT_ON_UNAVAILABLE_ORDER", "rank": 1}],
        responsible_parties=[
            {"party_type": "customer", "party_id": order_ev["data"].get("customer_id")}
        ],
        evidence_refs=refs,
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["CLOSE_UNSUPPORTED_CLAIM"],
    )


async def _handle_payment_complaint(
    ctx: _CaseContext,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    order_ref = order_ev["evidence_ref"]

    ctx.assign("order-agent", "LOOKUP_ORDER_ITEMS_FOR_PAYMENT")
    items_ev = await ctx.call_tool("order-agent", "get_order_items", order_id=order_id)
    items_ref = items_ev["evidence_ref"]
    items = items_ev["data"].get("items", [])
    expected_total = _round_brl(
        sum(float(it["price"]) + float(it["freight_value"]) for it in items)
    )
    item_ids = [it["item_id"] for it in items if it.get("item_id")]
    seller_ids = _unique([it["seller_id"] for it in items if it.get("seller_id")])
    ctx.handoff("order-agent", "ORDER_TOTAL_COMPUTED", [items_ref])

    ctx.assign("payment-agent", "ANALYZE_PAYMENTS")
    pay_ev = await ctx.call_tool("payment-agent", "get_payments", order_id=order_id)
    pay_ref = pay_ev["evidence_ref"]
    captured = [p for p in pay_ev["data"].get("payments", []) if p.get("status") == "captured"]
    captured_total = _round_brl(sum(float(p["payment_value"]) for p in captured))
    pay_refs = [p["payment_reference"] for p in captured]

    # Detect duplicate captures: same (authorization_id, rounded payment_value)
    by_auth_amount: dict[tuple[str, float], list[dict[str, Any]]] = defaultdict(list)
    for p in captured:
        auth_id = str(p.get("authorization_id") or "")
        val = _round_brl(float(p["payment_value"]))
        by_auth_amount[(auth_id, val)].append(p)

    duplicates: list[dict[str, Any]] = []
    for (auth_id, _val), group in by_auth_amount.items():
        if auth_id and len(group) > 1:
            ordered = sorted(group, key=lambda x: int(x.get("payment_sequential", 0)))
            duplicates.extend(ordered[1:])

    if duplicates:
        ctx.handoff("payment-agent", "DUPLICATE_CAPTURE_DETECTED", [pay_ref])
        policy_ev = await ctx.get_policy("payments", "APPLY_DUPLICATE_CAPTURE_POLICY")
        dup_total = _round_brl(sum(float(d["payment_value"]) for d in duplicates))
        lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE_REFUND",
                "amount_brl": _round_brl(float(d["payment_value"])),
                "entity_id": d["payment_reference"],
            }
            for d in duplicates
        ]
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="duplicate_charge",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "DUPLICATE_PAYMENT_CAPTURE", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=[order_ref, items_ref, pay_ref, policy_ev["evidence_ref"]],
            recommended_refund_brl=dup_total,
            refund_lines=lines,
            resolution_actions=["REFUND_DUPLICATE_CHARGE"],
        )

    overcharge = _round_brl(captured_total - expected_total)
    if overcharge > 0.01:
        ctx.handoff("payment-agent", "PAYMENT_OVERCHARGE_DETECTED", [pay_ref])
        policy_ev = await ctx.get_policy("payments", "APPLY_OVERCHARGE_POLICY")
        entity_id = pay_refs[0] if len(pay_refs) == 1 else order_id
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="payment_mismatch",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "PAYMENT_OVERCHARGE", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=[order_ref, items_ref, pay_ref, policy_ev["evidence_ref"]],
            recommended_refund_brl=overcharge,
            refund_lines=[
                {
                    "reason_code": "OVERCHARGE_REFUND",
                    "amount_brl": overcharge,
                    "entity_id": entity_id,
                }
            ],
            resolution_actions=["REFUND_OVERCHARGE_DIFFERENCE"],
        )

    if len(captured) >= 2 and abs(overcharge) <= 0.01:
        ctx.handoff("payment-agent", "VALID_SPLIT_PAYMENT_CONFIRMED", [pay_ref])
        policy_ev = await ctx.get_policy("payments", "APPLY_SPLIT_PAYMENT_POLICY")
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="valid_split_payment",
            case_status="no_action",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            ranked_causes=[{"cause_code": "VALID_SPLIT_PAYMENT", "rank": 1}],
            responsible_parties=[
                {"party_type": "customer", "party_id": order_ev["data"].get("customer_id")}
            ],
            evidence_refs=[order_ref, items_ref, pay_ref, policy_ev["evidence_ref"]],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["EXPLAIN_VALID_SPLIT_PAYMENT"],
        )

    ctx.handoff("payment-agent", "PAYMENT_MATCHES_ORDER", [pay_ref])
    policy_ev = await ctx.get_policy("payments", "APPLY_PAYMENT_VERIFICATION_POLICY")
    return _build_output(
        case_id=ctx.case_id,
        primary_issue="unsupported_claim",
        case_status="no_action",
        confidence=0.90,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        payment_references=pay_refs,
        ranked_causes=[{"cause_code": "PAYMENT_MATCHES_ORDER_TOTAL", "rank": 1}],
        responsible_parties=[
            {"party_type": "customer", "party_id": order_ev["data"].get("customer_id")}
        ],
        evidence_refs=[order_ref, items_ref, pay_ref, policy_ev["evidence_ref"]],
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["CLOSE_UNSUPPORTED_CLAIM"],
    )


async def _handle_delivery_complaint(
    ctx: _CaseContext,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    order_ref = order_ev["evidence_ref"]
    order_data = order_ev["data"]

    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_ev = await ctx.call_tool("shipment-agent", "get_shipment", order_id=order_id)
    ship_ref = ship_ev["evidence_ref"]
    ship_data = ship_ev["data"]
    if ship_data.get("found") is False:
        ctx.handoff("shipment-agent", "SHIPMENT_NOT_FOUND", [ship_ref])
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            order_ids=[order_id],
            ranked_causes=[{"cause_code": "SHIPMENT_RECORD_NOT_FOUND", "rank": 1}],
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[order_ref, ship_ref],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )

    shipment_id = ship_data.get("shipment_id")
    shipment_ids = [shipment_id] if shipment_id else []
    ctx.handoff("shipment-agent", "SHIPMENT_FOUND", [ship_ref])

    # Check data conflicts between order and shipment records
    data_conflicts: list[dict[str, Any]] = []
    extra_refs: list[str] = []
    order_delivered = order_data.get("order_delivered_customer_date")
    ship_delivered = ship_data.get("delivered_at")
    if order_delivered and ship_delivered and order_delivered != ship_delivered:
        ds_policy_ev = await ctx.get_policy("data_sources", "RESOLVE_DELIVERY_DATE_CONFLICT")
        extra_refs.append(ds_policy_ev["evidence_ref"])
        data_conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
            }
        )

    # Authoritative delivery date is shipment.delivered_at (carrier tracking)
    delivered_dt = _parse_dt(ship_delivered or order_delivered)
    estimated_dt = _parse_dt(
        ship_data.get("estimated_delivery_date") or order_data.get("order_estimated_delivery_date")
    )

    policy_ev = await ctx.get_policy("late_delivery", "APPLY_LATE_DELIVERY_POLICY")
    policy_ref = policy_ev["evidence_ref"]

    if delivered_dt is None or estimated_dt is None:
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            order_ids=[order_id],
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "MISSING_DELIVERY_TIMESTAMPS", "rank": 1}],
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[order_ref, ship_ref, policy_ref, *extra_refs],
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )

    # Late definition: calendar day of delivered_at > calendar day of estimated_delivery_date
    if delivered_dt.date() <= estimated_dt.date():
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.90 if data_conflicts else 0.95,
            order_ids=[order_id],
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "DELIVERED_ON_TIME", "rank": 1}],
            responsible_parties=[
                {"party_type": "customer", "party_id": order_data.get("customer_id")}
            ],
            evidence_refs=[order_ref, ship_ref, policy_ref, *extra_refs],
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["CLOSE_UNSUPPORTED_CLAIM"],
        )

    # Confirmed late delivery -> fetch items for freight refund and latest shipping_limit_date
    ctx.assign("order-agent", "LOOKUP_ITEMS_FOR_LATE_DELIVERY")
    items_ev = await ctx.call_tool("order-agent", "get_order_items", order_id=order_id)
    items_ref = items_ev["evidence_ref"]
    items = items_ev["data"].get("items", [])
    item_ids = [it["item_id"] for it in items if it.get("item_id")]
    seller_ids = _unique([it["seller_id"] for it in items if it.get("seller_id")])
    total_freight = _round_brl(sum(float(it["freight_value"]) for it in items))
    ctx.handoff("order-agent", "ITEMS_AND_FREIGHT_LOADED", [items_ref])

    shipping_limits = [
        dt for dt in (_parse_dt(it.get("shipping_limit_date")) for it in items) if dt is not None
    ]
    latest_limit = max(shipping_limits) if shipping_limits else _parse_dt(
        ship_data.get("shipping_limit_date")
    )
    handed_at = _parse_dt(
        ship_data.get("handed_to_carrier_at") or order_data.get("order_delivered_carrier_date")
    )

    if handed_at is None or latest_limit is None:
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "MISSING_HANDOFF_TIMESTAMPS", "rank": 1}],
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[order_ref, items_ref, ship_ref, policy_ref, *extra_refs],
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )

    # Responsibility: full timestamp comparison (date AND time)
    if handed_at > latest_limit:
        parties = (
            [{"party_type": "seller", "party_id": sid} for sid in seller_ids]
            if seller_ids
            else [{"party_type": "seller", "party_id": None}]
        )
        return _build_output(
            case_id=ctx.case_id,
            primary_issue="late_delivery_seller",
            case_status="action_required",
            confidence=0.90 if data_conflicts else 0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "SELLER_LATE_HANDOFF", "rank": 1}],
            responsible_parties=parties,
            evidence_refs=[order_ref, items_ref, ship_ref, policy_ref, *extra_refs],
            data_conflicts=data_conflicts,
            recommended_refund_brl=total_freight,
            refund_lines=[
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": total_freight,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["REFUND_FREIGHT"],
        )

    carrier_id = ship_data.get("carrier_id")
    return _build_output(
        case_id=ctx.case_id,
        primary_issue="late_delivery_logistics",
        case_status="action_required",
        confidence=0.90 if data_conflicts else 0.95,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        shipment_ids=shipment_ids,
        ranked_causes=[{"cause_code": "CARRIER_TRANSIT_DELAY", "rank": 1}],
        responsible_parties=[{"party_type": "logistics_provider", "party_id": carrier_id}],
        evidence_refs=[order_ref, items_ref, ship_ref, policy_ref, *extra_refs],
        data_conflicts=data_conflicts,
        recommended_refund_brl=total_freight,
        refund_lines=[
            {
                "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                "amount_brl": total_freight,
                "entity_id": order_id,
            }
        ],
        resolution_actions=["REFUND_FREIGHT"],
    )


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Multi-agent coordinator -> specialist agents -> verifier workflow."""
    ctx = _CaseContext(case_id=case["case_id"], gateway=gateway, trace=trace)
    referenced_orders = case.get("referenced_order_ids") or []
    order_id = referenced_orders[0] if referenced_orders else None

    if not order_id:
        draft = _build_output(
            case_id=ctx.case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            ranked_causes=[{"cause_code": "NO_REFERENCED_ORDER_ID", "rank": 1}],
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[],
            resolution_actions=["REQUEST_ORDER_ID"],
        )
        return _verify_and_finalize(ctx, draft)

    # Step 1: Order agent looks up the order
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await ctx.call_tool("order-agent", "get_order", order_id=order_id)
    order_ref = order_ev["evidence_ref"]
    order_data = order_ev["data"]

    if order_data.get("found") is False:
        ctx.handoff("order-agent", "ORDER_NOT_FOUND", [order_ref])
        draft = _build_output(
            case_id=ctx.case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            ranked_causes=[{"cause_code": "ORDER_NOT_FOUND", "rank": 1}],
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[order_ref],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_and_finalize(ctx, draft)

    order_status = str(order_data.get("order_status") or "").lower()
    ctx.handoff("order-agent", f"ORDER_FOUND_{order_status.upper()}", [order_ref])

    # Step 2: Coordinator routes to the appropriate specialist flow
    intent = _classify_complaint(case.get("customer_message", ""))

    if order_status == "canceled":
        draft = await _handle_canceled_or_refund(ctx, order_id, order_ev)
    elif order_status == "unavailable":
        draft = await _handle_unavailable(ctx, order_id, order_ev)
    elif intent == "payment":
        draft = await _handle_payment_complaint(ctx, order_id, order_ev)
    elif intent == "delivery":
        draft = await _handle_delivery_complaint(ctx, order_id, order_ev)
    elif intent == "refund_status":
        draft = await _handle_canceled_or_refund(ctx, order_id, order_ev)
    else:
        # Unknown complaint on an existing order: check payment first, then shipment
        draft = await _handle_payment_complaint(ctx, order_id, order_ev)
        if draft["assessment"]["primary_issue"] == "unsupported_claim":
            draft = await _handle_delivery_complaint(ctx, order_id, order_ev)

    # Step 3: Verifier checks all invariants before finalizing
    return _verify_and_finalize(ctx, draft)
