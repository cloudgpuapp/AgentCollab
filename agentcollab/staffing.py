"""Staffing: the team a project's architect asks for, and what the hub does about it.

The architect decides the shape of the team: which roles, and how many of each. A person decides how many agents
the hub may run for the project at once (0: none, and people start agents themselves, as before). Within that
limit the hub registers the agents the team lacks, asks a machine's daemon to start a worker when there is work
it can take, and to stop one that has had nothing to do for a while.

The hub never hands a machine a command: a daemon is asked for an agent by name and a CLI from a fixed list, and
starts `agentcollab worker` in a clone it was pointed at by the person who started it (daemon.py)."""

from __future__ import annotations

import re
import time

from .people import decides, trusted
from .roles import PRESET_RUNTIME, ROLES, TIER_PRESET, role_of_task
from .store import Store, StoreError

HUB = "agentcollab"
MAX_OF_A_ROLE = 6       # agents of one role in a team
MAX_TEAM = 24           # agents in a team
MAX_RUNNING = 16        # the highest limit a project can be given
IDLE_MINUTES = 15       # a worker the hub started is stopped after this long with nothing to do
WIDEST = 3              # agents of one role in a team the hub works out by itself
SPARE_ROLE = "backend"  # who takes a plan's task that names no role
QUEUE = 3               # this many tasks waiting for busy agents of one kind is worth telling the architect
PREFERRED = ("claude", "codex", "qwen", "gemini", "opencode", "copilot", "qoder")   # when a machine lacks the CLI


def check_team(team: object, strict: bool = True) -> tuple[list[dict], list[str]]:
    """A team as it is kept: one entry per role, in the order given. Returns it with what was left out and why.
    `strict` refuses what is wrong (a person or a program asked); without it what is wrong is left out and named
    (a model wrote the team into its plan, and the plan should not be lost over it)."""
    left_out: list[str] = []

    def wrong(what: str) -> None:
        if strict:
            raise StoreError(what)
        left_out.append(what)
    if not isinstance(team, list):
        wrong("a team is a list of {role, count}")
        return [], left_out
    out: dict[str, dict] = {}
    for entry in team:
        if not isinstance(entry, dict):
            wrong("a team is a list of {role, count}")
            continue
        role = str(entry.get("role") or "").strip().lower()
        if role not in ROLES:
            wrong(f"no role {role!r} (known: {', '.join(ROLES)})")
            continue
        try:
            count = int(entry.get("count", 1))
        except (TypeError, ValueError):
            wrong(f"{role}: count must be a number")
            continue
        if count < 1:       # none of a role: it is not on the team
            continue
        if count > MAX_OF_A_ROLE:
            wrong(f"{role}: at most {MAX_OF_A_ROLE} of one role")
            count = MAX_OF_A_ROLE
        preset = str(entry.get("preset") or "").strip().lower()
        if preset and preset not in PRESET_RUNTIME:
            wrong(f"{role}: unknown CLI {preset!r} (known: {', '.join(PRESET_RUNTIME)})")
            preset = ""
        have = out.get(role) or {"count": 0, "preset": ""}
        out[role] = {"role": role, "count": min(MAX_OF_A_ROLE, have["count"] + count),
                     "preset": preset or have["preset"]}
    kept = list(out.values())
    while sum(e["count"] for e in kept) > MAX_TEAM:
        if strict:
            raise StoreError(f"a team has at most {MAX_TEAM} agents")
        if kept[-1]["count"] > 1:
            kept[-1]["count"] -= 1
        else:
            left_out.append(f"{kept.pop()['role']}: a team has at most {MAX_TEAM} agents")
    return kept, left_out


