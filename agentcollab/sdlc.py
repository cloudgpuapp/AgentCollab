"""Architect mode: an SDLC stage machine with one human approving each gate.

discovery → architecture → design → build → verify → release → operate

Each stage creates role tasks from templates. A stage's gate opens only when its deliverables exist as
human-approved project documents (artifacts) and its tasks are finished; then the human approves the advance.
"""

from __future__ import annotations

import re

TEMPLATES: dict[str, str] = {
    "nfr": """# Requirements & NFRs
## Functional requirements
- R1: <who> can <do what> so that <why>. Acceptance: <testable criteria>
## Non-functional requirements (numbers, not adjectives)
| ID | Area | Target |
|---|---|---|
| NFR-1 | Load | <peak RPS>, <concurrent users>, growth <x%/yr> |
| NFR-2 | Latency | p95 < <ms>, p99 < <ms> for <endpoints> |
| NFR-3 | Availability | <99.9%>, RPO <..>, RTO <..> |
| NFR-4 | Data | <volume>, retention <..>, PII <yes/no>, residency <region> |
| NFR-5 | Security/compliance | <OWASP ASVS level, ISO/SOC2/RBI/HIPAA…> |
| NFR-6 | Cost | <monthly budget> |
| NFR-7 | Platforms | <web browsers, iOS/Android versions> |
## Assumptions, constraints, open questions
""",
    "adr": """# ADR-<n>: <decision>
Status: proposed
## Context (which NFRs drive this)
## Options considered
| Option | Fit to load/latency | Concurrency model | Ops effort | Cost | Team fit | Risks |
|---|---|---|---|---|---|---|
## Decision and why
## Consequences (good and bad)
""",
    "hld": """# High-level design
## System context (users, external systems)
## Containers (apps, services, data stores, queues) and why each exists
## Data flow for the top 3 journeys
## Scaling for NFR load (stateless tiers, caching, partitioning, async work)
## Failure modes and resilience (timeouts, retries, circuit breakers, DR)
## Security architecture (authn/z, data protection, network zones)
## Observability (logs, metrics, traces, SLOs and alerts)
""",
    "cloud": """# Cloud service map & cost
| Component | Managed service | Region/AZ | Size for NFR load | Monthly cost |
|---|---|---|---|---|
## Availability/DR design vs RPO/RTO
## Total estimated monthly cost vs budget
""",
    "threat": """# Threat model (STRIDE)
| Asset/flow | Threat (S/T/R/I/D/E) | Risk | Control | Verified by |
|---|---|---|---|---|
""",
    "lld": """# Low-level design
## Modules and responsibilities
## Sequence diagrams (mermaid) for main flows
## Error handling, idempotency, concurrency control
## Caching and consistency rules
""",
    "openapi": """openapi: 3.1.0
info: {title: <service>, version: 0.1.0}
paths: {}
components: {schemas: {}, securitySchemes: {}}
""",
    "schema": """# Data model
## Entities, keys, relations (mermaid erDiagram)
## Indexes and the queries they serve
## Migrations plan, retention, backups, PII fields
""",
    "iam": """# IAM design
## Authentication (IdP, flows, token lifetimes)
## Authorization matrix
| Role | Resource | Actions |
|---|---|---|
## Service & CI identities (least privilege, no long-lived keys)
""",
    "network": """# Network design
## VPC/VNet, subnets, private endpoints
## Ingress (WAF, TLS), egress controls, DNS
""",
    "testplan": """# Test plan & traceability
| Requirement | Test type (unit/contract/e2e/perf/security) | Test id | Automated in |
|---|---|---|---|
""",
    "report": """# <Test/performance/security> report
| Check | Target | Result | Pass? | Evidence |
|---|---|---|---|---|
## Open findings and decisions
""",
    "runbook": """# Runbook
## Deploy (preview, staging, production) and rollback
## Configuration and secrets
## Alerts and on-call actions
""",
}

