"""Built-in verification runners: load, end-to-end and security testing, judged against the NFRs.

Each runner checks for its tool, runs it, parses the machine-readable output and returns rows:
{"suite", "check", "target", "result", "pass"}. Missing tools are reported as skipped, never as passed.
`agentcollab verify` runs them and publishes Test / Performance / Security reports as project documents.
"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path


def _run(argv: list[str], cwd: str | None = None, timeout: float = 1800, env: dict | None = None) -> tuple[int, str]:
    try:  # fixed tool argv built below, no shell
        p = subprocess.run(argv, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace",  # noqa: S603 # nosec B603
                           timeout=timeout, check=False, env=env)
    except FileNotFoundError:
        return 127, f"{argv[0]} not found"
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _tool(name: str, docker_image: str | None = None) -> list[str] | None:
    if shutil.which(name):
        return [name]
    if docker_image and shutil.which("docker"):
        return ["docker", "run", "--rm", "--network", "host", "-v", f"{Path.cwd()}:/src", "-w", "/src", docker_image]
    return None


def skipped(suite: str, check: str, why: str) -> dict:
    row = {"suite": suite, "check": check, "target": "-", "result": f"skipped: {why}"}
    row["pass"] = None  # nosec B105 — "pass" is the test outcome, not a password
    return row


# ---------- performance ----------
LOCUSTFILE = """
from locust import HttpUser, constant, task
class U(HttpUser):
    wait_time = constant(0)
    @task
    def hit(self):
        self.client.get("{path}")
