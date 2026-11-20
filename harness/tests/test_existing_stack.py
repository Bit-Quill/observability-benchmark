# SPDX-License-Identifier: Apache-2.0
"""D-170: a stack bound `existing: true` never reaches the deploy path. Its env.json comes from the campaign home or,
when the home has none, from the binding's env_from (copied with its known_hosts, only when it names the same run
id); without either the job halts with the reason. A stack that is not existing still deploys as before."""
import json

from test_campaign import eng, fake_env  # noqa: F401  (fixture)


def _no_deploy(e):
    bg = e.home / "bg"
    return not bg.exists() or not [d.name for d in bg.iterdir() if d.name.startswith(("deploy-", "teardown-"))]


def _owner(tmp_path, run, named=None):
    """The env.json and known_hosts of the home that deployed the stack (the controller's home)."""
    d = tmp_path / "owner" / "stacks" / run
    d.mkdir(parents=True)
    (d / "env.json").write_text(json.dumps(fake_env(named or run)))
    (d / "known_hosts").write_text("198.51.100.1 ssh-ed25519 AAAA\n")
    return d / "env.json"


def test_existing_stack_with_env_from_only_gets_its_env_and_goes_to_checking(eng, tmp_path):
    (eng.home / "stacks" / "rb" / "env.json").unlink()
    eng.bind["stacks"]["B"]["env_from"] = str(_owner(tmp_path, "rb"))
    j = eng.spec.job("sweep")                          # stack B, existing
    eng.step(j)
    js = eng.state["jobs"]["sweep"]
    assert js["phase"] == "checking" and js["history"][-1]["note"] == "existing stack rb"
    assert json.loads((eng.home / "stacks" / "rb" / "env.json").read_text())["run_id"] == "rb"
    assert (eng.home / "stacks" / "rb" / "known_hosts").read_text().startswith("198.51.100.1 ")
    assert _no_deploy(eng) and not any(h["to"] in ("deploying", "queued") for h in js["history"])


def test_existing_stack_without_env_or_env_from_halts_and_deploys_nothing(eng):
    (eng.home / "stacks" / "rb" / "env.json").unlink()
    j = eng.spec.job("sweep")
    eng.step(j)
    js = eng.state["jobs"]["sweep"]
    assert js["phase"] == "halted"
    assert "existing stack rb" in js["history"][-1]["note"] and "no env_from" in js["history"][-1]["note"]
    assert any(e["kind"] == "halted" and e["level"] == "alert" and "nothing was deployed" in e["text"]
               for e in eng.state["events"])
    eng.step(j)                                        # halted stays halted: no later poll deploys it
    assert js["phase"] == "halted" and _no_deploy(eng)


def test_existing_stack_whose_env_from_is_missing_or_names_another_run_halts(eng, tmp_path):
    (eng.home / "stacks" / "rb" / "env.json").unlink()
    eng.bind["stacks"]["B"]["env_from"] = str(tmp_path / "nowhere" / "env.json")
    eng.step(eng.spec.job("sweep"))
    assert eng.state["jobs"]["sweep"]["phase"] == "halted" and "does not exist" in \
        eng.state["jobs"]["sweep"]["history"][-1]["note"]
    eng.state["jobs"]["sweep"].update(phase="pending", history=[])
    eng.bind["stacks"]["B"]["env_from"] = str(_owner(tmp_path, "rb", named="rz"))
    eng.step(eng.spec.job("sweep"))
    js = eng.state["jobs"]["sweep"]
    assert js["phase"] == "halted" and "names run 'rz', not 'rb'" in js["history"][-1]["note"]
    assert not (eng.home / "stacks" / "rb" / "env.json").exists() and _no_deploy(eng)


def test_existing_stack_home_env_naming_another_run_halts(eng):
    (eng.home / "stacks" / "rb" / "env.json").write_text(json.dumps(fake_env("rz")))
    eng.step(eng.spec.job("sweep"))
    js = eng.state["jobs"]["sweep"]
    assert js["phase"] == "halted" and "names run 'rz'" in js["history"][-1]["note"] and _no_deploy(eng)


def test_existing_stack_is_never_torn_down_or_deployed_on_a_failure(eng):
    j = eng.spec.job("sweep")
    eng.step(j)
    js = eng.state["jobs"]["sweep"]
    assert js["phase"] == "checking"
    eng.infra_failure(j, js, "deploy/wait rc=1: boom", redeploy=True)
    assert js["phase"] == "halted" and "no redeploy" in js["history"][-1]["note"] and _no_deploy(eng)
    js["phase"] = "pending"
    eng.start_deploy(j, js, "a", "rb", eng.stack_env_path("rb"))   # the last guard before a deploy command
    assert js["phase"] == "halted" and "deploy step" in js["history"][-1]["note"] and _no_deploy(eng)


def test_a_stack_that_is_not_existing_still_deploys(eng):
    j = eng.spec.job("t0-r1")                          # stack C: no `existing`
    eng.step(j)
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "deploying" and "obench.env deploy" in js["deploy"]["cmd"]
    assert (eng.home / "bg" / js["deploy"]["name"]).is_dir()
