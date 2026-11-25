# SPDX-License-Identifier: Apache-2.0
"""The agent skills (skills/<name>/SKILL.md, Agent Skills layout) and AGENTS.md: front matter, links, every
repository path they name exists, and every deploy/up.sh option they list exists in the parser."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILLS = sorted((ROOT / "skills").glob("*/SKILL.md"))
DOCS = [ROOT / "AGENTS.md"] + sorted((ROOT / "skills").rglob("*.md"))
TOPS = ("deploy/", "tools/", "harness/", "docs/", "campaigns/", "plans/", "infra/", "mission-control/", "queries/",
        "generator/", "samples/", "schemas/", "skills/")


def _front(p):
    t = p.read_text()
    assert t.startswith("---\n"), p
    head = t[4:t.index("\n---\n", 4)]
    return dict(ln.split(": ", 1) for ln in head.splitlines() if ": " in ln)


def test_skills_have_agent_skills_front_matter():
    assert {p.parent.name for p in SKILLS} >= {"obench-run", "obench-operate", "obench-results", "obench-develop"}
    for p in SKILLS:
        f = _front(p)
        assert f.get("name") == p.parent.name and re.fullmatch(r"[a-z0-9-]{1,64}", f["name"]), p
        assert 40 < len(f.get("description", "")) <= 1024, p
        assert len(p.read_text().splitlines()) < 300, p


def test_agents_md_lists_every_skill_and_readme_links_it():
    a = (ROOT / "AGENTS.md").read_text()
    for p in SKILLS:
        assert "skills/%s/SKILL.md" % p.parent.name in a
    assert "(AGENTS.md)" in (ROOT / "README.md").read_text()


def test_links_and_named_paths_exist():
    missing = []
    for p in DOCS:
        t = p.read_text()
        for link in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", t):
            if not link.startswith("http") and not (p.parent / link).exists():
                missing.append("%s: link %s" % (p.relative_to(ROOT), link))
        for code in re.findall(r"`([^`\n]+)`", t):
            for tok in code.split():
                tok = tok.strip("\"'(),;:").split("::")[0]
                if not tok.startswith(TOPS) or any(c in tok for c in "<>*{}$|"):
                    continue
                if not (ROOT / tok.rstrip("/")).exists():
                    missing.append("%s: %s" % (p.relative_to(ROOT), tok))
    assert not missing, missing


def test_up_options_listed_exist_in_the_parser():
    src = (ROOT / "deploy" / "oneclick.py").read_text()
    t = (ROOT / "skills" / "obench-run" / "references" / "up-options.md").read_text()
    section = t[t.index("## `deploy/up.sh`"):t.index("## `deploy/account-add.sh`")]
    opts = re.findall(r"^\| `(--[a-z-]+)", section, re.M)
    assert len(opts) >= 15
    for o in opts:
        assert '"%s"' % o in src, o
    parser = set(re.findall(r'ap\.add_argument\("(--[a-z-]+)"', src)) - {"--account-profile", "--stacks"} - {
        "--stack", "--hold", "--replace", "--wait-s", "--tree", "--new-stack"} - {  # campaign-add only (its section)
        "--to", "--dry-run", "--parallel", "--status", "--timeout-h", "--poll-s"}        # os-update only (D-343)
    assert parser <= set(opts), parser - set(opts)
    # the options of the other commands are in their own sections
    ca = t[t.index("## `deploy/campaign-add.sh`"):t.index("## `deploy/mc-hub.sh`")]
    assert all(o in ca for o in ("--stack", "--hold", "--replace", "--wait-s", "--spec", "--ttl", "--tree",
                                 "--new-stack", "--keep-free-vcpu"))
    assert "--account-profile" in t[t.index("## `deploy/account-add.sh`"):t.index("## `deploy/start.sh`")]
    assert "--stacks" in t[t.index("## `deploy/start.sh`"):t.index("## `deploy/mc-hub.sh`")]
    ou = t[t.index("## `deploy/os-update.sh`"):t.index("## `deploy/mc-hub.sh`")]
    assert all(o in ou for o in ("--stacks", "--to", "--tree", "--dry-run", "--parallel", "--timeout-h", "--poll-s",
                                 "--status"))
