"""A deterministic stand-in for the model and the judge, so the harness runs
end to end with no API calls.

It is a crude heuristic that sees only what a real model would see (the
request): it calls a few real tools and fills in the schemas from the results.
It never reads the ground truth. Its scores say nothing about Claude; they only
show that the plumbing works.
"""

from __future__ import annotations

import json
import re

from meridian.agent.client import ModelResponse, Usage
from meridian.corpus.taxonomy import CATEGORY_INFO

MATCH_THRESHOLD = 0.45


def _calls(messages) -> dict[str, dict]:
    """tool name -> its parsed successful result, plus rejected submissions."""
    names, results = {}, {}
    for message in messages:
        if isinstance(message["content"], str):
            continue
        for block in message["content"]:
            if block.get("type") == "tool_use":
                names[block["id"]] = block["name"]
            elif block.get("type") == "tool_result":
                name = names.get(block["tool_use_id"], "")
                if block.get("is_error"):
                    results[f"error:{name}"] = results.get(f"error:{name}", 0) + 1
                results[name] = json.loads(block["content"])
    return results


def _handoff(task: str, key: str):
    match = re.search(rf'"{key}":\s*"([^"]+)"', task)
    return match.group(1) if match else None


class MockModel:
    model = "mock"

    def __init__(self) -> None:
        self._n = 0

    def create(self, *, system, messages, tools, max_tokens, tool_choice=None) -> ModelResponse:
        names = {t["name"] for t in tools}
        task = messages[0]["content"]
        done = _calls(messages)
        name, arguments = self._next(names, task, done)
        self._n += 1
        block = {"type": "tool_use", "id": f"toolu_mock_{self._n}", "name": name, "input": arguments}
        sent = len(system) + len(json.dumps(messages)) + len(json.dumps(tools))
        return ModelResponse([block], "tool_use", Usage(sent // 4, len(json.dumps(arguments)) // 4))

    def _next(self, tools: set[str], task: str, done: dict) -> tuple[str, dict]:
        if "submit_scores" in tools:
            return "submit_scores", {
                k: {"score": 3, "reason": "mock score"}
                for k in ("impact_first", "clarity", "grounding", "actionability", "confidence")
            }
        if "submit_update" in tools:
            return "submit_update", {
                "headline": "Some customers may be having trouble",
                "customer_impact": "Some customers may see errors or delays while using the store.",
                "status": "investigating",
                "confirmed": ["Some customers may be seeing errors or delays."],
                "what_we_are_doing": "Our engineers are looking into the problem now.",
                "next_update_minutes": 30,
            }

        listed = re.search(r"Services named in the alert: (.+)", task)
        services = [s.strip() for s in listed.group(1).split(",")] if listed else []
        details = re.search(r"Details: (.+)", task)
        query = (details.group(1) if details else task)[:300]
        # Escalation is given handoffs; the others start from the alert.
        service = services[0] if services else "api-gateway"

        if "get_service" in tools and "get_service" not in done:
            return "get_service", {"name": service}
        info = done.get("get_service", {})
        if "search_runbooks" in tools and "search_runbooks" not in done:
            return "search_runbooks", {"query": query, "k": 3}

        hits = done.get("search_runbooks", {}).get("results", [])
        top = hits[0] if hits and hits[0]["cosine_similarity"] >= MATCH_THRESHOLD else None
        severity = {1: "SEV1" if len(services) >= 3 else "SEV2", 2: "SEV2"}.get(info.get("tier"), "SEV3")

        if "submit_triage" in tools:
            return "submit_triage", {
                "severity": severity,
                "severity_rationale": "Mock judgement from the service tier and the number of services named.",
                "cascade": len(services) >= 3,
                "affected_services": services or [service],
                "investigation_targets": [service],
                "blast_radius": "The services named in the alert and whatever depends on them.",
                "customer_impact": "Some customers may see errors or delays while using the store.",
                "evidence": [{"kind": "catalog", "ref": service, "supports": "the service was looked up"}],
            }
        if "submit_escalation" in tools:
            severity = _handoff(task, "severity") or "SEV3"
            owner = info.get("owner", "platform-infra")
            if owner == "external":
                owner = "platform-infra"
            if "get_oncall" not in done:
                return "get_oncall", {"team": owner}
            urgent = severity in ("SEV1", "SEV2")
            if urgent and "page_oncall" not in done:
                return "page_oncall", {
                    "team": owner,
                    "severity": severity,
                    "message": f"Mock page: {service} is degraded; cause not yet confirmed.",
                }
            page = done.get("page_oncall")
            return "submit_escalation", {
                "action": "page_now" if page else "notify_business_hours",
                "team": page["team"] if page else done["get_oncall"]["team"],
                "page_id": page["page_id"] if page else None,
                "reasoning": "Mock decision made from the triage severity alone.",
                "budget_assessment": "Not checked by the mock model.",
            }

        diagnosis = _diagnosis(service, top, done)
        if "submit_investigation" in tools:
            return "submit_investigation", diagnosis

        # single agent: page for SEV1/2, then report
        if severity in ("SEV1", "SEV2") and info.get("owner") not in (None, "external"):
            if "page_oncall" not in done:
                return "page_oncall", {
                    "team": info["owner"],
                    "severity": severity,
                    "message": f"Mock page: {service} is degraded; cause not yet confirmed.",
                }
        return "submit_report", {
            "severity": severity,
            "severity_rationale": "Mock judgement from the service tier.",
            "affected_services": services or [service],
            **diagnosis,
        }


def _diagnosis(service: str, top: dict | None, done: dict) -> dict:
    rejected = any(k.startswith("error:submit_") for k in done)
    if top is None or rejected:
        return {
            "outcome": "insufficient_evidence",
            "evidence_gaps": ["No retrieved document matches this alert closely enough."],
            "recommended_action": "Ask the owning team to investigate the alerting service directly.",
        }
    category = next((c for c in CATEGORY_INFO if c in top["doc_id"]), "other")
    return {
        "outcome": "root_cause_identified",
        "root_cause": {
            "service": service,
            "category": category,
            "summary": "Mock hypothesis taken from the closest retrieved runbook.",
            "confidence": "low",
            "citations": [{"kind": "document", "ref": top["doc_id"], "supports": "closest runbook retrieved"}],
        },
        "matching_runbook": top["doc_id"],
        "recommended_action": "Follow the closest retrieved runbook and confirm against telemetry.",
    }
