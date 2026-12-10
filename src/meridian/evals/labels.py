"""The labelled eval set: one entry per corpus alert (spec section 4).

    python -m meridian.evals labels      # (re)writes data/eval/labels.json

Where each label comes from:

- root cause service/category, runbook, affected services: the corpus
  generator's own ground truth (and the synthetic world built from it).
- severity, should_page, escalation_team: the corpus has none, so they are
  DERIVED by the rules below. They are a stated policy, not human judgement:
  severity and escalation accuracy measure agreement with that policy. Review
  the file and hand-edit any label you disagree with; the harness reads the
  file, not these rules.

Severity rules (following the definitions the agents are given):
  SEV1  a tier-1 service is impacted and the failure adds >=5% errors
  SEV2  a tier-1 service shows errors or latency, or a tier-2 service adds >=5% errors
  SEV3  degradation below that, internal (tier 3) failures, and silent failures
        (stale data, quality, batch jobs) on tier 1 or 2
  SEV4  a silent failure touching only tier 3
should_page: SEV1; or SEV2 unless the root service is business-hours-only.
escalation_team: the root service's owner; for a third-party root, the owner of
the first service named in the alert.
"""

from __future__ import annotations

import json
from pathlib import Path

from meridian.catalog import ServiceEntry
from meridian.config import REPO_ROOT
from meridian.corpus.models import CorpusDocument
from meridian.telemetry import build_scenarios
from meridian.telemetry.metrics import CATEGORY_EFFECTS

LABELS_PATH = REPO_ROOT / "data" / "eval" / "labels.json"


def _severity(category: str, tiers: list[int]) -> str:
    effects = CATEGORY_EFFECTS.get(category, [])
    errors = next((e.magnitude for e in effects if e.metric == "error_rate"), 0.0)
    visible = any(e.metric in ("error_rate", "latency_p99_ms") for e in effects)
    top = min(tiers)
    if top == 1 and errors >= 0.05:
        return "SEV1"
    if (top == 1 and visible) or (top == 2 and errors >= 0.05):
        return "SEV2"
    if top == 3 and not effects:
        return "SEV4"
    return "SEV3"


def build_labels(documents: list[CorpusDocument], catalog: dict[str, ServiceEntry]) -> list[dict]:
    scenarios = build_scenarios(documents, catalog)
    labels = []
    for alert in sorted((d for d in documents if d.doc_type == "alert"), key=lambda d: d.doc_id):
        scenario, meta = scenarios[alert.doc_id], alert.metadata
        root = scenario.root_cause_service
        affected = list(dict.fromkeys([*alert.services, *meta.get("affected_services", [])]))
        tiers = [catalog[s].tier for s in [root, *affected] if catalog[s].tier != "external"] or [2]
        severity = _severity(scenario.category, tiers)
        owner = root if catalog[root].tier != "external" else alert.services[0]
        labels.append(
            {
                "incident_id": alert.doc_id,
                "alert": alert.title,
                "timestamp": scenario.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "case": meta.get("adversarial_case") or "baseline",
                "ground_truth": {
                    "severity": severity,
                    "root_cause_service": root,
                    "root_cause_category": scenario.category,
                    "correct_runbook": meta.get("correct_runbook"),
                    "affected_services": affected,
                    "escalation_team": catalog[owner].owner,
                    "should_page": severity == "SEV1"
                    or (severity == "SEV2" and not catalog[root].business_hours_only),
                    "has_matching_runbook": bool(meta.get("has_matching_runbook")),
                },
            }
        )
    return labels


def write_labels(labels: list[dict], path: Path = LABELS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(labels, indent=1) + "\n")


def load_labels(path: Path = LABELS_PATH) -> dict[str, dict]:
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; generate it with: python -m meridian.evals labels")
    return {entry["incident_id"]: entry for entry in json.loads(path.read_text())}