# (key, title, role, deliverable artifact name or None, template key, extra detail)
STAGES: list[dict] = [
    {"key": "discovery", "title": "Discovery & NFRs", "tasks": [
        ("architect", "Requirements & NFR sheet", "Requirements & NFRs", "nfr",
         "Read the requirement and every project document. Number requirements R1… and NFRs NFR-1…. "
         "List open questions for the human."),
    ]},
    {"key": "architecture", "title": "Architecture (HLD & tech selection)", "tasks": [
        ("architect", "Technology selection ADRs", "ADRs", "adr",
         "One ADR per major choice: languages/frameworks (web, mobile, backend), data stores, messaging, hosting. "
         "Justify each against the NFR numbers (load, concurrency, latency, availability, cost)."),
        ("architect", "High-level design", "HLD", "hld", ""),
        ("cloud", "Cloud service map, sizing & cost", "Cloud plan", "cloud", ""),
        ("secops", "Threat model", "Threat model", "threat", "STRIDE over the HLD's data flows."),
    ]},
    {"key": "design", "title": "Low-level design & contracts", "tasks": [
        ("architect", "Low-level design", "LLD", "lld", ""),
        ("backend", "API contract (OpenAPI)", "API contract", "openapi",
         "The contract frontend, mobile and backend build against. Lock it once approved."),
        ("dba", "Data model & migrations plan", "Data model", "schema", ""),
        ("iam", "IAM design", "IAM design", "iam", ""),
        ("network", "Network design", "Network design", "network", ""),
        ("qa", "Test plan & traceability", "Test plan", "testplan", "Map every R/NFR id to tests."),
    ]},
    {"key": "build", "title": "Build (parallel)", "plan": True, "tasks": []},
    {"key": "verify", "title": "Verify (QA, performance, security)", "tasks": [
        ("qa", "E2E & regression results", "Test report", "report",
         "Run contract, e2e and regression suites; every requirement id must have a passing test."),
        ("perf", "Load test against NFRs", "Performance report", "report",
         "k6/Locust at the NFR load profile against staging; pass/fail per NFR."),
        ("secops", "Security verification", "Security report", "report",
         "SAST, dependency, container, IaC, secret scans and DAST (ZAP) on staging; no open high findings."),
    ]},
    {"key": "release", "title": "Release", "tasks": [
        ("devops", "Infra as code & pipelines", None, None,
         "Terraform/Bicep for preview, staging, production; CI/CD with rollback; secrets from the vault."),
        ("devops", "Runbook", "Runbook", "runbook", ""),
    ]},
    {"key": "operate", "title": "Operate", "tasks": []},
]

STAGE_KEYS = [s["key"] for s in STAGES]


def stage(key: str) -> dict:
    for s in STAGES:
        if s["key"] == key:
            return s
    raise KeyError(f"unknown stage {key!r}")


def next_stage(key: str) -> str | None:
    i = STAGE_KEYS.index(key)
    return STAGE_KEYS[i + 1] if i + 1 < len(STAGE_KEYS) else None


def deliverables(key: str) -> list[str]:
    return [t[2] for t in stage(key)["tasks"] if t[2]]


def task_detail(title: str, deliverable: str | None, template: str | None, extra: str) -> str:
    parts = [extra] if extra else []
    if deliverable:
        parts.append(f"Deliverable: project document “{deliverable}”. Publish it with add_artifact(name="
                     f"'{deliverable}', kind='spec') (or propose_artifact_update if it exists). It counts once a "
                     "human approves it.")
    if template:
        parts.append("Use this template:\n" + TEMPLATES[template])
    return "\n\n".join(parts) or title


REQ_RE = re.compile(r"\b(NFR-\d+|R\d+)\b")


def requirement_ids(text: str) -> list[str]:
    seen: list[str] = []
    for m in REQ_RE.findall(text or ""):
        if m not in seen:
            seen.append(m)
    return seen
