"""Who may do what on a hub that several people share.

A person has one of three kinds of access:

    developer   takes part: reads everything, talks, adds tasks, answers agents' questions, registers agents and
                runs them on their own laptops, and acts on the tasks those agents hold
    lead        also decides for a project: approves plans, documents, stage gates, merges and go-live, sets
                limits and settings, and acts on any task
    admin       also decides who is here: invites people, changes their access, removes them

An agent has an owner: the person who registered it. The agents the hub adds to a team belong to the hub. A
laptop that runs the daemon has an owner too: the person whose token it reported with first.

These functions only answer questions about dictionaries the store returned. The hub asks them before it acts, and
the web UI asks the same ones before it shows a button.
"""

from __future__ import annotations

ACCESS = ("developer", "lead", "admin")
HUB = "agentcollab"
# Capabilities that carry a project's authority: an agent that has one can record decisions, pause and hand out
# other agents' work, change the team, or deploy. Only a lead or an admin gives them to an agent.
TRUSTED = ("orchestrate", "role:devops")
# Prefixes, not secrets: a person's own token for a terminal, and a laptop's token, with which its daemon can
# serve that laptop and nothing else.
PERSON_TOKEN = "ac_pat_"        # noqa: S105 # nosec B105
MACHINE_TOKEN = "ac_mch_"       # noqa: S105 # nosec B105


def is_person(me: dict | None) -> bool:
    return bool(me) and me.get("kind") == "human"


def decides(me: dict | None) -> bool:
    """A lead or an admin: somebody who decides for a project."""
    return is_person(me) and me.get("access") in ("lead", "admin")


def is_admin(me: dict | None) -> bool:
    return is_person(me) and me.get("access") == "admin"


def owns(me: dict | None, agent: dict | None) -> bool:
    return bool(is_person(me) and agent and agent.get("kind") == "agent" and agent.get("owner") == me["name"])


def may_run(me: dict | None, agent: dict | None) -> bool:
    """May this person start this agent's worker, give it another token, or change what it may do? Its owner
    and an admin may; a lead may for an agent that belongs to nobody or to the hub."""
    if not is_person(me) or not agent or agent.get("kind") != "agent":
        return False
    return owns(me, agent) or is_admin(me) or (decides(me) and agent.get("owner") in ("", HUB))


def trusted(capabilities: list[str] | None) -> list[str]:
    return sorted(c for c in capabilities or [] if c in TRUSTED)


def may_decide(me: dict | None, approval: dict, requester: dict | None = None, laptop_owner: str = "") -> bool:
    """May this person answer what an agent (or the hub) asked?

    A question: anybody here. A permission request (may I run this command?): the agent's owner, the owner of the
    laptop its worker runs on, a lead or an admin. Everything else decides something for the project: a lead or
    an admin."""
    if not is_person(me):
        return False
    if approval.get("kind") == "question":
        return True
    if approval.get("kind") == "permission":
        return decides(me) or owns(me, requester) or bool(laptop_owner and laptop_owner == me["name"])
    return decides(me)


def who_decides(approval: dict) -> str:
    """In words, for the person who may not."""
    if approval.get("kind") == "question":
        return "anybody here"
    if approval.get("kind") == "permission":
        return "the agent's owner, the laptop's owner, a lead or an admin"
    return "a lead or an admin"
