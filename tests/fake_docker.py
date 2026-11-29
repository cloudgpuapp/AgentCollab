#!/usr/bin/env python3
"""A stand-in for the `docker` command: just enough of `docker compose` for the sandbox tests.

Compose files in these tests are written as JSON (valid YAML), so no YAML parser is needed. State and a log of
every call live in the JSON file named by FAKE_DOCKER_STATE. Services marked `"x-unhealthy": true` never get
healthy; `exec` fails when an argument is the word FAIL."""
import json
import os
import re
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_DOCKER_STATE"])


def load() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"projects": {}, "calls": [], "next_port": 49000}


def resolved(compose: dict, cwd: Path) -> dict:
    """What `docker compose config --format json` prints: short forms expanded, paths absolute."""
    out = json.loads(json.dumps(compose))
    for svc in (out.get("services") or {}).values():
        ports = []
        for p in svc.get("ports") or []:
            if isinstance(p, dict):
                ports.append(p)
                continue
            parts = str(p).split(":")
            port = {"mode": "ingress", "target": int(parts[-1]), "protocol": "tcp"}
            if len(parts) >= 2 and parts[-2]:
                port["published"] = parts[-2]
            if len(parts) == 3:
                port["host_ip"] = parts[0]
            ports.append(port)
        if ports:
            svc["ports"] = ports
        vols = []
        for v in svc.get("volumes") or []:
            if isinstance(v, dict):
                vols.append(v)
                continue
            src, dst = str(v).split(":")[:2]
            bind = src.startswith((".", "/", "~"))
            if bind and not src.startswith("/"):   # an absolute path stays what it is, on any machine
                src = os.path.abspath(cwd / os.path.expanduser(src))
            vols.append({"type": "bind" if bind else "volume", "target": dst, "source": src})
        if vols:
            svc["volumes"] = vols
        if isinstance(svc.get("build"), str):
            svc["build"] = {"context": os.path.abspath(cwd / svc["build"]), "dockerfile": "Dockerfile"}
    return out


def main() -> int:
    argv = sys.argv[1:]
    state = load()
    state["calls"].append(argv)
    try:
        if argv[:1] != ["compose"]:
            print("fake docker: only `compose` is implemented", file=sys.stderr)
            return 1
        project, file, rest = argv[argv.index("-p") + 1], argv[argv.index("-f") + 1], argv[5:]
        try:
            compose = json.loads((Path.cwd() / file).read_text(encoding="utf-8"))
        except ValueError as exc:
            print(f"yaml: {exc}", file=sys.stderr)
            return 15
        verb = rest[0]
        for name, why in re.findall(r"\$\{(\w+):\?([^}]*)\}", json.dumps(compose)):
            if not os.environ.get(name):
                print(f"error while interpolating: required variable {name} is missing a value: {why}", file=sys.stderr)
                return 1
        if verb == "config":
            print(json.dumps({"name": project, **resolved(compose, Path.cwd())}))
            return 0
        if verb == "up":
            services = {}
            for name, svc in resolved(compose, Path.cwd()).get("services", {}).items():
                ports = []
                for p in svc.get("ports") or []:
                    state["next_port"] += 1
                    ports.append([p["target"], int(p.get("published") or state["next_port"])])
                bad = bool(svc.get("x-unhealthy"))   # like compose: Health is empty for a service without a check
                health = "unhealthy" if bad else "healthy" if svc.get("healthcheck") else ""
                services[name] = {"State": "running", "Health": health, "ports": ports}
            state["projects"][project] = services
            sick = [n for n, s in services.items() if s["Health"] == "unhealthy"]
            if sick:
                print(f"container {project}-{sick[0]}-1 is unhealthy", file=sys.stderr)
                return 1
            return 0
        if verb == "ps":
            for name, svc in state["projects"].get(project, {}).items():
                print(json.dumps({"Service": name, "Name": f"{project}-{name}-1", "State": svc["State"],
                                  "Health": svc["Health"], "Publishers": [
                                      {"URL": "127.0.0.1", "TargetPort": t, "PublishedPort": p, "Protocol": "tcp"}
                                      for t, p in svc["ports"]]}))
            return 0
        if verb == "logs":
            for name in state["projects"].get(project, {}):
                print(f"{name}-1  | {name} is ready")
            return 0
        if verb == "exec":
            command = rest[rest.index("-T") + 2:]
            print(f"ran in {rest[rest.index('-T') + 1]}: {' '.join(command)}")
            return 1 if "FAIL" in command else 0
        if verb == "down":
            state["projects"].pop(project, None)
            return 0
        print(f"fake docker: unknown compose verb {verb}", file=sys.stderr)
        return 1
    finally:
        STATE.write_text(json.dumps(state), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