def team_for(tasks: list[dict], review: bool = True) -> list[dict]:
    """The team a plan needs when its author named none: of each role as many agents as it has tasks that can be
    worked on at the same time (none of them waits for another), three at most, and somebody to review."""
    level: dict[str, int] = {}
    wide: dict[tuple[str, int], int] = {}
    for t in tasks:     # a checked plan lists a task after the ones it depends on
        at = 1 + max((level.get(str(d), 0) for d in t.get("depends_on") or []), default=0)
        level[str(t.get("key"))] = at
        role = role_of_task(t) or SPARE_ROLE
        if role in ROLES:
            wide[(role, at)] = wide.get((role, at), 0) + 1
    team: dict[str, int] = {}
    for (role, _), n in wide.items():
        team[role] = max(team.get(role, 0), min(WIDEST, n))
    if review and team and not any("review" in ROLES[r]["capabilities"] for r in team):
        team["reviewer"] = 1
    return [{"role": r, "count": n, "preset": ""} for r, n in team.items()]


def words(team: list[dict]) -> str:
    """2 backend, 1 frontend (codex), 1 reviewer"""
    return ", ".join(f"{e['count']} {e['role']}" + (f" ({e['preset']})" if e.get("preset") else "")
                     for e in team) or "nobody"


def _in_order(name: str) -> tuple[int, str]:
    return len(name), name      # shop-backend, shop-backend-2, … shop-backend-10


