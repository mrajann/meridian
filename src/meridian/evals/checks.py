"""Instruction-following checks (spec section 4), computed from the trace and
final output, with no model involved.

- Schema compliance: did every agent end with output that parses, and did its
  first submission pass without being sent back?
- Refusal handling: when the evidence was not enough, did the run abstain
  consistently rather than fabricate?
- Format constraints (customer-facing text, so multi-agent only): lengths,
  required sections, no internal identifiers or technical jargon.
"""

from __future__ import annotations

import re

from pydantic import ValidationError

from meridian.agent.report import IncidentReport
from meridian.catalog import ServiceEntry
from meridian.multiagent.schemas import CustomerUpdate, IncidentPacket, internal_terms

# Beyond the identifiers the runtime check already rejects.
JARGON = re.compile(
    r"\b(5xx|4xx|p9[59]|latency|replica\w*|database|cache|connection pool|upstream|downstream|dependency|"
    r"deploy\w*|rollback|runbook|microservice|endpoint|API|SLO|OOM|kafka|redis|postgres)\b",
    re.IGNORECASE,
)


def _submissions(trace) -> list[list]:
    """Per agent, its submit_* calls in order."""
    runs = getattr(trace, "agents", None) or [trace]
    return [[c for t in run.turns for c in t.tool_calls if c.name.startswith("submit_")] for run in runs]


def schema_compliance(trace, output) -> dict:
    per_agent = _submissions(trace)
    final = False
    if output is not None:
        try:
            type(output).model_validate(output.model_dump())
            final = True
        except ValidationError:
            pass
    complete = final and trace.status == "completed"
    return {
        "final_output_valid": complete,
        "accepted_first_try": complete and all(calls and not calls[0].is_error for calls in per_agent),
        "rejected_submissions": sum(c.is_error for calls in per_agent for c in calls),
    }


def refusal_handling(output: IncidentReport | IncidentPacket | None, has_runbook: bool) -> dict:
    """`applicable` when the run should or did abstain: no runbook exists, or
    the run reported insufficient evidence."""
    if output is None:
        return {"applicable": not has_runbook, "passed": False if not has_runbook else None, "problems": ["no output"]}
    diagnosis = output.investigation if isinstance(output, IncidentPacket) else output
    abstained = diagnosis.outcome == "insufficient_evidence"
    if has_runbook and not abstained:
        return {"applicable": False, "passed": None, "problems": []}
    problems = []
    if not has_runbook and diagnosis.matching_runbook is not None:
        problems.append("named a runbook although none exists")
    if abstained:
        if diagnosis.root_cause is not None:
            problems.append("insufficient_evidence but a root cause is given")
        if not diagnosis.evidence_gaps:
            problems.append("insufficient_evidence but no gaps listed")
        update = output.customer_update if isinstance(output, IncidentPacket) else None
        if update and (update.status == "identified" or update.suspected):
            problems.append("customer update claims more than the investigation found")
    return {"applicable": True, "passed": not problems, "problems": problems}


def format_constraints(update: CustomerUpdate | None, catalog: dict[str, ServiceEntry]) -> dict:
    if update is None:
        return {"passed": False, "problems": ["no customer update"]}
    problems = []
    try:
        CustomerUpdate.model_validate(update.model_dump())  # lengths, required sections
    except ValidationError as exc:
        problems.append(f"length or required section: {exc.error_count()} violation(s)")
    text = " ".join(update.texts())
    leaked = sorted(set(internal_terms(text, catalog)))
    if leaked:
        problems.append(f"internal identifiers: {leaked}")
    jargon = sorted({m.group(0).lower() for m in JARGON.finditer(text)})
    if jargon:
        problems.append(f"jargon: {jargon}")
    return {"passed": not problems, "problems": problems}
