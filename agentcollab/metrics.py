"""/metrics in the Prometheus text format, without a client library: a few gauges read from the database when it
is scraped, and the counters the request gate keeps since the process started."""

from __future__ import annotations

from collections import Counter

TASK_STATES = ("open", "claimed", "mr_review", "review", "changes_requested", "approved", "merged", "done",
               "blocked", "failed")


def _line(name: str, value: float, **labels: str) -> str:
    shown = ",".join(f'{k}="{str(v).replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
                     for k, v in labels.items())
    return f"{name}{{{shown}}} {value}" if shown else f"{name} {value}"


def render(store, counts: Counter, version: str) -> str:
    out: list[str] = []

    def metric(name: str, kind: str, text: str, rows: list[tuple[dict, float]]) -> None:
        out.extend([f"# HELP {name} {text}", f"# TYPE {name} {kind}"])
        out.extend(_line(name, value, **labels) for labels, value in rows)

    metric("agentcollab_info", "gauge", "Version and database of this hub.",
           [({"version": version, "database": store.db.name}, 1)])
    now = store.counts()
    metric("agentcollab_tasks", "gauge", "Tasks by status.",
           [({"status": s}, now["tasks"].get(s, 0)) for s in dict.fromkeys(TASK_STATES + tuple(sorted(now["tasks"])))])
    metric("agentcollab_agents", "gauge", "Registered agents and people by presence.",
           [({"status": s}, n) for s, n in sorted(now["agents"].items())])
    metric("agentcollab_sessions", "gauge", "Running instances seen in the last 5 minutes.", [({}, now["sessions"])])
    metric("agentcollab_approvals_pending", "gauge", "Approvals waiting for a person.",
           [({}, now["approvals_pending"])])
    metric("agentcollab_sandbox_runs_total", "counter", "Sandbox runs recorded, by who ran them and how they ended.",
           [({"purpose": p, "status": s}, n) for (p, s), n in sorted(now["sandbox_runs"].items())])
    metric("agentcollab_http_requests_total", "counter", "Requests answered since the hub started.",
           [({"method": k[1], "status": k[2]}, n) for k, n in sorted(counts.items()) if k[0] == "requests"])
    metric("agentcollab_refused_total", "counter",
           "Requests refused since the hub started: rate (an agent calling too fast), auth (an address with too "
           "many wrong tokens), size (a body above the cap).",
           [({"reason": r}, counts[("refused", r)]) for r in ("rate", "auth", "size")])
    return "\n".join(out) + "\n"
