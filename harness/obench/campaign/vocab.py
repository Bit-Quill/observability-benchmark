# SPDX-License-Identifier: Apache-2.0
"""One vocabulary of the campaign engine, read by the engine, its status, the command reader, the Mission Control
publisher and (through the `vocab` block the publisher writes into campaign.json) the dashboard: job phases, final
unit statuses, the run-id rule, the job kinds that restart and the phases they restart in, and the command
allowlist with its parameters. The command Lambda in infra/mission-control/template.yaml cannot import this module;
a test keeps its inline allowlist equal to COMMANDS.

Phases that no current engine sets (waiting_ready, failed_deploy, waiting_input) are still listed: earlier engine
versions set them, and their state files can carry them.
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------------------------- job phases
STOPPED = ("halted", "rejected", "failed_deploy", "teardown_unverified")      # no ETA until resumed or restarted
TERMINAL = ("done", "halted", "failed_deploy", "rejected")                    # the engine steps such a job no more
HISTORY_PHASES = ("halted", "rejected", "failed_deploy")                      # a held job here is history
RERUN_PHASES = ("rerunning",)                                                 # failed units rerun on the loaded data
# a held job is still stepped in these phases (a process of it is in flight)
HOLD_PASSES = ("running", "trials", "archiving", "tearing_down", "teardown_unverified", "aborting", "deploying",
               "recovering", "rerunning")
# a job's stack is deployed in these phases and released again when the job ends (when the job tears it down)
HOLDS_STACK = ("deploying", "waiting_ready", "recovering", "checking", "preparing", "ready", "preflight", "running",
               "trials", "rerunning", "archiving", "tearing_down")
# work runs on the job's stack now (the publisher polls host and domain series only then)
LIVE_PHASES = ("deploying", "preflight", "preparing", "running", "trials", "recovering", "rerunning", "reporting",
               "archiving", "aborting", "tearing_down")
KNOWN_PHASES = ("pending", "queued", "deploying", "waiting_ready", "checking", "preparing", "ready", "preflight",
                "running", "trials", "recovering", "rerunning", "reporting", "archiving", "tearing_down",
                "teardown_unverified", "aborting", "held", "halted", "done", "failed_deploy", "rejected", "waiting_input")

# conductor states in which a run stopped at a gate (qualification, compatibility, answers, preflight)
CONDUCTOR_GATE_STOPS = ("qual_failed", "compat_blocked", "blocked_answers", "preflight_failed")

# ---------------------------------------------------------------------------------------------- units
FINAL = ("done", "invalid", "failed", "skipped")          # a unit's final status (from its last unit_end)

# ---------------------------------------------------------------------------------------------- restarts
RESTARTABLE = ("round", "tuned_round", "repro", "tune")
_RESTART_PHASES = {"tune": ("halted", "trials", "preflight", "preparing", "pending")}
_RESTART_DEFAULT = ("halted", "running")


def restart_phases(kind: str) -> tuple:
    """The phases in which the engine accepts a restart signal for a job of this kind (none when it cannot
    restart)."""
    if kind not in RESTARTABLE:
        return ()
    return _RESTART_PHASES.get(kind, _RESTART_DEFAULT)


# ---------------------------------------------------------------------------------------------- commands (D-73)
# action -> the params it may carry (the engine's reader, the tunnel server and the command Lambda)
COMMANDS = {"start-campaign": (), "hold": ("reason",), "release": (), "stop": (), "restart": (),
            "run-test": ("tier", "only", "query", "reuse_load"), "lease": (), "unlease": ()}
ALLOWED = tuple(COMMANDS)


def job_actions(kind: str, phase: str, held: bool) -> list:
    """The commands a job accepts now, by the rules commands.apply and Engine.step apply (Mission Control offers
    exactly these): `phase` is the engine's own phase (a held job keeps it underneath the hold). Lease and unlease
    are commands on stacks, not on jobs."""
    out = []
    if kind == "quick":
        if phase in ("done", "pending") or held:
            out.append("start-campaign")
        out.append("run-test")
        if phase == "running":
            out.append("stop")
    elif kind in RESTARTABLE:
        if phase == "running":                     # stop needs a running conductor (commands.apply)
            out.append("stop")
        if phase in restart_phases(kind):          # Engine.step takes the restart signal in these phases only
            out.append("restart")
    out.append("release" if held else "hold")
    return out


def doc() -> dict:
    """The vocabulary as published in campaign.json (`vocab`) for the dashboard."""
    return {"stopped": list(STOPPED), "live": list(LIVE_PHASES), "final": list(FINAL),
            "restartable": {k: list(restart_phases(k)) for k in RESTARTABLE},
            "commands": {a: list(p) for a, p in COMMANDS.items()}}

# ---------------------------------------------------------------------------------------------- run ids
REPORT_BUDGET_S = 900          # quick mode: from the last group's end to a built report, unless params say otherwise


def run_id(started: str) -> str:
    """The id of a quick job's run (its published reports' folder) from its start time: run-YYYYMMDDTHHMMSS."""
    return "run-" + re.sub(r"[-:]", "", started)[:15]