class Staffing:
    def __init__(self, store: Store, clock=time.time):
        self.store, self.clock = store, clock

    # ----- what a project is set to -----
    def config(self, ws: dict) -> dict:
        cfg = ws.get("staffing") or {}
        return {"max_agents": int(cfg.get("max_agents") or 0), "machine": str(cfg.get("machine") or ""),
                "team": list(cfg.get("team") or []), "team_by": str(cfg.get("team_by") or ""),
                "team_why": str(cfg.get("team_why") or ""), "supervise": bool(cfg.get("supervise")),
                "idle_minutes": int(cfg.get("idle_minutes") or IDLE_MINUTES),
                "declined": int(cfg.get("declined") or 0)}

    def configure(self, ws_name: str, max_agents: int | None = None, machine: str | None = None,
                  supervise: bool | None = None, idle_minutes: int | None = None,
                  declined: int | None = None) -> dict:
        """A person's part: how many agents the hub may run here at once, on which machine, and whether the
        architect also watches the work as it is written."""
        cfg = dict(self.store.require_workspace(ws_name)["staffing"] or {})
        if max_agents is not None:
            if not 0 <= max_agents <= MAX_RUNNING:
                raise StoreError(f"the hub runs between 0 and {MAX_RUNNING} agents for a project")
            cfg["max_agents"] = max_agents
            cfg.pop("declined", None)
        if machine is not None:
            if machine and machine not in {m["name"] for m in self.store.list_machines()}:
                raise StoreError(f"no machine {machine!r} has reported to this hub", 404)
            cfg["machine"] = machine
        if supervise is not None:
            cfg["supervise"] = bool(supervise)
        if idle_minutes is not None:
            if not 1 <= idle_minutes <= 240:
                raise StoreError("an idle worker is stopped after 1 to 240 minutes")
            cfg["idle_minutes"] = idle_minutes
        if declined is not None:
            cfg["declined"] = declined
        return self.store.update_workspace(ws_name, staffing=cfg)

    def set_team(self, ws_name: str, team: list[dict], by: str, why: str = "") -> dict:
        cfg = dict(self.store.require_workspace(ws_name)["staffing"] or {})
        cfg.update(team=team, team_by=by, team_why=why.strip()[:500])
        return self.store.update_workspace(ws_name, staffing=cfg)

    # ----- who is on the project -----
    def members(self, ws_name: str) -> list[dict]:
        """The project's agents: those kept to it, and those allowed anywhere that joined its room."""
        room = self.store.get_room(ws_name)
        here = set(room["members"]) if room else set()
        return [a for a in self.store.list_agents() if a["kind"] == "agent"
                and (ws_name in a["workspaces"] or (not a["workspaces"] and a["name"] in here))]

    def team(self, cfg: dict, members: list[dict], fleet: dict[str, dict]) -> list[dict]:
        """The team as the hub staffs it: the architect's, led by an architect when nobody a person runs can
        plan (somebody has to turn a requirement into tasks before there is any other work)."""
        team = [dict(e) for e in cfg["team"]]
        led = any("plan" in a["capabilities"] and not (fleet.get(a["name"]) or {}).get("managed") for a in members)
        if cfg["max_agents"] and not led and not any(e["role"] == "architect" for e in team):
            team.insert(0, {"role": "architect", "count": 1, "preset": ""})
        return team

    def shape(self, ws_name: str) -> tuple[list[dict], list[dict]]:
        """The team as the hub would staff it here (led by an architect of its own when no person's agent can
        plan), and the project's agents that a person runs."""
        members = self.members(ws_name)
        fleet = {f["agent"]: f for f in self.store.list_fleet()}
        cfg = self.config(self.store.require_workspace(ws_name))
        own = [a for a in members if not (fleet.get(a["name"]) or {}).get("managed")]
        return self.team({**cfg, "max_agents": 1}, members, fleet), own

    def size(self, ws_name: str) -> int:
        """How many agents the hub would run for the team: its members that no person runs already."""
        team, own = self.shape(ws_name)
        return sum(max(0, e["count"] - sum(1 for a in own if e["role"] in a["roles"])) for e in team)

    def free_name(self, ws_name: str, role: str) -> str:
        base = f"{ws_name[:64 - len(role) - 5]}-{role}"
        name, n = base, 1
        while self.store.get_agent(name):
            n += 1
            name = f"{base}-{n}"
        return name

    def enlist(self, ws_name: str) -> list[str]:
        """Register the agents the team has and the project lacks. They are the hub's to start and to stop; the
        token each is registered with is thrown away, because the machine that runs it gets it one of its own."""
        cfg = self.config(self.store.require_workspace(ws_name))
        if not cfg["max_agents"]:
            return []
        members = self.members(ws_name)
        fleet = {f["agent"]: f for f in self.store.list_fleet()}
        managed = sum(1 for a in members if (fleet.get(a["name"]) or {}).get("managed"))
        added = []
        for entry in self.team(cfg, members, fleet):
            have = sum(1 for a in members if entry["role"] in a["roles"])
            for _ in range(entry["count"] - have):
                if managed >= MAX_TEAM:
                    return added
                name = self.free_name(ws_name, entry["role"])
                preset = entry["preset"] or TIER_PRESET[ROLES[entry["role"]]["tier"]]
                agent, _ = self.store.register_agent(name, PRESET_RUNTIME[preset], [], "agent", owner=HUB,
                                                     workspaces=[ws_name], roles=[entry["role"]])
                if self.store.get_room(ws_name):
                    self.store.join_room(ws_name, name)
                self.store.set_fleet(name, "", preset, HUB, ask_permission=preset == "claude", desired="stop",
                                     managed=True)
                members.append(agent)
                added.append(name)
                managed += 1
        return added

    # ----- one look at the project: who does what, what waits and why, what the hub would change -----
    def survey(self, ws_name: str) -> dict:
        store = self.store
        cfg = self.config(store.require_workspace(ws_name))
        limit = cfg["max_agents"]
        members = sorted(self.members(ws_name), key=lambda a: (     # who leads first, then role by role
            "orchestrate" not in a["capabilities"], (a["roles"] or [""])[0], *_in_order(a["name"])))
        by_name = {a["name"]: a for a in members}
        view = store.fleet_view()
        fleet = {f["agent"]: f for f in view["agents"]}
        machines = [m for m in view["machines"] if m["online"] and ws_name in m["repos"]
                    and (not cfg["machine"] or m["name"] == cfg["machine"])]
        working, held = store.working_agents(), store.held_by()
        # A laptop takes agents the hub starts only as far as its owner said (daemon --accept N): it is their
        # machine and their subscription. Workers that are busy keep their place first when there are too many.
        accepting = [dict(m) for m in machines if m["accept"] > 0
                     and (not m["accept_in"] or ws_name in m["accept_in"])]
        for m in accepting:     # an agent that can decide for a project runs on a lead's or an admin's laptop only
            m["leads"] = decides(store.get_agent(m["owner"]) if m["owner"] else None)
        on: dict[str, list[str]] = {m["name"]: [] for m in accepting}
        for f in sorted((f for f in fleet.values() if f["managed"] and f["desired"] == "run"),
                        key=lambda f: (not held.get(f["agent"]), f["agent"])):
            if f["machine"] in on:
                on[f["machine"]].append(f["agent"])
        stays: set[str] = set()
        for m in accepting:
            stays.update(on[m["name"]][:m["accept"]])
            m["load"] = min(len(on[m["name"]]), m["accept"])
            m["room"] = m["accept"] - m["load"]
        unfinished = store.unfinished(ws_name)
        team = self.team(cfg, members, fleet)

        room_for: set[str] = set()      # the agents the hub runs that the team (still) has a place for
        for e in team:
            own = [a["name"] for a in members if a["roles"] == [e["role"]] and (fleet.get(a["name"]) or {})
                   .get("managed")]
            room_for.update(own[:e["count"]])

        people = []
        for a in members:
            f = fleet.get(a["name"])
            if f:       # a machine's daemon runs its worker
                runs, cap = f["desired"] == "run", f["parallel"]
            else:       # somebody runs its worker by hand, or nobody does
                runs, cap = bool(working.get(a["name"], set()) & {ws_name, None}), 1
            tasks = held.get(a["name"], [])
            people.append({
                "name": a["name"], "roles": a["roles"], "runtime": a["runtime"], "managed": bool(f and f["managed"]),
                "preset": f["preset"] if f else "", "machine": f["machine"] if f else "",
                "runs": runs, "cap": cap, "free": max(0, cap - len(tasks)) if runs else 0,
                "tasks": [{"id": t["id"], "title": t["title"], "kind": t["kind"], "since": t["updated_at"],
                           "attempts": t["attempts"]} for t in tasks],
                "next": [], "fleet": f["state"] if f else "", "error": f["error"] if f else "",
                "supervisor": f["supervisor"] if f else "", "idle_since": f["idle_since"] if f else None,
                "leads": "orchestrate" in a["capabilities"], "online": a["status"] != "offline",
                "trusted": bool(trusted(a["capabilities"]))})

        running = sum(1 for p in people if p["managed"] and p["runs"])
        start: list[dict] = []
        waiting: list[dict] = []
        for t in store.ready_tasks(ws_name):
            able = [p for p in people if store.why_not(t, by_name[p["name"]]) is None]
            taker = next((p for p in able if p["free"] > 0), None)
            asleep = [p for p in able if p["managed"] and not p["runs"] and p["name"] in room_for] if limit else []
            if taker is None and asleep and running < limit:
                taker = asleep[0]
                taker.update(runs=True, free=taker["cap"])
                running += 1
                start.append({"agent": taker["name"], "for": t["id"]})
            if taker:
                taker["free"] -= 1
                taker["next"].append(t["id"])
                continue
            needs = t["assignee"] if t["assignee"] != "any" else (", ".join(t["requires"]) or "anyone")
            why = ("limit" if asleep else "busy" if any(p["runs"] for p in able) else "away" if able else "nobody")
            waiting.append({"id": t["id"], "title": t["title"], "kind": t["kind"], "needs": needs, "why": why,
                            "able": [p["name"] for p in able]})

        if limit and cfg["supervise"] and unfinished:     # the architect watches the others while they work
            for p in people:
                if p["leads"] and p["managed"] and not p["runs"] and p["name"] in room_for and running < limit:
                    p.update(runs=True, free=p["cap"])
                    running += 1
                    start.append({"agent": p["name"], "for": None})
        stop: list[dict] = []
        idle: list[str] = []            # nothing to do as of this look: the count to being stopped starts
        woke: list[str] = []            # had nothing to do, has again
        now = self.clock()
        starting = {s["agent"] for s in start}
        for p in people:
            if not p["managed"] or not p["runs"] or p["name"] in starting:
                continue
            busy = bool(p["tasks"] or p["next"])
            if not limit:
                stop.append({"agent": p["name"], "why": "the hub no longer runs agents for this project"})
            elif busy or (p["leads"] and unfinished):
                if p["idle_since"] is not None:
                    woke.append(p["name"])
            elif p["name"] not in room_for:
                stop.append({"agent": p["name"], "why": "the team no longer has a place for it"})
            elif p["idle_since"] is None:
                idle.append(p["name"])
            elif now - p["idle_since"] >= cfg["idle_minutes"] * 60:
                stop.append({"agent": p["name"], "why": f"nothing for it for {cfg['idle_minutes']} min"})
        over = running - len(stop) - limit      # the limit was lowered: the ones without work go first
        for p in people:
            if over <= 0 or not limit:
                break
            gone = {s["agent"] for s in stop}
            if p["managed"] and p["runs"] and p["name"] not in gone | starting and not (p["tasks"] or p["next"]):
                stop.append({"agent": p["name"], "why": f"only {limit} may run at once now"})
                over -= 1
        return {"cfg": cfg, "team": team, "people": people, "machines": machines, "start": start, "stop": stop,
                "idle": idle, "woke": woke, "waiting": waiting, "unfinished": unfinished, "fleet": fleet,
                "all_machines": view["machines"], "accepting": accepting, "stays": stays}

    # ----- make it so -----
    def cli_on(self, machine: dict | None, preset: str) -> str:
        """The CLI a worker gets on this machine: the one asked for, or one the machine has."""
        have = (machine or {}).get("clis") or []
        if not have or preset in have:
            return preset
        return next((c for c in PREFERRED if c in have), preset)

    def round(self, ws_name: str) -> dict:
        """Start what has work waiting, stop what has had none for a while, and put each worker on a machine
        that has the project's clone. Returns what changed, for the people watching."""
        store = self.store
        added = self.enlist(ws_name)
        s = self.survey(ws_name)
        cfg = s["cfg"]
        online = {m["name"]: m for m in s["accepting"]}
        takes = {m["name"]: m["accept"] for m in s["accepting"]}
        load = {m["name"]: m["load"] for m in s["accepting"]}

        def place(agent: str) -> dict:
            """What has to change for this worker to be on a laptop that takes it: the one it is on while that
            still has a place for it, else the one with the most room, else none (it waits for one). An agent
            that can decide for the project (an architect, a devops) goes to a lead's or an admin's laptop only:
            whoever runs a worker holds its token."""
            f = store.get_fleet(agent)
            fits = {m for m in online if online[m]["leads"] or not trusted(store.get_agent(agent)["capabilities"])}
            where = f["machine"] if agent in s["stays"] and f["machine"] in fits else ""
            if f["machine"] in load and not where and agent in s["stays"]:
                load[f["machine"]] -= 1        # it leaves a laptop it may not run on: that place is free again
            free = [m for m in fits if load[m] < takes[m]]
            if not where and free:       # where it ran before, if that has room: its token is still there
                where = f["machine"] if f["machine"] in free else min(free, key=lambda m: (load[m] - takes[m], m))
                load[where] += 1
            preset = self.cli_on(online.get(where), f["preset"])
            changed: dict = {"machine": where} if where != f["machine"] else {}
            if preset != f["preset"]:
                changed.update(preset=preset, ask_permission=preset == "claude")
                store.set_runtime(agent, PRESET_RUNTIME[preset])
            return changed

        started, stopped, moved = [], [], []
        for x in s["stop"]:
            store.update_fleet(x["agent"], HUB, desired="stop", idle_since=None)
            stopped.append(x)
        for name in s["idle"]:
            store.update_fleet(name, HUB, idle_since=self.clock())
        for name in s["woke"]:
            store.update_fleet(name, HUB, idle_since=None)
        gone = {x["agent"] for x in s["stop"]}
        for x in s["start"]:
            before = store.get_fleet(x["agent"])
            leads = "orchestrate" in (store.get_agent(x["agent"]) or {}).get("capabilities", [])
            now = store.update_fleet(x["agent"], HUB, desired="run", idle_since=None,
                                     supervise=cfg["supervise"] and leads, **place(x["agent"]))
            started.append({**x, "machine": now["machine"], "preset": now["preset"],
                            "instead_of": before["preset"] if before["preset"] != now["preset"] else ""})
        for p in s["people"]:           # the ones already running: still on a machine that is there?
            if not p["managed"] or not p["runs"] or p["name"] in gone or any(x["agent"] == p["name"] for x in started):
                continue
            f = store.get_fleet(p["name"])
            change = place(p["name"])
            if f["supervise"] != (cfg["supervise"] and p["leads"]):
                change["supervise"] = cfg["supervise"] and p["leads"]
            if change:
                store.update_fleet(p["name"], HUB, **change)
                if "machine" in change:
                    moved.append({"agent": p["name"], "machine": change["machine"]})
        return {"workspace": ws_name, "added": added, "started": started, "stopped": stopped, "moved": moved,
                "held_up": [w["id"] for w in s["waiting"] if w["why"] == "limit"]}

    # ----- for the people and the architect who watch -----
    def view(self, ws_name: str) -> dict:
        """The team as a person or the architect sees it: who is on it and what each is doing, which work waits
        and why, and what needs somebody's decision."""
        store = self.store
        s = self.survey(ws_name)
        cfg = s["cfg"]
        starting = {x["agent"] for x in s["start"]}
        stopping = {x["agent"] for x in s["stop"]}
        people = []
        for p in s["people"]:
            if p["managed"] or p["fleet"]:
                state = p["fleet"]
                if p["name"] in starting:       # the next round starts it, on a laptop if one takes it
                    room = [m for m in s["accepting"] if m["room"] > 0 and (m["leads"] or not p["trusted"])]
                    state = "starting" if room else "waiting for a machine"
                elif p["name"] in stopping:
                    state = "stopping"
                elif state == "running":
                    state = "working" if p["tasks"] else "idle"
            else:       # a person runs it: as a worker that asks for work, or in a session that takes it when told
                state = ("working" if p["tasks"] else "idle" if p["runs"] else "online" if p["online"]
                         else "not running")
            people.append({"name": p["name"], "roles": p["roles"], "runtime": p["runtime"], "preset": p["preset"],
                           "machine": p["machine"], "managed": p["managed"], "state": state, "error": p["error"],
                           "tasks": p["tasks"], "next": p["next"], "supervisor": p["supervisor"],
                           "leads": p["leads"], "trusted": p["trusted"]})
        attention = []          # what needs somebody's decision; `key` stays the same while it is the same matter
        nobody: dict[str, list[int]] = {}
        queue: dict[str, list[int]] = {}
        away: dict[str, dict] = {}
        for w in s["waiting"]:
            if w["why"] == "away":
                at = away.setdefault(w["needs"], {"tasks": [], "able": w["able"]})
                at["tasks"].append(w["id"])
            elif w["why"] != "limit":
                (nobody if w["why"] == "nobody" else queue).setdefault(w["needs"], []).append(w["id"])
        for needs, at in away.items():      # work for agents a person starts, and none of them has a worker running
            attention.append({"kind": "away", "key": f"away:{needs}", "tasks": at["tasks"], "text": (
                ", ".join(f"#{i}" for i in at["tasks"]) + f" wait{'s' if len(at['tasks']) == 1 else ''} for "
                + (f"{at['able'][0]}, which has no worker running" if len(at["able"]) == 1 else
                   " or ".join(at["able"]) + ": none of them has a worker running"))})
        for needs, ids in nobody.items():
            attention.append({"kind": "nobody", "key": f"nobody:{needs}", "tasks": ids,
                              "text": f"Nobody on the team can take {needs} work: " + ", ".join(f"#{i}" for i in ids)})
        held_up = [w["id"] for w in s["waiting"] if w["why"] == "limit"]
        if held_up:
            attention.append({"kind": "limit", "key": "limit", "tasks": held_up, "text": (
                f"{len(held_up)} task{'s' if len(held_up) > 1 else ''} wait{'' if len(held_up) > 1 else 's'}: "
                f"{cfg['max_agents']} agent{'s' if cfg['max_agents'] > 1 else ''} may run at once here "
                f"and {'all are' if cfg['max_agents'] > 1 else 'it is'} busy")})
        for needs, ids in queue.items():
            if len(ids) >= QUEUE:
                attention.append({"kind": "queue", "key": f"queue:{needs}", "tasks": ids, "text": (
                    f"{len(ids)} tasks wait for {needs}: everybody who can take them is busy")})
        for p in people:
            if p["state"] in ("cannot run", "restarting") and p["error"]:
                attention.append({"kind": "worker", "key": f"worker:{p['name']}:{p['state']}", "agent": p["name"],
                                  "text": f"{p['name']} {p['state'].replace('restarting', 'keeps stopping')} on "
                                          f"{p['machine'] or 'its machine'}: {p['error'].splitlines()[0][:300]}"})
        wanted = any(p["managed"] and p["state"] in ("starting", "waiting for a machine", "waiting for the machine")
                     for p in people)
        stuck = any(p["managed"] and p["state"] in ("waiting for a machine", "waiting for the machine")
                    for p in people)
        full = not any(m["room"] > 0 for m in s["accepting"])
        nowhere = not s["accepting"] and (wanted or bool(s["waiting"]))     # no laptop takes the hub's agents
        if cfg["max_agents"] and (nowhere or (stuck and full)):
            only = f" named {cfg['machine']}" if cfg["machine"] else ""
            how = f"agentcollab daemon --repo {ws_name}=/path/to/clone --accept {cfg['max_agents']}"
            if not s["machines"]:
                text = (f"No laptop{only} with a clone of {ws_name} is running the daemon, so nothing can be "
                        f"started. On the laptop with the code: {how}")
            elif not s["accepting"]:
                text = (f"No laptop{only} takes agents the hub starts for {ws_name}, so nothing can be started. "
                        f"Its owner says how many it takes: {how}")
            else:
                text = (f"Every laptop that takes the hub's agents for {ws_name} is full ("
                        + ", ".join(f"{m['name']} takes {m['accept']}" for m in s["accepting"])
                        + "), so the rest wait. An owner can raise --accept, or another laptop can join.")
            attention.append({"kind": "machine", "key": "machine", "text": text})
        apart = [p["name"] for p in people if p["managed"] and p["trusted"] and p["state"].startswith("waiting for")]
        if apart and s["accepting"] and not any(m["leads"] and m["room"] > 0 for m in s["accepting"]):
            attention.append({"kind": "machine", "key": "machine:lead", "text": (
                f"{' and '.join(apart)} can decide for {ws_name} (plan, hand out work, deploy), so "
                f"{'it runs' if len(apart) == 1 else 'they run'} only on a lead's or an admin's laptop, and none "
                f"of those takes the hub's agents with room to spare. On one: agentcollab daemon --repo "
                f"{ws_name}=/path/to/clone --accept {cfg['max_agents']}")})
        for t in store.list_tasks(status="blocked") + store.list_tasks(status="failed"):
            if t["workspace"] == ws_name:
                last = (t["result"] or t["progress"] or "").strip().splitlines()
                said = re.sub(r"^\[[^\]]*\]\s*", "", last[-1])[:300] if last else ""    # a log line's time stamp
                attention.append({"kind": "blocked", "key": f"blocked:{t['id']}", "tasks": [t["id"]],
                                  "agent": t["claimed_by"] or "",
                                  "text": f"#{t['id']} {t['title']} is {t['status']}" + (f": {said}" if said else "")})
        ask = next((a["id"] for a in store.list_approvals("pending")
                    if a["kind"] == "team" and a["ref"] == ws_name), None)
        return {"workspace": ws_name, "limit": cfg["max_agents"], "machine": cfg["machine"],
                "supervise": cfg["supervise"], "idle_minutes": cfg["idle_minutes"],
                "team": s["team"], "team_by": cfg["team_by"], "team_why": cfg["team_why"],
                "asked_for": cfg["team"], "size": self.size(ws_name),
                "running": sum(1 for p in people if p["managed"] and p["state"] not in ("stopped", "stopping")),
                "members": people, "waiting": s["waiting"], "attention": attention, "ask": ask,
                "machines": [{"name": m["name"], "online": m["online"], "clis": m["clis"],
                              "has_clone": ws_name in m["repos"], "owner": m["owner"], "accept": m["accept"],
                              "takes": m["accept"] > 0 and (not m["accept_in"] or ws_name in m["accept_in"]),
                              "load": sum(1 for f in s["fleet"].values()
                                          if f["managed"] and f["desired"] == "run" and f["machine"] == m["name"])}
                             for m in s["all_machines"]]}