"""


def perf(url: str, rps: float, p95_ms: float, error_pct: float = 1.0, users: int = 50, seconds: int = 30,
         path: str = "/") -> list[dict]:
    """Load test with locust (pip) or k6; pass/fail against throughput, p95 latency and error rate."""
    if shutil.which("locust") or _locust_importable():
        with tempfile.TemporaryDirectory() as d:
            lf = Path(d) / "locustfile.py"
            lf.write_text(LOCUSTFILE.format(path=path), encoding="utf-8")
            csv = Path(d) / "r"
            cmd = ([shutil.which("locust")] if shutil.which("locust") else [sys.executable, "-m", "locust"])
            _, out = _run([*cmd, "-f", str(lf), "--headless", "-u", str(users), "-r", str(users),
                              "-t", f"{seconds}s", "--host", url, "--csv", str(csv), "--only-summary"],
                             timeout=seconds + 120)
            stats = Path(f"{csv}_stats.csv")
            if not stats.exists():
                return [skipped("performance", "load test", f"locust failed: {out[-300:]}")]
            return _locust_rows(stats.read_text(encoding="utf-8"), rps, p95_ms, error_pct)
    if shutil.which("k6"):
        return _k6(url, rps, p95_ms, error_pct, users, seconds, path)
    return [skipped("performance", "load test", "install locust (pip) or k6")]


def _locust_importable() -> bool:
    import importlib.util
    return importlib.util.find_spec("locust") is not None


def _locust_rows(csv_text: str, rps: float, p95_ms: float, error_pct: float) -> list[dict]:
    import csv
    import io
    agg = next((r for r in csv.DictReader(io.StringIO(csv_text)) if r.get("Name") == "Aggregated"), None)
    if not agg:
        return [skipped("performance", "load test", "no aggregated stats")]
    reqs = float(agg["Request Count"] or 0)
    fails = float(agg["Failure Count"] or 0)
    got_rps, got_p95 = float(agg["Requests/s"] or 0), float(agg["95%"] or 0)
    err = 100 * fails / reqs if reqs else 100.0
    return _locust_rows_from(got_rps, got_p95, err, rps, p95_ms, error_pct)


def _k6(url: str, rps: float, p95_ms: float, error_pct: float, users: int, seconds: int, path: str) -> list[dict]:
    script = (f"import http from 'k6/http';\nexport const options = {{ vus: {users}, duration: '{seconds}s' }};\n"
              f"export default function () {{ http.get('{url.rstrip('/')}{path}'); }}\n")
    with tempfile.TemporaryDirectory() as d:
        js, summary = Path(d) / "t.js", Path(d) / "s.json"
        js.write_text(script, encoding="utf-8")
        _run(["k6", "run", "--quiet", "--summary-export", str(summary), str(js)], timeout=seconds + 120)
        if not summary.exists():
            return [skipped("performance", "load test", "k6 produced no summary")]
        m = json.loads(summary.read_text(encoding="utf-8"))["metrics"]
    got_rps = m["http_reqs"]["rate"]
    got_p95 = m["http_req_duration"]["p(95)"]
    err = 100 * m["http_req_failed"]["value"]
    return _locust_rows_from(got_rps, got_p95, err, rps, p95_ms, error_pct)


def _locust_rows_from(got_rps, got_p95, err, rps, p95_ms, error_pct) -> list[dict]:
    return [
        {"suite": "performance", "check": "throughput", "target": f">= {rps:g} req/s",
         "result": f"{got_rps:.1f} req/s", "pass": got_rps >= rps},
        {"suite": "performance", "check": "p95 latency", "target": f"<= {p95_ms:g} ms",
         "result": f"{got_p95:.0f} ms", "pass": got_p95 <= p95_ms},
        {"suite": "performance", "check": "error rate", "target": f"<= {error_pct:g}%",
         "result": f"{err:.2f}%", "pass": err <= error_pct},
    ]


# ---------- end-to-end ----------
def e2e(repo: str, base_url: str | None = None) -> list[dict]:
    """Playwright (web) or Maestro (mobile) suites that live in the project repo."""
    rows = []
    if any(Path(repo).glob("playwright.config.*")):
        env = None
        if base_url:
            import os
            env = {**os.environ, "BASE_URL": base_url, "PLAYWRIGHT_BASE_URL": base_url}
        code, out = _run(["npx", "playwright", "test", "--reporter=json"], cwd=repo, env=env)
        try:
            stats = json.loads(out[out.index("{"):])["stats"]
            ok, bad = stats.get("expected", 0), stats.get("unexpected", 0)
            rows.append({"suite": "e2e", "check": "playwright", "target": "0 failures",
                         "result": f"{ok} passed, {bad} failed, {stats.get('flaky', 0)} flaky", "pass": bad == 0})
        except (ValueError, KeyError):
            rows.append({"suite": "e2e", "check": "playwright", "target": "0 failures",
                         "result": f"exit {code}: {out[-200:]}", "pass": code == 0})
    if (Path(repo) / ".maestro").is_dir() and shutil.which("maestro"):
        code, out = _run(["maestro", "test", ".maestro"], cwd=repo)
        rows.append({"suite": "e2e", "check": "maestro", "target": "all flows pass", "result": f"exit {code}",
                     "pass": code == 0})
    if (Path(repo) / "tests").is_dir() and (Path(repo) / "pyproject.toml").exists():
        code, out = _run([sys.executable, "-m", "pytest", "-q"], cwd=repo)
        last = out.strip().splitlines()[-1] if out.strip() else ""
        rows.append({"suite": "e2e", "check": "pytest", "target": "0 failures", "result": last[-120:],
                     "pass": code == 0})
    return rows or [skipped("e2e", "suites", "no playwright.config.*, .maestro/ or pytest suite found")]


# ---------- security ----------
def security(repo: str, url: str | None = None) -> list[dict]:
    rows = []
    py = any(Path(repo).rglob("*.py"))
    if py and shutil.which("bandit"):
        with tempfile.TemporaryDirectory() as d:
            rep = Path(d) / "b.json"
            _, out = _run(["bandit", "-q", "-r", repo, "-f", "json", "-o", str(rep), "-x",
                           f"{repo}/tests,{repo}/.venv,{repo}/node_modules"])
            text = rep.read_text(encoding="utf-8") if rep.exists() else ""
        try:
            res = json.loads(text)["results"]
            high = [r for r in res if r["issue_severity"] in ("HIGH", "MEDIUM")]
            rows.append({"suite": "security", "check": "SAST (bandit)", "target": "0 medium/high",
                         "result": f"{len(high)} medium/high, {len(res)} total", "pass": not high})
        except (ValueError, KeyError):
            rows.append(skipped("security", "SAST (bandit)", out[-120:]))
    elif py:
        rows.append(skipped("security", "SAST (bandit)", "pip install bandit"))
    if (Path(repo) / "requirements.txt").exists() or (Path(repo) / "pyproject.toml").exists():
        if shutil.which("pip-audit"):
            req = Path(repo) / "requirements.txt"
            with tempfile.TemporaryDirectory() as d:
                rep = Path(d) / "a.json"
                # audit the project's declared dependencies, not whatever is installed on this machine
                args = ["pip-audit", "-f", "json", "-o", str(rep)] + (["-r", str(req)] if req.exists() else [repo])
                _, out = _run(args, cwd=repo)
                text = rep.read_text(encoding="utf-8") if rep.exists() else ""
            try:
                deps = json.loads(text).get("dependencies", [])
                vulns = sum(len(d.get("vulns", [])) for d in deps)
                rows.append({"suite": "security", "check": "dependencies (pip-audit)", "target": "0 known vulns",
                             "result": f"{vulns} vulnerabilities", "pass": vulns == 0})
            except ValueError:
                rows.append(skipped("security", "dependencies (pip-audit)", out[-120:]))
        else:
            rows.append(skipped("security", "dependencies (pip-audit)", "pip install pip-audit"))
    for name, image, argv_fn, check, parse in (
        ("gitleaks", "zricethezav/gitleaks:latest",
         lambda t, out: [*t, "detect", "--no-git", "-s", repo if t == ["gitleaks"] else ".", "-r", out, "-f", "json"],
         "secrets (gitleaks)", len),
        ("trivy", "aquasec/trivy:latest",
         lambda t, out: [*t, "fs", "--quiet", "--format", "json", "-o", out, repo if t == ["trivy"] else "."],
         "vulnerabilities (trivy)",
         lambda j: sum(len(r.get("Vulnerabilities") or []) for r in j.get("Results", []))),
        ("checkov", "bridgecrew/checkov:latest",
         lambda t, out: [*t, "-d", repo if t == ["checkov"] else ".", "-o", "json", "--quiet", "--output-file-path",
                         str(Path(out).parent)],
         "IaC (checkov)", None),
    ):
        tool = _tool(name, image if _docker_ok() else None)
        if not tool:
            rows.append(skipped("security", check, f"install {name} (or run Docker)"))
            continue
        with tempfile.TemporaryDirectory() as d:
            out = str(Path(d) / "r.json")
            code, log = _run(argv_fn(tool, out), cwd=repo)
            if tool[0] == "docker" and (code == 125 or "Unable to find image" in log):
                rows.append(skipped("security", check, "docker image unavailable (pull blocked?)"))
                continue
            if name == "checkov":
                rows.append({"suite": "security", "check": check, "target": "0 failed checks",
                             "result": f"exit {code}", "pass": code == 0})
                continue
            try:
                n = parse(json.loads(Path(out).read_text(encoding="utf-8") or "[]"))
                rows.append({"suite": "security", "check": check, "target": "0 findings", "result": f"{n} findings",
                             "pass": n == 0})
            except (OSError, ValueError):
                rows.append(skipped("security", check, log[-120:]))
    if url:
        tool = _tool("zap-baseline.py", "ghcr.io/zaproxy/zaproxy:stable" if _docker_ok() else None)
        if tool:
            argv = [*tool, "zap-baseline.py", "-t", url, "-I"] if tool[0] == "docker" else [*tool, "-t", url, "-I"]
            code, out = _run(argv, timeout=1800)
            if tool[0] == "docker" and (code == 125 or "Unable to find image" in out):
                rows.append(skipped("security", "DAST (OWASP ZAP baseline)", "docker image unavailable"))
                return rows
            fails = out.count("FAIL-NEW")
            rows.append({"suite": "security", "check": "DAST (OWASP ZAP baseline)", "target": "0 FAIL",
                         "result": f"{fails} FAIL, exit {code}", "pass": fails == 0 and code in (0, 2)})
        else:
            rows.append(skipped("security", "DAST (OWASP ZAP baseline)", "run Docker or install ZAP"))
    return rows


def _docker_ok() -> bool:
    return bool(shutil.which("docker")) and _run(["docker", "info"], timeout=10)[0] == 0


# ---------- reports ----------
REPORT_NAMES = {"performance": "Performance report", "e2e": "Test report", "security": "Security report"}


def report_markdown(title: str, rows: list[dict]) -> str:
    lines = [f"# {title}", "", "| Check | Target | Result | Pass? |", "|---|---|---|---|"]
    for r in rows:
        mark = "✅" if r["pass"] else ("⏭️ skipped" if r["pass"] is None else "❌")
        lines.append(f"| {r['check']} | {r['target']} | {r['result']} | {mark} |")
    failed = [r for r in rows if r["pass"] is False]
    skippedn = [r for r in rows if r["pass"] is None]
    lines += ["", f"**{len(rows) - len(failed) - len(skippedn)} passed, {len(failed)} failed, "
                  f"{len(skippedn)} skipped.** Skipped checks are not evidence; install the tool and re-run."]
    return "\n".join(lines) + "\n"
