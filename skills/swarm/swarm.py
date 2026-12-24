#!/usr/bin/env python3
"""Mechanics for orchestrating a plan set across many Claude Code sessions.

/analyze decomposes work into phases and records each phase's `depends_on`. That is a
DAG, so the phases that share no edge can run at the same time, in their own sessions,
in their own tmux windows. This script is the mechanical half of doing that: it reads
the plan index, computes which phases are runnable right now, launches a session per
phase, and records what happened. The judgement half -- reading reports, deciding a
phase failed, resolving a merge conflict, deciding a migration is safe to apply --
belongs to the orchestrator session, which is a model.

TWO LEDGERS, BECAUSE THEY HAVE DIFFERENT LIFETIMES. Half of what an orchestrator knows
is about the work and outlives any machine: which phases exist, what they depend on,
which ones landed and at which commit. The other half is tmux window ids, pane ids and
session names, which mean nothing on a different laptop and would conflict on every
write if two machines committed them. So:

    <repo>/.workflows/orchestration/<slug>/ledger.json   durable, COMMITTED
    <repo>/.workflows/orchestration/<slug>/.runtime.json  local, gitignored

Resume on another machine reads the durable half and rebuilds the runtime half empty.

THE DURABLE LEDGER IS A HINT, NOT AN ORACLE. A machine that dies mid-phase leaves it
saying `running` forever, so `verify` re-derives every phase's real status from the
things that cannot lie -- the commits on the branch and the task's state in todos.md --
and reports where the ledger disagrees. The orchestrator trusts the derivation.

THE WINDOW IS NOT THE RECORD. A phase that finished leaves an idle claude sitting in
its tmux window forever, and a set of twenty leaves a tab bar nobody can read -- so the
next wave's windows arrive somewhere the user has stopped looking. `reap` closes the
finished ones permanently. That is safe only because it is not destructive: the pane's
scrollback -- the whole reason the window was held open after claude exited -- is
written to logs/phase-N.log first, and any phase can be reopened with `spawn --force`
when a bug or a discrepancy needs a session again. Reaping is the coordinator's job and
never the phase's own: a session cannot close the window it is reporting from.

LANDING IS MECHANICAL EXCEPT WHERE IT IS NOT. `land` merges the set into a throwaway
worktree cut from the base, pushes it, and deletes the worktrees and the branch -- but
in four separate steps, because the two things needing a model sit BETWEEN them:
resolving a merge conflict, and applying the production migrations before the push
(production deploys from the base branch, so code arriving ahead of its schema is a
runtime error on the first request). `cleanup` deletes nothing until `merge-base
--is-ancestor` proves the branch is already in the base, so every earlier stop leaves
the branch standing by construction rather than by remembering to.

NEVER FAILS THE CALLER. Most /do runs have no ledger at all, and a task must not break
because a swarm file is absent. Every read prints `{"swarm": false, "reason": ...}` and
exits 0 rather than raising. Only a malformed invocation is an error.

    swarm.py init   --plan PATH [--coordinator NAME]
    swarm.py waves  --slug SLUG
    swarm.py spawn  --slug SLUG --phase N [--dry-run]
    swarm.py reap   --slug SLUG [--phase N] [--include-failed] [--dry-run]
    swarm.py report --slug SLUG --phase N --status done --commit SHA
    swarm.py verify --slug SLUG
    swarm.py status --slug SLUG
    swarm.py land   --slug SLUG --step check|merge|push|cleanup
    swarm.py find   --plan PATH | --task TASKID
    swarm.py track  [--dry-run]
    swarm.py launch --name NAME --prompt TEXT [--cwd DIR] [--permission-mode MODE]
    swarm.py lease  RESOURCE [--wait-max SECONDS] -- CMD...   (lease.py)
    swarm.py lease  --status [RESOURCE] | --front TICKET RESOURCE
    swarm.py selftest
"""

import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lease  # noqa: E402  (beside this file, in the repo copy and the installed one alike)

MAX_NAME = 60                      # session.py's cap; a tab title renders this
ORCH_DIR = ".workflows/orchestration"

# A phase moves pending -> spawned -> running -> done, or stops at failed/blocked.
# `blocked` is the orchestrator's word for "a dependency failed", never a phase's own.
LIVE = ("pending", "spawned", "running")
TERMINAL = ("done", "failed", "blocked")

# What a pane is running when claude is no longer running in it. Anything not on this
# list reads as busy, because the conservative direction when reaping is to keep a
# window: a window kept is noise, a window killed mid-write is lost work.
SHELLS = ("sh", "bash", "zsh", "fish", "dash", "ksh", "ksh93", "tcsh", "csh")


# Ledger timestamps are read by a person in Jakarta, so they are written in WIB rather than
# UTC: a "reported_at" four hours off the wall clock reads as a phase that stalled. A fixed
# offset, not zoneinfo -- WIB has no DST, and this keeps the script free of tzdata.
# The offset stays in the string, so the instant is unambiguous either way.
WIB = timezone(timedelta(hours=7), "WIB")


def now():
    return datetime.now(WIB).isoformat(timespec="seconds")


def slugify(name):
    out = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name).strip()).strip("-.")
    return out[:MAX_NAME] or "swarm"


def soft(reason, **extra):
    """A read that found nothing is a report, never an exception."""
    print(json.dumps(dict({"swarm": False, "reason": reason}, **extra), indent=2))
    return 0


# --------------------------------------------------------------------- git plumbing

def git(*args, cwd=None):
    try:
        out = subprocess.run(("git",) + args, cwd=cwd, capture_output=True,
                             text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def git_run(*args, cwd=None, timeout=180):
    """git() collapses every failure to None. Landing needs to tell them apart.

    A merge that conflicts, a push rejected because `main` moved and a push rejected by
    a protection rule are three different situations with three different next steps,
    and the difference lives in the exit code and stderr. The longer default timeout is
    for the two that talk to the network.
    """
    try:
        out = subprocess.run(("git",) + args, cwd=cwd, capture_output=True,
                             text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"
    return out.returncode, out.stdout.strip(), out.stderr.strip()


def inside(child, parent):
    """Is `child` at or under `parent`? -- the guard against deleting your own cwd."""
    if not child or not parent:
        return False
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


def real_path(p):
    """A path from the plan index, made usable.

    `/analyze` writes the index's **Worktree:** line as `~/.worktrees/<repo>/<slug>`,
    and `init` stores that string verbatim -- so every consumer that treats it as a
    real path saw a directory that has never existed. MEASURED 2026-10-02 on
    `media-parity-compact-pager`: `spawn` refused both phases with "cwd
    ~/.worktrees/... does not exist / the worktree may have been removed" against a
    worktree plainly present on disk, and the message points at the worktree's
    DELETION, so the instinct is to re-cut one that is fine. `land --step cleanup`
    would have handed the same literal to `git worktree remove`.

    Applied at init's write so new ledgers are born absolute, AND at every read, so
    the ledgers already on disk carrying a tilde are repaired without a migration.
    """
    return str(Path(p).expanduser()) if p else p


def main_worktree(start):
    """The repo the ledger lives in -- the MAIN checkout, not the worktree.

    A plan set's worktree is deleted when the set lands, and a ledger inside it would
    go with it. `--git-common-dir` resolves to the main .git for every linked worktree,
    so its parent is the one directory that outlives them all.
    """
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=start)
    if not common:                                   # git < 2.31 has no --path-format
        rel = git("rev-parse", "--git-common-dir", cwd=start)
        if not rel:
            return None
        common = os.path.abspath(os.path.join(start or ".", rel))
    return str(Path(common).parent)


# ------------------------------------------------------------------- the plan index

# | # | Title | Satisfies | Package | Files | Depends on | Difficulty | Plan | TaskID |
# Parsed by HEADER NAME, never by column position: the index template has grown a
# column twice already, and a positional parse would silently read the wrong cell.
def parse_index(text):
    """(meta, phases) from a <SLUG>_PLAN.md, or (meta, []) if it has no phase table."""
    meta = {}
    for key in ("Slug", "Worktree", "Branch", "Phases", "Status", "Coordinator"):
        hit = re.search(rf"^\*\*{key}:\*\*\s*(.+?)\s*$", text, re.M)
        if hit:
            meta[key.lower()] = _ref(hit.group(1))

    rows, header = [], None
    for line in text.splitlines():
        if not line.strip().startswith("|"):
            # A table ended. Forget its header, or the NEXT table inherits it: a plan's
            # Reconciliation Log is also `#`-headed with numeric rows, and was being read
            # as six extra phases whose "title" was a conflict description and whose
            # "plan" cell was empty -- six phantom windows an orchestrator would spawn.
            header = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if header is None:
            # `#` alone is not enough to identify the phase table -- the Reconciliation
            # Log starts with `#` too. Match on the columns only the phase table has.
            lowered = [c.lower() for c in cells]
            if lowered and lowered[0] == "#" and "title" in lowered and "plan" in lowered:
                header = lowered
            continue
        if all(set(c) <= set("-: ") for c in cells):     # the |---|---| separator
            continue
        if not re.fullmatch(r"\d+", cells[0]):           # left the phase table
            continue
        row = dict(zip(header, cells))
        rows.append(row)

    phases = []
    for row in rows:
        phases.append({
            "n": int(row["#"]),
            "title": row.get("title", "").strip("`"),
            "satisfies": _ids(row.get("satisfies", "")),
            "package": row.get("package", "").strip("`"),
            "depends_on": [int(d) for d in re.findall(r"\d+", row.get("depends on", ""))],
            "difficulty": row.get("difficulty", "").upper(),
            "plan": row.get("plan", "").strip("`"),
            "task_id": _cell(row.get("taskid")),
            "card": _cell(row.get("card")),
            "status": "pending", "commit": None, "note": None, "reported_at": None,
        })
    return meta, sorted(phases, key=lambda p: p["n"])


def _ref(value):
    """The one identifier on a metadata line, without its decoration.

    `**Branch:** `feature/x` (base: `main` @ `abc1234`)` names three things and only the
    first is the branch. Splitting on whitespace and stripping backticks afterwards
    leaves a trailing one, so the backticked span is taken whole when there is one.
    """
    value = (value or "").strip()
    quoted = re.match(r"`([^`]+)`", value)
    if quoted:
        return quoted.group(1)
    return value.split()[0].strip("`") if value.split() else ""


def _cell(value):
    """A table cell that means "nothing yet"."""
    value = (value or "").strip().strip("`")
    return None if value in ("", "-", "--", "—", "TBD", "n/a") else value


def _ids(value):
    """The requirement ids in a Satisfies cell: R-level, deduplicated, first-seen order.

    The cell is R-level by contract (`R1, R2`), but EARS criterion ids (`R2.1`) live one
    table up in the same index, and one that strays into the cell must not mint a
    duplicate: `R2.1, R2.2` is still just R2. Unchecked, it was `["R2", "R2"]`.
    """
    return list(dict.fromkeys(re.findall(r"R\d+", value or "")))


# ------------------------------------------------------------------------ the ledger

def orch_dir(repo, slug):
    return Path(repo) / ORCH_DIR / slug


def durable_path(repo, slug):
    return orch_dir(repo, slug) / "ledger.json"


def runtime_path(repo, slug):
    return orch_dir(repo, slug) / ".runtime.json"


@contextmanager
def locked(path):
    """Read-modify-write under flock: phase sessions report concurrently by design."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            handle.seek(0)
            raw = handle.read()
            data = json.loads(raw) if raw.strip() else {}
            yield data
            handle.seek(0)
            handle.truncate()
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def find_repo_and_slug(slug=None, start=None):
    repo = main_worktree(start or os.getcwd())
    if not repo:
        return None, None
    if slug:
        return repo, slug
    return repo, None


def phase_of(ledger, n):
    for phase in ledger.get("phases", []):
        if phase["n"] == n:
            return phase
    return None


# ------------------------------------------------------------------ wave scheduling

def waves(ledger):
    """Phases grouped into the rounds they can run in, from `depends_on` alone.

    Wave 0 is everything with no dependency; wave K is everything whose dependencies
    all sit in waves below K. A cycle -- which reconciliation should have caught -- is
    reported rather than looped on.
    """
    phases = {p["n"]: p for p in ledger.get("phases", [])}
    placed, out = {}, []
    remaining = set(phases)
    while remaining:
        ready = [n for n in sorted(remaining)
                 if all(d in placed for d in phases[n]["depends_on"])]
        if not ready:
            out.append({"wave": len(out), "cycle": sorted(remaining)})
            break
        for n in ready:
            placed[n] = len(out)
        out.append({"wave": len(out), "phases": ready})
        remaining -= set(ready)
    return out


def runnable(ledger):
    """Pending phases whose every dependency is `done` -- what to spawn right now.

    In isolated mode a dependency must also be integrated: the dependent's worktree is cut
    from the integration branch, and a dependency still on its own branch is not in it.
    `integrated` is stamped by `verify`; a ledger it has not stamped counts as integrated.
    """
    phases = {p["n"]: p for p in ledger.get("phases", [])}
    out = []
    for n in sorted(phases):
        phase = phases[n]
        if phase["status"] != "pending":
            continue
        deps = [phases[d] for d in phase["depends_on"] if d in phases]
        if all(d["status"] == "done" and d.get("integrated", True) for d in deps):
            out.append(n)
    return out


def stalled(ledger):
    """Pending phases that can never run because a dependency failed."""
    phases = {p["n"]: p for p in ledger.get("phases", [])}
    dead = {n for n, p in phases.items() if p["status"] in ("failed", "blocked")}
    grew = True
    while grew:
        grew = False
        for n, phase in phases.items():
            if n not in dead and set(phase["depends_on"]) & dead:
                dead.add(n)
                grew = True
    return sorted(n for n in dead if phases[n]["status"] not in ("failed", "blocked"))


# --------------------------------------------------------------------- verification

def resolve(repo, ref):
    """The sha a ref names here, trying the remote-tracking copy before giving up."""
    for candidate in (ref, f"origin/{ref}", f"refs/remotes/origin/{ref}"):
        if not candidate:
            continue
        sha = git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", cwd=repo)
        if sha:
            return candidate, sha
    return None, None


def commit_state(repo, sha, branch, phase_branch=None):
    """Whether a recorded commit actually landed -- or whether this box cannot tell.

    Three outcomes, and the third is the one that matters. A commit missing from the
    object store is not evidence of anything: it was authored on another machine and
    never pushed, or pushed to a branch this clone has not fetched. Calling that
    `pending` would send the orchestrator to re-run a phase that already shipped.

    A fourth, `unintegrated`, exists for isolated mode: the phase committed on its own
    `phase-<N>-<slug>` branch and the integrator has not merged it into the set branch
    yet. That phase is finished; calling it `pending` would respawn it.
    """
    # `cat-file -e` prints NOTHING on success, and git() returns "" for that -- falsy.
    # Testing truthiness reported every commit that DOES exist as unfetched, which made
    # reap refuse to close the window of a phase that had verifiably landed. Compare
    # against None, exactly as the `merge-base --is-ancestor` call below already does.
    if git("cat-file", "-e", f"{sha}^{{commit}}", cwd=repo) is None:
        return "unknown", f"commit {sha[:8]} is not in this clone (unfetched?)"
    name, _ = resolve(repo, branch)
    if not name:
        return "unknown", f"branch {branch} does not resolve here"
    if git("merge-base", "--is-ancestor", sha, name, cwd=repo) is not None:
        return "done", f"commit {sha[:8]} is on {name}"
    own, _ = resolve(repo, phase_branch) if phase_branch else (None, None)
    if own and git("merge-base", "--is-ancestor", sha, own, cwd=repo) is not None:
        return "unintegrated", f"commit {sha[:8]} is on {own}, not yet integrated into {name}"
    return "pending", f"commit {sha[:8]} exists but is not on {name}"


def phase_branch(ledger, n):
    """The branch an isolated-mode phase commits on (analyze-orchestrator step 4)."""
    slug = ledger.get("slug")
    return f"phase-{n}-{slug}" if slug else None


def verify(repo, ledger):
    """Re-derive each phase's status from what cannot lie, and report disagreements.

    The durable ledger is written by whichever machine ran the phase, and a machine
    that died mid-phase left it reading `running` forever. Two things outlive that:
    the commit is on the branch or it is not, and todos.md says complete or it does
    not. Where they disagree with the ledger, the derivation wins.
    """
    branch = ledger.get("branch")
    findings = []
    for phase in ledger.get("phases", []):
        derived, evidence, integrated = "pending", [], True

        sha = phase.get("commit")
        if sha:
            derived, note = commit_state(repo, sha, branch,
                                         phase_branch(ledger, phase["n"]))
            if derived == "unintegrated":
                # Finished, on its own branch. The ledger's word stands; what is missing
                # is integration, which `runnable` and `landable` hold out for.
                integrated, derived = False, "unknown"
            evidence.append(note)

        task = phase.get("task_id")
        if task:
            state = task_state(repo, task)
            if state:
                evidence.append(f"todos.md: {task} {state}")
                if state == "complete" and derived != "done":
                    derived = "done"
                elif state == "in_progress" and derived == "pending":
                    derived = "running"

        # NEVER downgrade a landed phase on missing evidence. "I cannot see the
        # branch" and "the commit is not on the branch" look identical to git, and
        # confusing them on a laptop that has not fetched yet would re-run a phase
        # that already shipped -- duplicating work and conflicting with itself.
        if derived == "unknown":
            derived = phase["status"]
            if integrated:
                evidence.append("kept the ledger's word: no local evidence either way")

        # A `failed` mark is a verdict (the coordinator's, or the verifier's through it),
        # not a claim about git, so git cannot overturn it. Deriving it away un-stalled a
        # failed phase's dependents on the next round. A respawn or a new report clears it.
        if phase["status"] == "failed" and derived != "failed":
            evidence.append(f"kept failed: git alone says {derived}, and a failure is "
                            "cleared by a respawn or a new report, not by verify")
            derived = "failed"

        phase["integrated"] = integrated
        if derived != phase["status"]:
            findings.append({"phase": phase["n"], "ledger": phase["status"],
                             "derived": derived, "evidence": evidence})
        phase["derived"] = derived
        phase["evidence"] = evidence
    return findings


def task_state(repo, task_id):
    """What every todos.md in the repo says about a TaskID, or None if unmentioned."""
    hits = git("grep", "-hn", "--", task_id, "--", "*todos.md", cwd=repo)
    if not hits:
        found = subprocess.run(
            ["grep", "-rhn", "--include=todos.md", task_id, "."],
            cwd=repo, capture_output=True, text=True)
        hits = found.stdout.strip()
    if not hits:
        return None
    text = hits.lower()
    if "[x]" in text or "completed" in text:
        return "complete"
    if "in progress" in text or "in_progress" in text:
        return "in_progress"
    return "open"


# -------------------------------------------------------------------- spawning tmux

CLAUDE_JSON = Path.home() / ".claude.json"


def trust_state(path):
    """Whether Claude Code will open `path` without stopping to ask about it."""
    try:
        config = json.loads(CLAUDE_JSON.read_text())
    except (OSError, ValueError):
        return None, {}
    projects = config.get("projects", {})
    entry = projects.get(str(path), {})
    return bool(entry.get("hasTrustDialogAccepted")), config


def ensure_trusted(cwd, repo, enabled=True):
    """Carry the repo's existing trust across to a worktree of that repo.

    MEASURED, and it is the failure that makes an unattended swarm impossible without
    a fix: a session spawned into a path Claude Code has not seen stops on the folder
    trust prompt before it boots. It never registers as a peer, so the coordinator
    waits on a session that is not running -- and every worktree /analyze cuts is a
    new path, so this fires on the normal case rather than an edge one.

    Trust is PROPAGATED, never invented. The only thing that authorises marking the
    worktree trusted is that the user already trusted the repository it was cut from;
    the code is the same code. If the repo itself is not trusted, this refuses and the
    caller tells the user to open it once by hand.
    """
    cwd, repo = str(Path(cwd).resolve()), str(Path(repo).resolve())
    trusted, config = trust_state(cwd)
    if trusted:
        return {"trusted": True, "action": "already trusted"}
    if trusted is None:
        return {"trusted": None, "action": "no ~/.claude.json to read"}
    if not enabled:
        return {"trusted": False, "action": "left alone (--no-trust)"}
    if cwd != repo and not trust_state(repo)[0]:
        return {"trusted": False, "action": "refused",
                "reason": f"{repo} is not trusted either -- open it once by hand first"}

    config.setdefault("projects", {}).setdefault(cwd, {})["hasTrustDialogAccepted"] = True
    # Atomic replace into the same directory: this file is live, and a partial write
    # would take out every session on the machine, not just this swarm.
    tmp = CLAUDE_JSON.with_suffix(".json.swarm-tmp")
    try:
        tmp.write_text(json.dumps(config, indent=2))
        os.replace(tmp, CLAUDE_JSON)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        return {"trusted": False, "action": "failed", "reason": str(exc)}
    return {"trusted": True, "action": "propagated from " + repo}


def tmux(*args):
    if not os.environ.get("TMUX"):
        return None
    try:
        out = subprocess.run(("tmux",) + args, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def child_name(prefix, slug, n):
    """The address a phase session answers on -- known BEFORE it boots.

    `claude -n` sets the session name at launch, so the orchestrator does not race the
    child's own rename to learn where to send it a message. The slug is truncated
    rather than the phase number: `impl-a-very-long-slug-p2` losing its `-p2` would
    give two phases the same address.
    """
    tail = f"-p{n}"
    head = f"{prefix}-{slugify(slug)}"
    return head[:MAX_NAME - len(tail)] + tail


THREAD_CAPS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
               "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS")


def thread_cap_env(environ=None):
    """`-e VAR=value` pairs capping native thread pools in a spawned session.

    MEASURED 2026-10-04 on seer trade-rules-dev-search: five phases of one wave each ran
    the full pytest suite at once. numpy/scipy/scikit-learn sized their pools to the 24
    cores, so every pytest held 58 threads, load sat near 60 for hours, and a suite that
    takes 2 min alone took 7-8.5 h -- and a wall-time test then failed in every phase.
    Capped at 1, four concurrent suites finished in 2:40 each. A wave IS concurrent
    suites, so the cap belongs on every child rather than in each repo's test setup.

    The coordinator's own value is forwarded when it has one: tmux hands a new window
    the SERVER's environment, not this process's, so an explicit setting would otherwise
    be lost on the way to the child.
    """
    env = os.environ if environ is None else environ
    out = []
    for var in THREAD_CAPS:
        out += ["-e", f"{var}={env.get(var) or '1'}"]
    return out


IDENTITY = ("SWARM_SLUG", "SWARM_PHASE", "SWARM_COORDINATOR", "SWARM_KIND", "SWARM_MODE")

# A GATED member of a set: a session that stops once, on purpose, for a person -- /brainstorm
# posts a proposal and implements only on a go-ahead. The swarm-deck mod reads SWARM_KIND and
# gives such a session the states a phase must never have (see GATE_STATES). A `tokenmax`
# member is a /token-maxxing worker: on the deck the same way, but it never waits for anyone.
# The mod treats any other word as a phase, so a typo here cannot make a phase ask.
#
# What a member says about itself with `swarm.py gate <state>`, by kind. The mod reads the
# state off the command line; this is the one place the words are defined.
GATE_STATES = {
    "brainstorm": {
        "proposal": "the proposal is posted; this session waits for the go-ahead",
        "implementing": "the go-ahead came; this session is unattended again until it stops",
        "closed": "landed, or closed as won't-fix; the deck stops asking for anyone",
    },
    "tokenmax": {
        "reported": "the work is committed and reported; the session that launched this lands it",
        "failed": "this worker could not finish; its report and its window say why",
    },
}
GATED_KINDS = tuple(GATE_STATES)


def identity_env(slug, phase, coordinator=None, kind=None, mode=None):
    """`-e VAR=value` pairs telling a child which phase of which set it is.

    The swarm-deck mod reads these to arm its no-ask guard. It needs an answer BEFORE
    the first prompt, in a session that may later cd anywhere, so the identity travels
    in the environment rather than being re-derived from the cwd: `find` keys on a plan
    path or a TaskID, and a child that has wandered out of its worktree would come back
    "no swarm owns that" -- which disarms the guard in exactly the session that needs it.

    Both halves or neither: the mod treats a slug without a phase as a shape change
    upstream and stays dormant rather than guessing, so emitting a partial pair here
    would silently disable the guard instead of failing loudly.
    """
    if not slug or phase is None:
        return []
    out = ["-e", f"SWARM_SLUG={slug}", "-e", f"SWARM_PHASE={phase}"]
    if coordinator:
        out += ["-e", f"SWARM_COORDINATOR={coordinator}"]
    # Only a kind this file knows: the mod would read anything else as a phase anyway, and
    # an env var that means nothing is one more thing to wonder about in a failing session.
    if kind in GATED_KINDS:
        out += ["-e", f"SWARM_KIND={kind}"]
    # The deck reopens a closed session with `claude --resume`, which does not restore the
    # permission mode, and no mods API names it: said here, or the reopened session has another.
    if mode:
        out += ["-e", f"SWARM_MODE={mode}"]
    return out


PARENT_SESSION_VAR = "CC_PARENT_SESSION"


def parent_env(environ=None):
    """`-e CC_PARENT_SESSION=<id>`: the spawning session's own Claude Code session id.

    mcp-notes draws a graph of which session started which. A child cannot work out its
    parent afterwards: names are reused (see `init`), and a transcript only says that
    *something* ran `swarm.py spawn --name X`. So the parent's id goes into the child's
    environment at launch, where the child's SessionStart hook reads it and records an
    exact link instead of a guessed one.

    It comes from this process's environment (`CLAUDE_CODE_SESSION_ID`, which Claude Code
    sets for every Bash call). tmux gives a new window the SERVER's environment, not this
    process's, so without the `-e` the id would never reach the child. When it is unset or
    blank (swarm.py run by hand outside Claude Code) nothing is emitted. A blank value would
    send the child a parent link to nobody.
    """
    env = os.environ if environ is None else environ
    sid = (env.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    if not sid:
        return []
    return ["-e", f"{PARENT_SESSION_VAR}={sid}"]


# ------------------------------------------------------------------ quota economy

# Written by swarm-deck's hooks/register.js on a 15s clock and on every prompt.submit:
# { seven_day, threshold, economy, resetsAt, at (epoch ms) }. Economy mode is that mod's
# decision; this only reads it. Missing, unreadable or stale means the normal rules.
QUOTA_FILE = Path.home() / ".claude" / "swarm-deck" / "quota.json"
QUOTA_FRESH_MS = 30 * 60 * 1000
ECONOMY_MODEL = "sonnet"
HEAVY_MODEL = re.compile(r"opus|fable", re.I)


def read_quota(path=None, now_ms=None):
    """The mod's latest reading, or None when it is missing, unreadable or over 30 min old."""
    try:
        data = json.loads(Path(path or QUOTA_FILE).read_text())
    except (OSError, ValueError):
        return None
    at = data.get("at") if isinstance(data, dict) else None
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    if now_ms is None:
        now_ms = datetime.now(timezone.utc).timestamp() * 1000
    return data if 0 <= now_ms - at < QUOTA_FRESH_MS else None


def resolve_model(requested, force_model=False, path=None, now_ms=None):
    """(model, label, refusal) for a spawn or launch.

    model is what --model is given; label is what the JSON reports. In economy mode an
    unnamed spawn is Sonnet, and a named Opus or Fable is refused (a soft error, unless
    force_model). An explicit haiku or sonnet passes through. Outside economy mode the
    requested value passes through, None included.
    """
    quota = read_quota(path, now_ms)
    if not quota or quota.get("economy") is not True:
        return requested, requested, None
    pct = quota.get("seven_day")
    if requested is None:
        return ECONOMY_MODEL, f"{ECONOMY_MODEL} (quota economy {pct}%)", None
    if HEAVY_MODEL.search(requested) and not force_model:
        return None, None, (f"{requested} is refused in economy mode: weekly quota is "
                            f"{pct}% used")
    return requested, requested, None


# A child gets a systemd scope of its own. tmux moves a new window's SHELL out of the scope the tmux
# server is in, but the shell has started claude by then, and claude stays behind: measured on
# 2026-12-24, 6 windows of 6 had their program in /init.scope beside the tmux server. That day the
# kernel ended one process there for memory (a worker's test browser), systemd's OOMPolicy=stop then
# ended the whole scope, and ten sessions were gone with tmux itself. OOMPolicy=continue: a process of
# a child that is ended for memory does not take the child with it. No systemd user manager: as before.
OWN_SCOPE = ("in_scope() { \"$@\"; }; "
             "systemd-run --user --scope --quiet true 2>/dev/null && in_scope() { "
             "systemd-run --user --scope --quiet --collect -p OOMPolicy=continue -- \"$@\"; }; ")


def spawn_argv(name, cwd, prompt, permission_mode=None, model=None, keep_open=True,
               environ=None, slug=None, phase=None, coordinator=None, kind=None):
    inner = ["claude", "-n", name]
    if permission_mode:
        inner += ["--permission-mode", permission_mode]
    if model:
        inner += ["--model", model]
    inner.append(prompt)
    command = OWN_SCOPE + "in_scope " + " ".join(shlex.quote(a) for a in inner)
    if keep_open:
        # Without this the window closes the instant claude exits and the scrollback
        # -- which is the only record of a phase that failed -- goes with it.
        command += "; exec ${SHELL:-/bin/sh}"
    return (["tmux", "new-window", "-d", "-n", name, "-c", cwd]
            + thread_cap_env(environ)
            + identity_env(slug, phase, coordinator, kind, permission_mode)
            + parent_env(environ)
            + ["-P", "-F", "#{window_id} #{pane_id}", command])


# -------------------------------------------------------------------- reaping tmux

def logs_dir(repo, slug):
    """Where a reaped window's scrollback goes. Local, like .runtime.json."""
    return orch_dir(repo, slug) / "logs"


def window_facts(window):
    """What tmux says about a window id right now, or None if it is gone.

    A WINDOW ID IS NOT AN IDENTITY EITHER, for the same reason a session name is not.
    `@7` is unique for the life of one tmux server, but a server that was restarted
    hands `@7` to somebody else's window -- and killing that is destroying a stranger's
    work, not tidying up. So every reap re-reads the window's name and refuses when it
    no longer matches the name we spawned it under.
    """
    out = tmux("display-message", "-p", "-t", window,
               "#{window_id}\t#{window_name}\t#{pane_current_command}\t#{pane_id}")
    if not out:
        return None
    cells = (out.splitlines()[0] + "\t\t\t").split("\t")
    return {"window": cells[0], "name": cells[1], "command": cells[2], "pane": cells[3]}


def windows_named(name):
    """Every tmux window across every session carrying this exact window name.

    WHY THIS EXISTS, measured 2026-10-20. `launch` returns as soon as the session is
    spawned and trusted; tmux registers the window a beat LATER. A caller that runs
    `tmux list-windows` in the same breath sees nothing, concludes the launch failed and
    launches again. Two Claude sessions then run the same plan in the same repo, create
    duplicate tasks against one todos.md and race on the same files -- and because each
    is a full agent session, the waste is two complete model budgets, not two shell
    commands. That happened on the fold-selector plan set and the owner caught it, not
    the tooling.

    So the guard lives HERE, at the one place that can actually refuse, rather than in
    prose somebody has to remember. An empty answer means "no window by that name right
    now" and is never proof a launch failed -- only the launch's own return value is.
    """
    out = tmux("list-windows", "-a", "-F", "#{window_id}\t#{window_name}\t#{pane_current_command}")
    if not out:
        return []
    hits = []
    for line in out.splitlines():
        cells = (line + "\t\t").split("\t")
        if cells[1] == name:
            hits.append({"window": cells[0], "name": cells[1], "command": cells[2]})
    return hits


def current_window():
    """This session's own window -- the one thing reap must never close.

    MUST be resolved against our own pane. Bare `display-message -p` answers for the
    client's ACTIVE window, not the window the calling process lives in -- so a
    coordinator whose own window is in the background learns some OTHER window's id.
    MEASURED on nina-character-tuning: the orchestrator sat in @107 while a phase
    window it had just spawned held focus, and reap declined to close that phase as
    "this session's own window". It fails safe -- it refuses rather than kills -- but
    the finished windows then never close, which is the entire job of iron rule 3, and
    the tab bar fills with idle sessions exactly as the rule warns.

    $TMUX_PANE is set by tmux in every pane and is the only self-reference that does
    not depend on which window happens to have focus.
    """
    pane = os.environ.get("TMUX_PANE")
    if pane:
        return tmux("display-message", "-p", "-t", pane, "#{window_id}")
    return tmux("display-message", "-p", "#{window_id}")


def capture(pane, dest):
    """Save a pane's whole scrollback before the window holding it goes away.

    This is what makes closing a window a tidy-up rather than a deletion. `spawn` keeps
    the pane alive after claude exits precisely so a failed phase's output survives;
    reap moves that output somewhere it survives even better -- a file that is still
    there tomorrow, and greppable across the whole set.
    """
    text = tmux("capture-pane", "-p", "-J", "-S", "-", "-E", "-", "-t", pane)
    if text is None:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text + "\n")
    return len(text.splitlines())


def reap_verdict(phase, entry, repo, ledger, include_failed=False, force=False):
    """May this phase's window be closed, and if not, what would have to change.

    The gate is the ledger's status backed by git, NOT what the pane looks like. A
    claude that has finished its phase does not exit -- it sits at an idle prompt --
    so "the pane is running claude" says nothing about whether the work is over. What
    does say so is a commit that is an ancestor of the branch.
    """
    if not entry:
        return False, "no window recorded on this machine"
    if entry.get("reaped_at"):
        return False, f"already reaped at {entry['reaped_at']}"
    machine = entry.get("machine")
    if machine and machine != os.uname().nodename:
        return False, f"spawned on {machine} -- that machine closes its own windows"
    status = phase.get("status")
    if force:
        return True, "forced"
    if status in LIVE:
        return False, (f"status is {status} -- still working; only --force closes a "
                       "window whose session may still be writing")
    if status != "done" and not include_failed:
        return False, (f"status is {status} -- kept on screen so the failure can be "
                       "read; --include-failed closes it (the log is saved either way)")
    sha, branch = phase.get("commit"), ledger.get("branch")
    if status == "done" and sha and branch:
        state, note = commit_state(repo, sha, branch, phase_branch(ledger, phase["n"]))
        if state not in ("done", "unintegrated"):     # on its own branch is finished too
            return False, f"reports done but {note} -- verify before closing its window"
    return True, f"{status}, verified"


def forget(repo, slug, n, entry, log=None, lines=None, how="closed"):
    """Move a session from `sessions` to `reaped` in the runtime ledger.

    Kept rather than deleted: "phase 3's window was closed at 02:14 and its scrollback
    is in logs/phase-3.log" is the answer to the only question anyone asks about a
    window that is no longer there.
    """
    record = dict(entry or {})
    record.update({"phase": n, "reaped_at": now(), "how": how})
    if log:
        record["log"] = log
    if lines is not None:
        record["lines"] = lines
    with locked(runtime_path(repo, slug)) as data:
        data.setdefault("sessions", {}).pop(str(n), None)
        data.setdefault("reaped", {})[str(n)] = record
    return record


def reapable(repo, ledger, runtime, **kwargs):
    """The phases whose windows could be closed right now -- for `status` to show."""
    sessions = runtime.get("sessions", {})
    return [p["n"] for p in ledger.get("phases", [])
            if reap_verdict(p, sessions.get(str(p["n"])), repo, ledger, **kwargs)[0]]



# ------------------------------------------------------------------------- commands

def cmd_init(args):
    plan = Path(args.plan).expanduser().resolve()
    if not plan.is_file():
        return soft(f"no plan index at {plan}")
    meta, phases = parse_index(plan.read_text())
    if not phases:
        return soft(f"{plan.name} has no phase table", plan=str(plan))

    slug = args.slug or meta.get("slug") or slugify(plan.stem.replace("_PLAN", ""))
    repo = main_worktree(str(plan.parent)) or str(plan.parent)
    directory = orch_dir(repo, slug)
    directory.mkdir(parents=True, exist_ok=True)

    with locked(durable_path(repo, slug)) as data:
        existing = {p["n"]: p for p in data.get("phases", [])}
        for phase in phases:                       # re-init keeps recorded outcomes
            was = existing.get(phase["n"])
            if was:
                for key in ("status", "commit", "note", "reported_at", "task_id"):
                    if was.get(key):
                        phase[key] = was[key]
        data.update({
            "slug": slug,
            "plan": str(plan),
            "branch": meta.get("branch") or None,
            "worktree": real_path(meta.get("worktree")) or None,
            "coordinator": args.coordinator or data.get("coordinator")
                           or meta.get("coordinator"),
            # A NAME IS NOT AN IDENTITY. Session names are mutable and reused: MEASURED
            # here, a session listed as `agentic-golang-30` renamed itself to
            # `analyze-carry-similarity-branch` a minute later when /analyze ran in it,
            # and a message addressed to the old name still arrived -- at a session now
            # doing unrelated work. If `init` runs in the coordinator, its session id is
            # recorded too, so a child can tell "my coordinator" from "whoever holds
            # that name now" before sending a report to a stranger.
            "coordinator_session_id": (args.coordinator_session_id
                                       or data.get("coordinator_session_id")
                                       or os.environ.get("CLAUDE_CODE_SESSION_ID")),
            "repo": repo,
            "created": data.get("created") or now(),
            "updated": now(),
            "phases": phases,
        })
        out = dict(data)

    runtime_path(repo, slug).write_text(json.dumps(
        {"slug": slug, "machine": os.uname().nodename, "sessions": {}}, indent=2) + "\n")
    # Both of these are local by nature: one is tmux ids that mean nothing on another
    # laptop, the other is megabytes of raw terminal output. Repaired rather than only
    # created, so a set initialised before `reap` existed still ignores its logs.
    ignore = directory / ".gitignore"
    have = ignore.read_text().splitlines() if ignore.exists() else []
    missing = [line for line in (".runtime.json", "logs/") if line not in have]
    if missing:
        ignore.write_text("\n".join([l for l in have if l.strip()] + missing) + "\n")
    print(json.dumps({"swarm": True, "ledger": str(durable_path(repo, slug)),
                      "slug": slug, "phases": len(phases),
                      "waves": waves(out)}, indent=2))
    return 0


def cmd_waves(args):
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    ledger = load(durable_path(repo, slug))
    if not ledger:
        return soft(f"no ledger for {slug}", repo=repo)
    print(json.dumps({"swarm": True, "slug": slug, "waves": waves(ledger),
                      "runnable_now": runnable(ledger), "stalled": stalled(ledger),
                      "coordinator": ledger.get("coordinator")}, indent=2))
    return 0


def spawn_plan(ledger, repo, slug, cwd):
    """The plan index a child should be handed, or None if no candidate exists.

    `ledger["plan"]` is whatever path `init` was given, resolved on the machine that ran
    it -- and that copy is not guaranteed to survive. MEASURED on strategy-a-backtest:
    `init` ran from the worktree on a copy under the worktree's
    `.workflows/orchestration/`, the set was then moved to the main checkout where the
    ledger lives, and every child was spawned with `/implement -f <path that no longer
    existed>`. A ledger resumed on another machine carries the other machine's absolute
    path the same way. So the recorded path is a first guess, checked, then the index
    `/analyze` leaves in the worktree the child runs in, then the durable copy next to
    the ledger. A child is never handed a path nobody looked at.

    The worktree guess is THREE paths, not one: since 2026-11-04 `/analyze` files the
    index under `.workflows/plan/`; from 2026-10-09 it used `docs/plans/` in a repo with
    a `docs/` tree and the worktree root otherwise. All three are tried, newest layout
    first, because a worktree can still hold an older set's index -- and a ledger
    written before either date records the old path in `ledger["plan"]` anyway.
    Checking each costs one `is_file` and spares the failure this function exists to
    prevent.
    """
    candidates = [ledger.get("plan")]
    name = index_name_for(slug)
    if name:
        candidates.append(str(Path(cwd) / ".workflows" / "plan" / name))
        candidates.append(str(Path(cwd) / "docs" / "plans" / name))
        candidates.append(str(Path(cwd) / name))
    candidates.append(str(orch_dir(repo, slug) / "PLAN.md"))
    for candidate in candidates:
        if candidate and Path(candidate).expanduser().is_file():
            return str(Path(candidate).expanduser())
    return None


def cmd_spawn(args):
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    ledger = load(durable_path(repo, slug))
    phase = phase_of(ledger, args.phase)
    if not phase:
        return soft(f"{slug} has no phase {args.phase}")
    if phase["status"] != "pending" and not args.force:
        return soft(f"phase {args.phase} is {phase['status']}, not pending",
                    hint="pass --force to relaunch it anyway")

    name = child_name(args.prefix, slug, args.phase)
    cwd = args.cwd or real_path(ledger.get("worktree")) or repo
    if not Path(cwd).is_dir():
        return soft(f"cwd {cwd} does not exist", hint="the worktree may have been removed")
    if args.prompt:
        prompt = args.prompt
    else:
        plan = spawn_plan(ledger, repo, slug, cwd)
        if not plan:
            return soft(f"no plan index found for {slug}", recorded=ledger.get("plan"),
                        hint="re-run init with --plan pointing at the set's PLAN.md")
        prompt = f"/implement -f {plan} --phase {args.phase}"
    model, label, refusal = resolve_model(args.model, getattr(args, "force_model", False))
    if refusal:
        return soft(refusal, hint="pass --model sonnet, or --force-model to run it anyway")
    argv = spawn_argv(name, cwd, prompt, args.permission_mode, model,
                      slug=slug, phase=args.phase,
                      coordinator=ledger.get("coordinator"))
    trust = ensure_trusted(cwd, ledger.get("repo") or repo, enabled=not args.no_trust)

    if args.dry_run:
        print(json.dumps({"swarm": True, "dry_run": True, "name": name, "cwd": cwd,
                          "model": label, "prompt": prompt, "trust": trust, "argv": argv},
                         indent=2))
        return 0
    if trust.get("action") == "refused":
        return soft("would hang on the folder trust prompt", trust=trust,
                    hint=f"open it once by hand: cd {cwd} && claude")
    if not os.environ.get("TMUX"):
        return soft("not inside tmux -- cannot open a window",
                    hint=f"run this by hand in a new terminal: cd {cwd} && "
                         f"claude -n {name} {shlex.quote(prompt)}")
    handle = tmux(*argv[1:])
    if handle is None:
        return soft("tmux new-window failed", argv=argv)
    window, _, pane = handle.partition(" ")

    # The phase was checked before the window opened, but `locked` re-reads the ledger
    # from disk -- and a concurrent `init` re-reading a plan index whose phase table
    # changed can leave a number that no longer exists. The window is already running
    # by now, so a missing row is reported rather than raised: `verify` derives this
    # phase from git either way, which is the whole reason it exists.
    recorded = False
    with locked(durable_path(repo, slug)) as data:
        target = phase_of(data, args.phase)
        if target:
            target["status"] = "spawned"
            data["updated"] = now()
            recorded = True
    with locked(runtime_path(repo, slug)) as data:
        data.setdefault("sessions", {})[str(args.phase)] = {
            "name": name, "window": window, "pane": pane.strip(),
            "cwd": cwd, "spawned_at": now(), "machine": os.uname().nodename,
            "permission_mode": args.permission_mode}
    out = {"swarm": True, "spawned": args.phase, "name": name, "window": window,
           "pane": pane.strip(), "cwd": cwd, "model": label, "trust": trust,
           "prompt": prompt, "recorded_in_ledger": recorded}
    if not recorded:
        out["ledger_note"] = (f"phase {args.phase} was not in the ledger by the time "
                              "the window opened -- the session IS running; recover it "
                              "with init then verify --apply")
    if not args.permission_mode:
        # MEASURED: a child on a different permission mode than the coordinator has its
        # reports "held for approval" -- the coordinator never sees them until a human
        # clicks, which is the one thing an unattended swarm cannot survive. Silent, so
        # it is worth saying out loud every time.
        out["warning"] = ("no --permission-mode given: if this child's mode differs "
                          "from the coordinator's, its reports are held for the user "
                          "to approve and the swarm stalls silently")
    print(json.dumps(out, indent=2))
    return 0


def cmd_reap(args):
    """Close the tmux windows of phases that are over, keeping their scrollback.

    Tidiness is not cosmetic when the windows are how a human watches the swarm: a wave
    of eight leaves eight idle sessions, and the next wave's windows arrive at the far
    end of a tab bar nobody is reading any more. Closing a finished phase's window is
    PERMANENT and meant to be -- a phase that needs looking at again gets a fresh
    session from `spawn --force`, which is cheap, rather than a stale one kept alive on
    the chance it might be, which is not.

    Three refusals are worth knowing about, because each is a real way to destroy work:
    a phase still running, a window whose id now belongs to someone else, and this
    session's own window.
    """
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    ledger = load(durable_path(repo, slug))
    if not ledger:
        return soft(f"no ledger for {slug}", repo=repo)
    if not os.environ.get("TMUX"):
        return soft("not inside tmux -- no windows to reap from here", slug=slug)

    runtime = load(runtime_path(repo, slug))
    sessions = runtime.get("sessions", {})
    wanted = args.phase or [p["n"] for p in ledger.get("phases", [])]
    here = current_window()

    reaped, kept = [], []
    for n in wanted:
        phase = phase_of(ledger, n)
        if not phase:
            kept.append({"phase": n, "reason": f"{slug} has no phase {n}"})
            continue
        entry = sessions.get(str(n)) or {}
        ok, why = reap_verdict(phase, entry or None, repo, ledger,
                               include_failed=args.include_failed, force=args.force)
        if not ok:
            kept.append({"phase": n, "window": entry.get("window"), "reason": why})
            continue

        window, name = entry.get("window"), entry.get("name")
        facts = window_facts(window) if window else None
        if facts is None:
            # Already gone -- closed by hand, or the tmux server was restarted. There
            # is nothing to kill; stop tracking it so `status` stops implying a window.
            reaped.append(forget(repo, slug, n, entry, how="window was already gone"))
            continue
        if name and facts["name"] != name:
            kept.append({"phase": n, "window": window,
                         "reason": f"{window} is now {facts['name']!r}, not {name!r} -- "
                                   "another window took that id; refusing to kill it"})
            continue
        if here and facts["window"] == here:
            kept.append({"phase": n, "window": window,
                         "reason": "that is this session's own window"})
            continue

        dest = logs_dir(repo, slug) / f"phase-{n}.log"
        if args.dry_run:
            kept.append({"phase": n, "window": window, "name": name, "reason": "dry run",
                         "would": f"capture {facts['pane']} to {dest}, then kill {window}",
                         "verdict": why, "pane_running": facts["command"]})
            continue
        lines = None if args.no_log else capture(entry.get("pane") or facts["pane"], dest)
        if tmux("kill-window", "-t", window) is None and window_facts(window):
            kept.append({"phase": n, "window": window, "reason": "kill-window failed",
                         "log": str(dest) if lines is not None else None})
            continue
        reaped.append(forget(repo, slug, n, entry, lines=lines,
                             log=str(dest) if lines is not None else None,
                             how=f"closed ({why})"))

    still_open = sorted(int(k) for k in load(runtime_path(repo, slug))
                        .get("sessions", {}) if k.isdigit())
    print(json.dumps({"swarm": True, "slug": slug, "dry_run": bool(args.dry_run),
                      "reaped": reaped, "kept": kept, "windows_still_open": still_open,
                      "logs": str(logs_dir(repo, slug))}, indent=2))
    return 0


def cmd_report(args):
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    path = durable_path(repo, slug)
    if not path.exists():
        return soft(f"no ledger for {slug}", hint="this task is not part of a swarm")
    with locked(path) as data:
        phase = phase_of(data, args.phase)
        if not phase:
            return soft(f"{slug} has no phase {args.phase}")
        phase["status"] = args.status
        phase["reported_at"] = now()
        if args.commit:
            phase["commit"] = args.commit
        if args.note:
            phase["note"] = args.note
        if args.task:
            phase["task_id"] = args.task
        data["updated"] = now()
        coordinator = data.get("coordinator")
        snapshot = dict(phase)
    print(json.dumps({"swarm": True, "recorded": snapshot,
                      "coordinator": coordinator,
                      "next": "this IS the report: the coordinator's `swarm.py watch` and the "
                              "swarm-deck wake detect it. SendMessage the coordinator too if "
                              "this session has the tool; never ask the user to relay it"},
                     indent=2))
    return 0


def cmd_verify(args):
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    path = durable_path(repo, slug)
    ledger = load(path)
    if not ledger:
        return soft(f"no ledger for {slug}", repo=repo)
    findings = verify(repo, ledger)
    # A phase that is running derives to `pending` -- no commit yet, task still open --
    # and writing that back made `runnable_now` list phases that were mid-run.
    # MEASURED 2026-11-11 on ears-acceptance-criteria: after one `verify --apply`, phases
    # 3 and 4 read `pending` while their windows were working, one `spawn` away from a
    # duplicate session. A live window is evidence too; only a phase with none is reset.
    live = live_windows(load(runtime_path(repo, slug)))
    findings = [f for f in findings
                if not (f["derived"] == "pending" and f["ledger"] in ("spawned", "running")
                        and str(f["phase"]) in live)]
    if args.apply and findings:
        with locked(path) as data:
            # Re-looked-up under the lock, not carried in from the findings: `verify`
            # read an unlocked copy, and a phase session reporting concurrently may
            # have rewritten the table since. A row that is gone is left alone.
            for finding in findings:
                target = phase_of(data, finding["phase"])
                if target:
                    target["status"] = finding["derived"]
            data["updated"] = now()
            data["verified_at"] = now()
        ledger = load(path)
        verify(repo, ledger)            # re-stamp `integrated`, which runnable reads
    print(json.dumps({"swarm": True, "slug": slug, "disagreements": findings,
                      "applied": bool(args.apply and findings),
                      "runnable_now": runnable(ledger), "stalled": stalled(ledger),
                      "phases": [{k: p.get(k) for k in
                                  ("n", "title", "status", "derived", "integrated",
                                   "commit", "task_id")}
                                 for p in ledger.get("phases", [])]}, indent=2))
    return 0


def cmd_status(args):
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    ledger = load(durable_path(repo, slug))
    if not ledger:
        return soft(f"no ledger for {slug}", repo=repo)
    runtime = load(runtime_path(repo, slug))
    sessions, gone = runtime.get("sessions", {}), runtime.get("reaped", {})
    rows = []
    for phase in ledger.get("phases", []):
        live = sessions.get(str(phase["n"]), {})
        past = gone.get(str(phase["n"]), {})
        rows.append({"n": phase["n"], "title": phase["title"],
                     "status": phase["status"], "depends_on": phase["depends_on"],
                     "task_id": phase.get("task_id"), "commit": phase.get("commit"),
                     "session": live.get("name") or past.get("name"),
                     "window": live.get("window") if live else None,
                     "machine": (live or past).get("machine"),
                     "reaped_at": past.get("reaped_at") or None,
                     "log": past.get("log")})
    done = sum(1 for p in ledger.get("phases", []) if p["status"] == "done")
    print(json.dumps({"swarm": True, "slug": slug,
                      "coordinator": ledger.get("coordinator"),
                      "branch": ledger.get("branch"),
                      "worktree": real_path(ledger.get("worktree")),
                      "progress": f"{done}/{len(ledger.get('phases', []))}",
                      "runnable_now": runnable(ledger), "stalled": stalled(ledger),
                      "this_machine": runtime.get("machine"),
                      "windows_open": sorted(int(k) for k in sessions if k.isdigit()),
                      "reapable_now": reapable(repo, ledger, runtime),
                      "phases": rows}, indent=2))
    return 0


# ------------------------------------------------------------------------- watching

# Claude Code wraps every Bash tool call in `<shell> -c source <snapshot> ... eval '<cmd>'`.
# The snapshot path is the one mark no other child of a claude process carries -- MCP
# servers, LSPs and hooks all run without it -- so it is what tells a tool call apart.
SHELL_MARK = "/.claude/shell-snapshots/"
DEFAULT_MAX_SHELL = "5m"


def parse_duration(text):
    """`5m`, `90s`, `1h`, `300` (seconds) -> seconds, or None when it does not parse."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(s|m|h)?\s*", str(text or ""))
    if not m:
        return None
    seconds = float(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2) or "s"]
    return seconds if seconds > 0 else None


def shell_command(cmdline):
    """The command a Bash tool call runs, without the wrapper Claude Code puts round it."""
    m = re.search(r"\beval (.*?) && pwd -P >\| ", cmdline, re.S)
    if not m:
        return cmdline
    try:
        words = shlex.split(m.group(1))
    except ValueError:
        return m.group(1)
    return words[0] if len(words) == 1 else " ".join(words)


def process_table():
    """pid -> (ppid, elapsed seconds, full command line), from one `ps`."""
    out = subprocess.run(["ps", "-eo", "pid=,ppid=,etimes=,args=", "-ww"],
                         capture_output=True, text=True).stdout
    table = {}
    for line in out.splitlines():
        cells = line.split(None, 3)
        if len(cells) == 4 and cells[0].isdigit():
            table[int(cells[0])] = (int(cells[1]), int(cells[2]), cells[3])
    return table


def process_cpu():
    """pid -> cumulative CPU seconds, from one `ps`. Separate from process_table so the
    shapes every caller unpacks stay as they were."""
    out = subprocess.run(["ps", "-eo", "pid=,times="], capture_output=True, text=True).stdout
    cpu = {}
    for line in out.splitlines():
        cells = line.split()
        if len(cells) == 2 and cells[0].isdigit() and cells[1].isdigit():
            cpu[int(cells[0])] = int(cells[1])
    return cpu


def descendants(pid, table):
    """Every pid below pid in the process table, pid excluded."""
    kids = {}
    for p, (ppid, _, _) in table.items():
        kids.setdefault(ppid, []).append(p)
    found, todo = [], list(kids.get(pid, []))
    while todo:
        p = todo.pop()
        found.append(p)
        todo.extend(kids.get(p, []))
    return found


# A polling loop forks one of these every few seconds. They are the loop waiting, not work:
# counting them as new processes would label a shell that can never finish "progressing".
POLLERS = re.compile(r"^(?:\S*/)?(?:sleep|pgrep|pidof|grep|ps|test|\[)(?:\s|$)")
# CPU seconds a shell's tree must gain to count as progress. A zsh loop running pgrep every
# few seconds gains a fraction of a second over minutes; a test runner gains that per file.
CPU_PROGRESS = 2


def tree_sample(pid, table, cpu):
    """(cpu seconds of the shell's whole tree, its descendant pids that are not pollers)."""
    tree = [pid] + descendants(pid, table)
    work = [p for p in tree[1:] if not POLLERS.match(table[p][2])]
    return sum(cpu.get(p, 0) for p in tree), sorted(work)


def carry_progress(prev, cur, now):
    """Stamp each shell with when it last showed progress. Pure.

    Progress is CPU spent anywhere in the shell's tree, or a process in it that was not
    there last time (a test runner forking a worker per file). A shell with neither for
    long enough is the one worth reading; one with either is slow, not stuck. MEASURED
    2026-11-11 on session-fork-awareness: two phases' test:int ran 15m+ while every line
    the watch printed said only "running 10m", and the owner had to ask whether it was a
    deadlock. It was disk contention -- the truncates sat in DataFileImmediateSync.

    The other way round is measured too: phase 2 hung on `until [ -z "$(pgrep -f vitest)" ]`,
    which matches its own shell and never ends, while forking a new `sleep` every ten seconds.
    So pollers are not new processes (tree_sample), and CPU counts only past CPU_PROGRESS
    seconds gained since the last progress.
    """
    for n, now_x in cur.items():
        before = {s["pid"]: s for s in ((prev or {}).get(n) or {}).get("shells") or []}
        for shell in now_x["shells"]:
            old = before.get(shell["pid"])
            base = (old or {}).get("cpu_at_progress", shell.get("cpu", 0))
            moved = old is None or shell.get("cpu", 0) - base >= CPU_PROGRESS or \
                bool(set(shell.get("kids") or []) - set(old.get("kids") or []))
            shell["progress_at"] = now if moved else old.get("progress_at", now)
            shell["cpu_at_progress"] = shell.get("cpu", 0) if moved else base
    return cur


def shell_label(shell, now, idle_after, probe=None):
    """`progressing`, `waiting on DB: ...` or `idle-hung ...` for one long shell."""
    if probe:
        return f"waiting on DB: {probe}"
    quiet = now - shell.get("progress_at", now)
    if quiet >= idle_after:
        return f"idle-hung (no CPU or new processes for {int(quiet // 60)}m{int(quiet % 60):02d}s)"
    return "progressing"


def shell_kind(label):
    """A long shell's state without its numbers, so "idle-hung ... 3m05s" and "... 4m00s"
    are one state and only a change of state is news."""
    if not label:
        return None
    return re.split(r"[:(]", label, maxsplit=1)[0].strip()


# A long shell is paged when it crosses the line, when its state changes, and again every
# this many multiples of the line (30m at the default 5m). MEASURED 2026-11-13 on
# random-twin-yardstick: "running 5m" then "running 10m" for the same progressing pytest,
# three times in one set -- each a coordinator turn that read the pane and did nothing.
LONG_SHELL_REPEAT = 6

# How often a running watch says it is alive, in .runtime.json. The swarm-deck mod reads it
# and leaves long shells to the watch, whose line carries the pid and whether it is moving.
WATCH_BEAT_S = 30.0


def watch_beat(path, at, interval, last):
    """Record that a watch is running (or, with `at` None, that it stopped). Returns the
    time of the beat on file, so the loop writes one every WATCH_BEAT_S and not every tick."""
    if at is not None and last is not None and at - last < WATCH_BEAT_S:
        return last
    try:
        with locked(Path(path)) as data:
            if at is None:
                data.pop("watch", None)
            else:
                data["watch"] = {"pid": os.getpid(), "at": at, "interval": interval}
    except OSError:
        return last                      # a watch that cannot say so still watches
    return at


def pane_shells(pane_pid, table):
    """Every Bash tool call running under one tmux pane, oldest first.

    Descendants, not children: a subagent's shell hangs off the same claude process, and
    completion-handler's pusher stuck on a push is the same stall as the phase's own test
    run stuck. Only the outermost wrapper of each call is reported.
    """
    kids = {}
    for pid, (ppid, _, _) in table.items():
        kids.setdefault(ppid, []).append(pid)
    found, todo = [], list(kids.get(pane_pid, []))
    while todo:
        pid = todo.pop()
        ppid, secs, args = table[pid]
        if SHELL_MARK in args and SHELL_MARK not in table.get(ppid, (0, 0, ""))[2]:
            found.append({"pid": pid, "seconds": secs, "command": shell_command(args)})
        todo.extend(kids.get(pid, []))
    return sorted(found, key=lambda s: -s["seconds"])


def live_windows(runtime):
    """phase -> tmux facts, for each recorded window that still holds its own session."""
    live = {}
    for n, entry in (runtime.get("sessions") or {}).items():
        facts = window_facts(entry.get("window")) if entry.get("window") else None
        if facts and facts["name"] == entry.get("name"):
            live[str(n)] = facts
    return live


def watch_state(repo, ledger, runtime, table=None, cpu=None):
    """One reading of the set: ledger word, git's word, window, running shells."""
    verify(repo, ledger)
    live = live_windows(runtime)
    state = {}
    for phase in ledger.get("phases", []):
        n = str(phase["n"])
        facts = live.get(n)
        shells = []
        if facts and table is not None:
            pid = tmux("display-message", "-p", "-t", facts["pane"], "#{pane_pid}")
            if pid and pid.strip().isdigit():
                shells = pane_shells(int(pid.strip()), table)
                for shell in shells:
                    shell["cpu"], shell["kids"] = tree_sample(shell["pid"], table, cpu or {})
        state[n] = {"status": phase["status"], "derived": phase.get("derived"),
                    "commit": (phase.get("commit") or "")[:8] or None,
                    "window": facts["window"] if facts else None, "shells": shells}
    return state


def watch_events(prev, cur, max_shell, label=None):
    """What changed between two readings that the coordinator has to act on. Pure.

    The first reading only seeds: a watch armed mid-run must not page for history.
    `label(n, shell)` names the state of a long shell (shell_label); None prints none.
    """
    if prev is None:
        return []
    events = []
    for n, now in cur.items():
        was = prev.get(n) or {}
        if now["status"] != was.get("status"):
            events.append(f"phase {n}: ledger {was.get('status')} -> {now['status']}")
        finished = now["status"] in TERMINAL or now["derived"] in TERMINAL
        if finished and not (was.get("status") in TERMINAL or was.get("derived") in TERMINAL):
            events.append(f"ACT phase {n} is {now['derived'] or now['status']}"
                          f"{' at ' + now['commit'] if now['commit'] else ''}: verify --apply, "
                          f"check its commit's files, reap, spawn what is runnable")
        if was.get("window") and not now["window"] and not finished:
            events.append(f"ACT phase {n}: its window closed but it is not done -- "
                          f"verify, then respawn it or mark it failed")
        before = {s["pid"]: s for s in was.get("shells") or []}
        for shell in now["shells"]:
            step = int(shell["seconds"] // max_shell)
            if step < 1:
                continue
            old = before.get(shell["pid"]) or {}
            was_step = int(old.get("seconds", 0) // max_shell)
            said = label(n, shell) if label else None
            # Kept on the reading, which is the next tick's `prev`: a state is news only
            # against one this watch has already named.
            shell["label_kind"] = shell_kind(said)
            crossed = was_step < 1
            turned = "label_kind" in old and old["label_kind"] != shell["label_kind"]
            again = step // LONG_SHELL_REPEAT > was_step // LONG_SHELL_REPEAT
            if crossed or turned or again:
                state = f" [{said}]" if said else ""
                events.append(f"SHELL phase {n}: running {shell['seconds'] // 60}m"
                              f"{shell['seconds'] % 60:02d}s (pid {shell['pid']}){state}: "
                              f"{' '.join(shell['command'].split())[:160]}")
        gone = {s["pid"] for s in now["shells"]}
        for pid, shell in before.items():
            if pid not in gone and shell["seconds"] >= max_shell:
                events.append(f"phase {n}: the long shell (pid {pid}) returned after "
                              f"{shell['seconds'] // 60}m+")
    if cur and all(x["status"] in TERMINAL or x["derived"] in TERMINAL for x in cur.values()) \
            and not all(x.get("status") in TERMINAL or x.get("derived") in TERMINAL
                        for x in prev.values()):
        events.append("ACT every phase is terminal: land the set (Step 5)")
    return events


def checkout_of(pid):
    """The git top-level a process runs in, by walking up from its cwd; None if unknown."""
    try:
        d = Path(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        return None
    for p in (d, *d.parents):
        if (p / ".git").exists():
            return str(p)
    return None


def resource_users(table, decl, where=checkout_of):
    """{resource: [{pid, checkout, leased, command}]}: one entry per OUTERMOST process
    whose command line uses a declared resource (the Bash wrapper, not each npm child)."""
    users = {}
    for pid, (ppid, _, args) in table.items():
        if "swarm.py lease --status" in args:
            continue
        name, spec = lease.resource_for(decl, args)
        if name is None:
            continue
        parent, outer = ppid, True
        leased = "swarm.py lease" in args
        while parent in table:
            pargs = table[parent][2]
            if lease.matches(spec, pargs):
                outer = False
                break
            leased = leased or "swarm.py lease" in pargs
            parent = table[parent][0]
        if outer:
            users.setdefault(name, []).append({"pid": pid, "checkout": where(pid),
                                               "leased": leased, "command": shell_command(args)})
    return users


def contention(users, decl, phase_of_checkout=None):
    """{key: line} for every resource used by two or more callers at once where at least one
    holds no lease. An isolated (per-checkout) resource only contends inside one checkout."""
    name_of = phase_of_checkout or (lambda c: c)
    found = {}
    for name, us in users.items():
        spec = decl.get(name) or {"isolate": "none"}
        groups = {}
        for u in us:
            key = u["checkout"] if spec["isolate"] == "per-checkout" else "*"
            groups.setdefault(key, []).append(u)
        for key, group in groups.items():
            if len(group) >= 2 and not all(u["leased"] for u in group):
                who = ", ".join(sorted({str(name_of(u["checkout"])) for u in group}))
                unleased = sum(1 for u in group if not u["leased"])
                found[f"{name}@{key}"] = (f"CONTENTION {name}: {who} ({unleased} of "
                                          f"{len(group)} unleased) -- isolate it, or run each "
                                          f"through `swarm.py lease {name} -- ...`")
    return found


def queue_lines(leases):
    """{resource: line} for every lease queue with someone waiting."""
    lines = {}
    for name, q in leases.items():
        if q["waiting"]:
            held = ", ".join(f"{h['who']} holding {h['for']}" for h in q["holding"]) or "free"
            wait = ", ".join(f"{w['who']} waiting #{i + 1}" for i, w in enumerate(q["waiting"]))
            lines[name] = f"QUEUE {name} (capacity {q['capacity']}): {held} · {wait}"
    return lines


def cmd_watch(args):
    """Stream the set's changes, one line each, for a coordinator's Monitor.

    MEASURED 2026-11-11 on ears-acceptance-criteria: phases 1 and 2 finished and the
    coordinator never noticed -- it had no SendMessage tool to subscribe with, and its
    hand-rolled Monitor watched HEAD and the tmux window count, while a finished claude
    idles rather than exits and its `done` lands in the ledger AFTER the commit. The owner
    had to say so. This watches what actually moves: the ledger, git's derivation, the
    windows, and every shell a phase is running.
    """
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    path = durable_path(repo, slug)
    if not load(path):
        return soft(f"no ledger for {slug}", repo=repo)
    limit = parse_duration(args.max_shell or os.environ.get("MAX_SHELL_SCRIPT_DURATION")
                           or DEFAULT_MAX_SHELL) or parse_duration(DEFAULT_MAX_SHELL)
    idle_after = parse_duration(os.environ.get("SWARM_IDLE_AFTER") or "3m") or 180
    prev, seen, beat = None, {}, None
    while True:
        table, cpu, at = process_table(), process_cpu(), time.time()
        beat = watch_beat(runtime_path(repo, slug), at, args.interval, beat)
        ledger = load(path)
        cur = carry_progress(prev, watch_state(repo, ledger, load(runtime_path(repo, slug)),
                                               table, cpu), at)
        decl = dict(lease.resources(repo))
        if ledger.get("worktree") and os.path.isdir(ledger["worktree"]):
            decl.update(lease.resources(ledger["worktree"]))
        runtime = load(runtime_path(repo, slug))
        by_cwd = {os.path.realpath(real_path(e.get("cwd") or "")): f"p{n}"
                  for n, e in (runtime.get("sessions") or {}).items() if e.get("cwd")}

        def label(n, shell):
            name, spec = lease.resource_for(decl, shell["command"])
            probe = None
            if spec and spec.get("probe"):
                try:
                    r = subprocess.run(spec["probe"], shell=True, capture_output=True,
                                       text=True, timeout=15)
                    probe = (r.stdout.strip().splitlines() or [None])[0]
                except (OSError, subprocess.TimeoutExpired):
                    probe = None
            return shell_label(shell, at, idle_after, probe)

        lines = {}
        if decl:
            lines.update(contention(resource_users(table, decl), decl,
                                    lambda c: by_cwd.get(os.path.realpath(c or "/"), c or "?")))
            lines.update(queue_lines(lease.status(repo)))
        if prev is None:
            print(f"watching {slug} (shells flagged past {int(limit)}s): " + ", ".join(
                f"p{n} {x['status']}/{x['derived']}" + (" live" if x["window"] else "")
                for n, x in cur.items()), flush=True)
        for line in watch_events(prev, cur, limit, label):
            print(line, flush=True)
        for key, line in lines.items():
            if seen.get(key) != line:
                print(line, flush=True)
        seen = lines
        if args.once or all(x["status"] in TERMINAL or x["derived"] in TERMINAL
                            for x in cur.values()):
            watch_beat(runtime_path(repo, slug), None, args.interval, beat)
            return 0
        prev = cur
        time.sleep(args.interval)


# ------------------------------------------------------------------------- lease

def cmd_lease(args):
    """Run a command holding a FIFO lease on a shared resource (lease.py), or show the queue."""
    start = args.repo or os.getcwd()
    if args.status:
        print(json.dumps({"swarm": True, "leases": lease.status(start, args.resource)}, indent=2))
        return 0
    if args.front is not None:
        if not args.resource:
            print("lease --front needs the resource name", file=sys.stderr)
            return 2
        moved = lease.front(start, args.resource, args.front)
        print(json.dumps({"swarm": True, "moved": moved, "ticket": args.front,
                          "resource": args.resource}))
        return 0 if moved else 1
    cmd = list(args.command or [])
    if not args.resource or not cmd or cmd[0].startswith("-"):
        print("usage: swarm.py lease RESOURCE [--wait-max S] [--capacity N] [--repo DIR] "
              "-- CMD...   (options before the --, the command after it)", file=sys.stderr)
        return 2
    return lease.run(args.resource, cmd, start=start, wait_max=args.wait_max,
                     cap=args.capacity)


# ------------------------------------------------------------------------- doctor

# Tools a swarm leans on. Denying one does not stop a set any more -- the watch and the mod
# detect a finished phase without a message -- but each one denied is a slower or quieter night,
# and none of them is ever the deny someone meant to write.
SWARM_TOOLS = ("SendMessage", "ListAgents", "Monitor", "PushNotification", "Agent", "Bash",
               "Edit", "Write", "Skill")
# Noise a login shell prints, as opposed to a real error the command meant. `zle` is what zsh
# says about line editing when there is no terminal, which is every Claude Code shell.
SHELL_NOISE_OK = re.compile(r"can't change option: zle")


def deny_lists(repo, home=None):
    """(file, [denied tools]) for every settings file that can deny a tool in this repo."""
    home = Path(home or Path.home())
    found = []
    for path in (Path(repo) / ".claude" / "settings.json",
                 Path(repo) / ".claude" / "settings.local.json",
                 home / ".claude" / "settings.json"):
        data = load(path)
        deny = (data.get("permissions") or {}).get("deny") or []
        if deny:
            found.append((str(path), [str(x) for x in deny]))
    return found


def blocked_tools(deny):
    """The swarm's own tools, and the notes tools, that a deny list names."""
    swarm = [t for t in SWARM_TOOLS if t in deny or f"{t}(*)" in deny]
    notes = [t for t in deny if t.startswith("mcp__notes")]
    return swarm, notes


def mod_dirs(home=None, environ=None):
    """Where Claude Code loads plugin folders from, by CLAUDE_CODE_PLUGIN_DIRS."""
    environ = os.environ if environ is None else environ
    raw = environ.get("CLAUDE_CODE_PLUGIN_DIRS") or \
        (load(Path(home or Path.home()) / ".claude" / "settings.json").get("env") or {}) \
        .get("CLAUDE_CODE_PLUGIN_DIRS") or ""
    return [d for d in re.split(r"[:,]", raw) if d.strip()]


SEC_DEFAULT_OPTIONS = ("pluginConfigs", "cc-plugin-sec-default@builtin", "options")


def mods_may_lift_asks(home=None):
    """Whether Claude Code lets a mod's `tool.check` allow lift a permission prompt.

    The built-in sec-default mod refuses it unless the user settings set
    pluginConfigs["cc-plugin-sec-default@builtin"].options.allowModsToOverrideDenyRules
    to true -- the same path the engine reads. Without it swarm-deck's guard 3 is inert.
    """
    node = load(Path(home or Path.home()) / ".claude" / "settings.json")
    for key in SEC_DEFAULT_OPTIONS:
        node = node.get(key) if isinstance(node, dict) else None
    return isinstance(node, dict) and node.get("allowModsToOverrideDenyRules") is True


def shell_noise(stderr):
    """The lines a Claude Code shell printed on a bare `cd` that it should not have."""
    return [line for line in stderr.splitlines()
            if line.strip() and not SHELL_NOISE_OK.search(line)]


# A function definition line in `typeset -f` output: `name () {`.
FUNC_HEAD = re.compile(r"^([^\s()]+) \(\) \{?$")


def snapshot_functions(dump):
    """`typeset -f` output minus every function whose name starts with `_`.

    That is what Claude Code's shell snapshot keeps. MEASURED 2026-11-11: gvm's `cd` override and
    `setValueForKeyFakeAssocArray` survived into the snapshot while the `_encode`/`_decode` helpers
    they call did not, so every `cd` in every Bash call printed twelve errors -- and an interactive
    shell, which loads gvm whole, printed nothing. A probe has to rebuild the snapshot to see it.
    """
    kept, keep = [], True
    for line in dump.splitlines():
        head = FUNC_HEAD.match(line)
        if head:
            keep = not head.group(1).startswith("_")
        if keep:
            kept.append(line)
    return "\n".join(kept) + "\n"


def shell_probe(shell, timeout=20):
    """Rebuild a Claude Code shell snapshot of this shell, run a bare cd in it, return stderr.

    Self-contained on purpose: the snapshots under ~/.claude/shell-snapshots belong to live
    sessions, are deleted when they exit, and may predate an rc fix -- reading one of them reports
    on somebody else's past, not on what the next spawned phase will get.
    """
    env = dict(os.environ, CLAUDECODE="1")
    dump = subprocess.run([shell, "-ic", "typeset -f"], capture_output=True, text=True, env=env,
                          timeout=timeout, stdin=subprocess.DEVNULL).stdout
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as handle:
        handle.write(snapshot_functions(dump))
        snap = handle.name
    try:
        return subprocess.run([shell, "-c", f"source {shlex.quote(snap)} 2>/dev/null || true; "
                                             "cd / && true"],
                              capture_output=True, text=True, env=env, timeout=timeout,
                              stdin=subprocess.DEVNULL).stderr
    finally:
        os.unlink(snap)


# A test script that names a fixed service: a container, a port, a connection string.
SHARED_SERVICE = re.compile(r"docker (?:run|exec|compose)|(?:127\.0\.0\.1|localhost):\d{4,5}"
                            r"|postgres(?:ql)?://|mysql://|redis://|TEST_DATABASE_URL")


def shared_service_hints(repo):
    """Files that look like they point a test run at a fixed service. Best effort."""
    hits = []
    candidates = [Path(repo) / "package.json", Path(repo) / "Makefile",
                  Path(repo) / "docker-compose.yml", Path(repo) / "compose.yaml"]
    for d in ("scripts", "bin", "tests"):
        p = Path(repo) / d
        if p.is_dir():
            candidates += [f for f in p.iterdir() if f.is_file() and f.suffix in
                           (".sh", ".bash", ".mjs", ".js", ".ts", ".py", "")]
    for f in candidates:
        try:
            if f.stat().st_size < 200_000 and SHARED_SERVICE.search(f.read_text(errors="ignore")):
                hits.append(str(f.relative_to(repo)))
        except OSError:
            continue
    return hits


def resource_problems(repo):
    """Doctor lines for shared resources: an undeclared one, or one declared as shared."""
    problems, ok = [], []
    decl = lease.resources(repo)
    for name, spec in decl.items():
        if spec["isolate"] == "none":
            problems.append({"check": "resource",
                             "detail": f"resource `{name}` is shared by every checkout "
                                       f"(isolate: none); phases using it run one at a time",
                             "why": "every phase that needs it queues behind the others",
                             "fix": "make the repo key it per checkout (a database per worktree) "
                                    "and declare isolate: per-checkout"})
        elif not spec["match"]:
            problems.append({"check": "resource", "detail": f"resource `{name}` has no `match`",
                             "why": "no command is recognised as using it, so nothing leases it",
                             "fix": f"add the commands that use it to resources.{name}.match"})
    if decl and not problems:
        ok.append(f"{len(decl)} shared resource(s) declared: " + ", ".join(
            f"{n} ({s['isolate']}" + (f", max {s['max_concurrent']}" if s["max_concurrent"]
                                       else "") + ")" for n, s in decl.items()))
    if not decl:
        hints = shared_service_hints(repo)
        if hints:
            problems.append({"check": "resource",
                             "detail": "test code points at a fixed service but .workflows/"
                                       "swarm.json declares no resources: " + ", ".join(hints[:5]),
                             "why": "two phases running that suite share it: truncates and "
                                    "rebuilds collide, and a ~5 minute suite took ~30 "
                                    "(MEASURED 2026-11-11, mcp-notes)",
                             "fix": "declare it under `resources` in .workflows/swarm.json "
                                    "(skills/swarm/SKILL.md, \"Shared test services\")"})
    return problems, ok


def cmd_doctor(args):
    """Check the machine before a swarm runs on it, and say what to fix.

    MEASURED 2026-11-11 on ears-acceptance-criteria, every one found mid-run and each costing a
    human to notice: a leftover deny list hid SendMessage and the notes tools from every session;
    a permission dialog stalled a phase that the mod would have answered, had it been loaded;
    and every Bash call printed twelve lines of gvm errors into every phase's context. None of it
    was about the plan. All of it is checkable before the first spawn.
    """
    repo = main_worktree(os.getcwd())
    if not repo:
        return soft("not inside a git repository")
    problems, ok = [], []

    dirs = mod_dirs()
    deck = [d for d in dirs if Path(d).name == "swarm-deck"]
    if deck and (Path(deck[0]) / "hooks" / "register.js").exists():
        ok.append(f"swarm-deck mod loads from {deck[0]}")
    else:
        problems.append({"check": "mod",
                         "detail": "swarm-deck is not in CLAUDE_CODE_PLUGIN_DIRS"
                                   + (f" (it names {dirs})" if dirs else ""),
                         "why": "without it nothing answers permission dialogs, no phase row "
                                "goes `finished`, and nothing wakes the coordinator but the watch",
                         "fix": 'add "CLAUDE_CODE_PLUGIN_DIRS": "<claude-commands>/mods/swarm-deck" '
                                "to env in ~/.claude/settings.json"})

    if mods_may_lift_asks():
        ok.append("swarm-deck may answer permission dialogs (allowModsToOverrideDenyRules)")
    else:
        problems.append({"check": "lift",
                         "detail": "Claude Code's built-in sec-default mod holds every permission "
                                   "prompt over installed mods, so swarm-deck's auto-answer is refused",
                         "why": "MEASURED 2026-12-17 on traffic-split-mechanism: phase 1 stalled on "
                                "a pusher dialog with the transcript line `swarm-deck tried to lift "
                                "a permission prompt ... (allowModsToOverrideDenyRules)`",
                         "fix": 'set "pluginConfigs": {"cc-plugin-sec-default@builtin": {"options": '
                                '{"allowModsToOverrideDenyRules": true}}} in ~/.claude/settings.json '
                                "(global: any installed mod may then lift an ask)"})

    for path, deny in deny_lists(repo):
        swarm, notes = blocked_tools(deny)
        if swarm:
            problems.append({"check": "deny", "detail": f"{path} denies {', '.join(swarm)}",
                             "why": "every session in this repo loses them, phases included",
                             "fix": f"remove those entries from permissions.deny in {path}"})
        if notes:
            problems.append({"check": "deny", "detail": f"{path} denies {len(notes)} notes tools",
                             "why": "/n cannot save or link the set's notes",
                             "fix": f"remove the mcp__notes__* entries from permissions.deny in {path}"})
    if not any(p["check"] == "deny" for p in problems):
        ok.append("no deny list hides a tool the swarm uses")

    more, fine = resource_problems(repo)
    problems += more
    ok += fine

    shell = os.environ.get("SHELL") or "/bin/sh"
    try:
        noise = shell_noise(shell_probe(shell))
    except (OSError, subprocess.TimeoutExpired) as err:
        noise = [f"could not start {shell}: {err}"]
    if noise:
        problems.append({"check": "shell", "detail": f"{shell} prints {len(noise)} line(s) on a "
                                                       f"bare cd in a Claude Code shell: "
                                                       f"{noise[0][:160]}",
                         "why": "it lands in every Bash result of every phase -- tokens and noise",
                         "fix": "guard the offending rc lines with [[ -z \"$CLAUDECODE\" ]] "
                                "(Claude Code sets CLAUDECODE=1 in its shells)"})
    else:
        ok.append(f"{shell} is quiet in a Claude Code shell")

    print(json.dumps({"swarm": True, "repo": repo, "ok": not problems, "passed": ok,
                      "problems": problems}, indent=2))
    return 2 if problems else 0


# ------------------------------------------------------------------------- landing

# A path is a migration if any directory on it is named `migrations` or `migrate`, or
# it sits under a drizzle-kit output folder. Deliberately broad -- alembic, supabase,
# rails and prisma all satisfy the first -- because a false positive costs one line in a
# report and a miss costs a table that never exists in production.
#
# drizzle-kit does NOT satisfy it: its default `out` is `drizzle/`. MEASURED 2026-11-11 on
# mcp-notes session-fork-awareness: `land --step merge` reported `added: []` for a set that
# added drizzle/0015_session_forks.sql, and the migration was found by hand. The output
# folder is read from the repo's drizzle.config.* in the base tree (`drizzle` when it does
# not say), and drizzle's own bookkeeping under `meta/` -- `_journal.json` and the numbered
# `0015_snapshot.json` files -- is not a migration.
MIGRATION_DIR = re.compile(r"(?:^|/)(?:migrations?|migrate)/", re.I)
MIGRATION_NUM = re.compile(r"^(\d{2,})[_-]")
DRIZZLE_CONFIG = re.compile(r"(?:^|/)drizzle\.config\.(?:ts|js|mjs|cjs|mts|cts)$")
DRIZZLE_OUT = re.compile(r"""\bout\s*:\s*['"`]([^'"`]+)['"`]""")
DRIZZLE_META = re.compile(r"(?:^|/)meta/[^/]+\.json$")


def drizzle_dirs(repo, base, paths):
    """The drizzle-kit output folders `base` declares, relative to the repo root."""
    dirs = set()
    for path in paths:
        if not DRIZZLE_CONFIG.search(path):
            continue
        _, text, _ = git_run("show", f"{base}:{path}", cwd=repo)
        hit = DRIZZLE_OUT.search(text or "")
        out = hit.group(1) if hit else "drizzle"
        root = str(Path(path).parent)
        joined = os.path.normpath(os.path.join(root, out)) if root != "." else os.path.normpath(out)
        if not joined.startswith(".."):
            dirs.add(joined.strip("/"))
    return dirs


def is_migration(path, drizzle):
    """A migration file, per MIGRATION_DIR or a drizzle output folder; never drizzle meta."""
    if any(path.startswith(d + "/") for d in drizzle):
        return not DRIZZLE_META.search(path)
    return bool(MIGRATION_DIR.search(path))


def base_ref(repo):
    """The ref this set merges into -- the remote-tracking copy where there is one.

    Merging into a local `main` that is behind the remote produces a merge that cannot
    be fast-forwarded and a push that is rejected, so the remote copy is the base and
    the local branch is never checked out at all.
    """
    head = git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", cwd=repo)
    name = head.split("/", 1)[-1] if head else None
    for candidate in ([name] if name else []) + ["main", "master"]:
        # origin/ FIRST, deliberately -- `resolve` prefers the local ref and the local
        # `main` in a repo whose worktrees do all the work is usually behind. Merging
        # into a stale base builds a merge nobody asked for and a push that is rejected.
        for ref in (f"origin/{candidate}", candidate):
            if git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=repo):
                return ref
    return None


def land_worktree(repo, slug):
    root = os.environ.get("TASK_WORKTREES") or str(Path.home() / ".worktrees")
    return Path(root) / Path(repo).name / f"land-{slug}"


def sync_base_checkout(repo, target, sha):
    """Bring the MAIN checkout's local `main` up to what we just pushed.

    `push` runs in the throwaway land worktree and pushes `HEAD:main` straight to the
    remote, so the shared checkout's own `main` ref never moves. MEASURED 2026-10-02 on
    `media-parity-compact-pager`: local `main` sat at the pre-merge tip while
    `origin/main` carried the merge, and the coordinator's close-out commit was built on
    the stale parent -- `git push` then rejected it as non-fast-forward, correctly, and
    the obvious "fix" (`--force`) would have reverted the entire merge. A `git fetch`
    before committing does NOT help: by then the commit's PARENT is already wrong.

    Fast-forward only, and never when that would mean moving someone else's work:

      - the branch is checked out HERE  -> `merge --ff-only`, which git itself refuses
        if it would clobber uncommitted changes
      - checked out in ANOTHER worktree -> left alone; that tree is not ours to move
      - not checked out anywhere        -> `update-ref`, which touches no working tree

    A local branch that is not an ancestor of what we pushed means somebody has local
    commits. Say so and change nothing -- the whole point is that the next commit lands
    on the right parent, not that this ref gets forced into agreement.
    """
    out = {"branch": target, "to": sha}
    git_run("fetch", "origin", target, "--quiet", cwd=repo)
    local = git("rev-parse", "--verify", "--quiet", f"refs/heads/{target}", cwd=repo)
    if not local:
        out["did"] = "nothing -- no local branch of that name"
        return out
    out["from"] = local
    if local == sha:
        out["did"] = "nothing -- already current"
        return out
    code, _, _ = git_run("merge-base", "--is-ancestor", local, sha, cwd=repo)
    if code:
        out.update({"did": "nothing -- local branch has commits of its own",
                    "warn": f"local {target} is not an ancestor of {sha[:7]}; "
                            "commit onto origin/" + target + " or rebase, never force"})
        return out

    here = git("symbolic-ref", "--short", "--quiet", "HEAD", cwd=repo)
    if here == target:
        code, _, err = git_run("merge", "--ff-only", sha, cwd=repo)
        out["did"] = "fast-forwarded the checkout" if code == 0 else "FAILED"
        if code:
            out["warn"] = err or "ff-only merge refused -- uncommitted changes?"
        return out

    for line in (git("worktree", "list", "--porcelain", cwd=repo) or "").splitlines():
        if line.strip() == f"branch refs/heads/{target}":
            out["did"] = "nothing -- checked out in another worktree"
            return out

    code, _, err = git_run("update-ref", f"refs/heads/{target}", sha, local, cwd=repo)
    out["did"] = "moved the ref (not checked out here)" if code == 0 else "FAILED"
    if code:
        out["warn"] = err
    return out


def landable(repo, ledger):
    """What stands between this set and `main`, derived from git, not from the ledger.

    `verify` stamps each phase with what the commits and todos.md actually say, and
    that is the gate -- a ledger reading `done` for a phase whose commit is not on the
    branch is exactly the claim Step 5 exists to distrust.
    """
    verify(repo, ledger)                       # stamps `derived` on every phase
    blockers = []
    phases = ledger.get("phases", [])
    if not phases:
        blockers.append("the ledger has no phases")
    for phase in phases:
        if phase.get("derived") != "done":
            blockers.append(
                f"phase {phase['n']} derives as {phase.get('derived')} "
                f"(ledger says {phase['status']}): " + "; ".join(phase.get("evidence") or
                                                                 ["no evidence"]))
        elif phase.get("integrated") is False:
            blockers.append(f"phase {phase['n']} is not integrated: "
                            + "; ".join(phase.get("evidence") or ["no evidence"]))
    if not ledger.get("branch"):
        blockers.append("the ledger records no branch to merge")
    return blockers


def migration_survey(repo, base, branch):
    """Migrations this branch adds, and the ones whose number `base` already used.

    Two branches cut from one base can each mint a `0004`, which is NOT a file conflict
    -- the names differ -- and is silently skipped by any migrator that only applies
    journal entries newer than the last applied row. The deploy exits 0 and the table
    is simply never created. Finding it is mechanical; regenerating from the merged
    schema is the orchestrator's job.
    """
    _, tree, _ = git_run("ls-tree", "-r", "--name-only", base, cwd=repo)
    tree = tree.splitlines()
    drizzle = drizzle_dirs(repo, base, tree)
    _, out, _ = git_run("diff", "--name-only", "--diff-filter=A", f"{base}...{branch}",
                        cwd=repo)
    added = [p for p in out.splitlines() if is_migration(p, drizzle)]
    taken = {}
    for path in tree:
        if not is_migration(path, drizzle):
            continue
        hit = MIGRATION_NUM.match(Path(path).name)
        if hit:
            taken.setdefault((str(Path(path).parent), hit.group(1)), []).append(path)
    collisions = []
    for path in added:
        hit = MIGRATION_NUM.match(Path(path).name)
        if not hit:
            continue
        number = hit.group(1)
        clash = taken.get((str(Path(path).parent), number))
        if clash:
            collisions.append({"number": number, "branch": path, "base": clash})
    return {"added": added, "collisions": collisions}


def unmerged(land):
    _, out, _ = git_run("diff", "--name-only", "--diff-filter=U", cwd=land)
    return [line for line in out.splitlines() if line]


def cmd_land(args):
    """The mechanical half of Step 5: merge, push, delete. The judgement stays outside.

    Split into steps on purpose, because the two things that need a model sit BETWEEN
    them: resolving a merge conflict (after `merge`) and applying the production
    migrations (before `push`). A single land-it-all command would have to either ask
    or guess at both, and guessing at a migration is how a schema and its code part
    company in production.

        land --step check     is this set landable at all, per git
        land --step merge     merge --no-ff into a throwaway worktree of the base
        land --step push      push it to the base branch, retrying a base that moved
        land --step cleanup   delete the land worktree, the set's worktree, the branch

    `cleanup` is the destructive one and it is guarded twice: it refuses unless the
    branch is already an ancestor of the base -- so every earlier stop leaves the
    branch standing by construction -- and it refuses to delete the directory the
    caller is standing in.
    """
    repo, slug = find_repo_and_slug(args.slug)
    if not repo:
        return soft("not inside a git repository")
    path = durable_path(repo, slug)
    ledger = load(path)
    if not ledger:
        return soft(f"no ledger for {slug}", repo=repo)

    branch = ledger.get("branch")
    base = base_ref(repo)
    land = land_worktree(repo, slug)
    wt = real_path(ledger.get("worktree"))
    out = {"swarm": True, "slug": slug, "step": args.step, "repo": repo,
           "branch": branch, "base": base, "land_worktree": str(land),
           "worktree": wt, "dry_run": bool(args.dry_run),
           "landed": ledger.get("landed")}

    if not base:
        out.update({"ok": False, "reason": "no main/master branch resolves in this repo"})
        print(json.dumps(out, indent=2))
        return 0

    if args.step == "check":
        blockers = landable(repo, ledger)
        out.update({"ok": not blockers, "blockers": blockers,
                    "migrations": migration_survey(repo, base, branch) if branch else {},
                    "phases": [{k: p.get(k) for k in ("n", "status", "derived", "commit")}
                               for p in ledger.get("phases", [])]})
        print(json.dumps(out, indent=2))
        return 0

    if args.step == "merge":
        blockers = landable(repo, ledger)
        if blockers and not args.force:
            out.update({"ok": False, "blockers": blockers,
                        "hint": "every phase must derive as done -- run verify --apply, "
                                "or --force if you have decided otherwise"})
            print(json.dumps(out, indent=2))
            return 0
        if args.dry_run:
            out.update({"ok": True, "would": f"worktree add -B land-{slug} {land} {base}"
                                             f" && merge --no-ff {branch}"})
            print(json.dumps(out, indent=2))
            return 0

        git_run("fetch", "origin", "--quiet", cwd=repo)
        base = base_ref(repo) or base
        out["base"] = base
        if not land.is_dir():
            land.parent.mkdir(parents=True, exist_ok=True)
            code, _, err = git_run("worktree", "add", "-B", f"land-{slug}",
                                   str(land), base, cwd=repo)
            if code:
                out.update({"ok": False, "reason": f"worktree add failed: {err}"})
                print(json.dumps(out, indent=2))
                return 0
        else:
            out["reused_land_worktree"] = True

        stuck = unmerged(land)
        if stuck:                              # a previous merge is still half-resolved
            out.update({"ok": False, "merged": False, "conflicts": stuck,
                        "hint": "resolve these, git add, git commit --no-edit, then "
                                "land --step push"})
            print(json.dumps(out, indent=2))
            return 0

        title = ledger.get("title") or slug
        message = args.message or (f"merge({slug}): {len(ledger.get('phases', []))} "
                                   f"phases -- {title}")
        code, _, err = git_run("merge", "--no-ff", branch, "-m", message, cwd=land)
        conflicts = unmerged(land)
        head = git("rev-parse", "HEAD", cwd=land)
        out.update({"ok": code == 0, "merged": code == 0, "conflicts": conflicts,
                    "head": head, "message": message,
                    "migrations": migration_survey(repo, base, branch),
                    "stderr": err or None})
        if conflicts:
            out["hint"] = ("decide each on the precedence ladder, git add, "
                           "git commit --no-edit -- or git merge --abort to stop, "
                           "which leaves the branch exactly as it was")
        elif code == 0:
            out["hint"] = ("apply and VERIFY the production migrations now, before "
                           "land --step push: main is what production deploys from")
        print(json.dumps(out, indent=2))
        return 0

    if args.step == "push":
        if not land.is_dir():
            out.update({"ok": False, "reason": f"no land worktree at {land} -- "
                                               "run land --step merge first"})
            print(json.dumps(out, indent=2))
            return 0
        stuck = unmerged(land)
        if stuck:
            out.update({"ok": False, "conflicts": stuck,
                        "reason": "the merge is still unresolved"})
            print(json.dumps(out, indent=2))
            return 0
        target = base.split("/", 1)[-1] if base.startswith("origin/") else base
        if args.dry_run:
            out.update({"ok": True, "would": f"push origin HEAD:{target} from {land}"})
            print(json.dumps(out, indent=2))
            return 0

        attempts = []
        for attempt in range(1, args.retries + 1):
            code, _, err = git_run("push", "origin", f"HEAD:{target}", cwd=land)
            attempts.append({"attempt": attempt, "ok": code == 0, "stderr": err or None})
            if code == 0:
                break
            # A base that moved is the ordinary race and merges forward; anything else
            # -- a protection rule, no permission, a hook -- will not fix itself by
            # being retried, so say so once instead of hammering the remote.
            if "non-fast-forward" not in err and "fetch first" not in err \
                    and "behind" not in err:
                attempts[-1]["fatal"] = True
                break
            git_run("fetch", "origin", target, "--quiet", cwd=land)
            code, _, err = git_run("merge", "--no-edit", f"origin/{target}", cwd=land)
            if code:
                attempts[-1]["remerge_conflicts"] = unmerged(land)
                attempts[-1]["fatal"] = True
                break

        pushed = attempts[-1]["ok"]
        sha = git("rev-parse", "HEAD", cwd=land) if pushed else None
        if pushed:
            with locked(path) as data:
                data["landed"] = {"commit": sha, "base": target, "at": now(),
                                  "machine": os.uname().nodename}
                data["updated"] = now()
            out["landed"] = {"commit": sha, "base": target}
            # The push went out from the land worktree, so this repo's own `main` is
            # now behind what production deploys. Catch it up before anyone commits
            # a close-out on top of the stale tip.
            out["local_base"] = sync_base_checkout(repo, target, sha)
        out.update({"ok": pushed, "pushed": pushed, "attempts": attempts,
                    "hint": None if pushed else
                            "nothing landed: main is untouched and the branch is intact"})
        print(json.dumps(out, indent=2))
        return 0

    # ------------------------------------------------------------------- cleanup
    here = os.getcwd()
    phase_trees = phase_worktrees(repo, slug)
    if inside(here, land) or (wt and inside(here, wt)) or \
            any(path and inside(here, path) for _, path in phase_trees):
        out.update({"ok": False, "reason": f"cwd {here} is inside a worktree this step "
                                           "deletes",
                    "hint": f"cd {repo} first -- a session cannot outlive its own cwd"})
        print(json.dumps(out, indent=2))
        return 0

    git_run("fetch", "origin", "--quiet", cwd=repo)
    base = base_ref(repo) or base
    merged = branch and git_run("merge-base", "--is-ancestor", branch, base,
                                cwd=repo)[0] == 0
    if not merged and not args.force:
        out.update({"ok": False, "merged_into_base": False, "base": base,
                    "reason": f"{branch} is not an ancestor of {base} -- nothing is "
                              "deleted until the set has actually landed"})
        print(json.dumps(out, indent=2))
        return 0

    plan = []
    if land.is_dir():
        plan.append(("remove the land worktree", ("worktree", "remove", "--force",
                                                  str(land))))
        plan.append(("delete the land branch", ("branch", "-D", f"land-{slug}")))
    if wt and Path(wt).is_dir():
        plan.append(("remove the set's worktree", ("worktree", "remove", "--force", wt)))
    if branch:
        plan.append(("delete the local branch", ("branch", "-D", branch)))
        if not args.keep_remote:
            plan.append(("delete the remote branch",
                         ("push", "origin", "--delete", branch)))
    # Isolated mode leaves one worktree and one `phase-<N>-<slug>` branch per phase. Each
    # goes only once its own branch is on the base, the same proof the set branch needs.
    kept = []
    for name, path in phase_trees:
        if git_run("merge-base", "--is-ancestor", name, base, cwd=repo)[0] != 0:
            kept.append(name)
            continue
        if path and Path(path).is_dir():
            plan.append((f"remove {name}'s worktree", ("worktree", "remove", "--force", path)))
        plan.append((f"delete {name}", ("branch", "-D", name)))
    if kept:
        out["kept_unmerged_phase_branches"] = kept

    if args.dry_run:
        out.update({"ok": True, "merged_into_base": merged,
                    "would": [f"git {' '.join(a)}" for _, a in plan]})
        print(json.dumps(out, indent=2))
        return 0

    # `worktree remove --force` is right here and only here: the ancestor check above
    # already proved every commit is on the base, so what remains in that directory is
    # residue rather than work. Keep a record of it anyway -- a dirty worktree at this
    # point is worth knowing about even when it is safe to delete.
    if wt and Path(wt).is_dir():
        _, dirt, _ = git_run("status", "--porcelain", cwd=wt)
        if dirt:
            logs_dir(repo, slug).mkdir(parents=True, exist_ok=True)
            (logs_dir(repo, slug) / "worktree-dirt.txt").write_text(dirt + "\n")
            out["uncommitted_at_removal"] = str(logs_dir(repo, slug) /
                                                "worktree-dirt.txt")

    done, failed = [], []
    for what, argv in plan:
        code, _, err = git_run(*argv, cwd=repo)
        (done if code == 0 else failed).append(
            {"did": what, "git": " ".join(argv), "stderr": err or None})
    git_run("worktree", "prune", cwd=repo)
    out.update({"ok": not failed, "merged_into_base": merged,
                "cleaned": done, "failed": failed})
    print(json.dumps(out, indent=2))
    return 0


def phase_worktrees(repo, slug):
    """[(branch, worktree path or None)] for every local `phase-<N>-<slug>` branch."""
    pattern = re.compile(rf"phase-\d+-{re.escape(slug)}")
    names = (git("for-each-ref", "--format=%(refname:short)", "refs/heads/", cwd=repo)
             or "").split()
    paths, current = {}, None
    for line in (git("worktree", "list", "--porcelain", cwd=repo) or "").splitlines():
        if line.startswith("worktree "):
            current = line[len("worktree "):]
        elif line.startswith("branch refs/heads/"):
            paths[line[len("branch refs/heads/"):]] = current
    return [(n, paths.get(n)) for n in names if pattern.fullmatch(n)]


def plan_matches(needle, recorded, slug):
    """Does this plan path belong to THIS set's phase?

    A bare basename is NOT enough, and trusting one misroutes an entire phase report.
    MEASURED on nina-character-tuning: `find --plan .../nina-character-tuning/phase-5.md`
    answered with slug `admin-album-file-manager`. Every set has a `phase-5.md`, the old
    fallback compared basenames only, and ledgers are scanned in sorted order -- so the
    alphabetically-first set won. A phase session trusting it would have recorded its
    outcome in a FINISHED set's ledger and messaged a coordinator that had not existed
    for hours, and the report would have looked like it succeeded.

    That is the worst shape a bug can have here, because `find` exists precisely so a
    session carrying no --swarm flag can discover its owner. Discovery that can silently
    answer for the wrong set is worse than no discovery at all.

    So the basename may only stand in when the directory holding it is the set's own
    slug -- true both of `.workflows/plan/<slug>/phase-N.md` in a worktree and of
    `.workflows/orchestration/<slug>/phase-N.md` in the tracked copy.
    """
    if not needle or not recorded:
        return False
    if needle.endswith(recorded):          # the recorded path, in full
        return True
    here = Path(needle)
    return bool(slug) and here.name == Path(recorded).name and here.parent.name == slug


def index_name_for(slug):
    """The filename /analyze gives a set's plan index in the worktree.

    `force-cs-only-picker-gap` -> `FORCE_CS_ONLY_PICKER_GAP_PLAN.md`. The transform is
    exact and reversible, so matching on it cannot answer for the wrong set the way a
    bare basename could.
    """
    return slug.replace("-", "_").upper() + "_PLAN.md" if slug else None


def index_matches(needle, recorded, slug):
    """Does this path name the SET'S INDEX, rather than one phase's plan file?

    MEASURED 2026-09-25 on force-cs-only-picker-gap: `find --plan` answered
    `swarm: false` for the set's own index while answering `swarm: true` for
    `phase-3.md`. That is the dangerous direction, because the index is the path
    `spawn` writes onto every child's command line:

        /implement -f <...>/orchestration/<slug>/PLAN.md --phase 3

    so a session probing with the value it was actually handed learned it belonged to
    no swarm. Since /implement auto-lands a set's LAST phase when no coordinator owns
    it, that answer routes the final phase into merging a set whose live coordinator
    is already landing it -- two merges of one set on main. It was caught only because
    the coordinator happened to warn the child by hand, which is not a mechanism.

    Discovery must answer for the index as well as for the phase bodies. Note this is
    the OPPOSITE hazard to the basename bug `plan_matches` guards: there, too loose a
    match answered for a stranger; here, too tight a match answered for nobody. Both
    end with a session acting on a wrong answer that looked right, so the rule is the
    same -- match only what is provably this set, but match all of it.
    """
    if not needle or not recorded:
        return False
    if needle.endswith(recorded):              # the recorded path, in full
        return True
    if not slug:
        return False
    here = Path(needle)
    if here.name == Path(recorded).name and here.parent.name == slug:
        return True
    return here.name == index_name_for(slug)   # the worktree copy /analyze wrote


ADOPTED_SOURCE = re.compile(r"^>\s*Adopted from .*?Source:\s*`([^`]+)`", re.MULTILINE)
TASK_STEM = re.compile(r"^[A-Z0-9]+(?:-[A-Z0-9]+)+$")


def adopted_source(text):
    """The phase body an adopted plan copy was taken from, or None.

    /implement Step 3 does not run a phase from `.workflows/plan/<slug>/phase-N.md`; it
    copies it to `{pkg}/.workflows/plan/{TaskID}.md` under a header naming the source,
    and that copy is the plan the session implements -- so it is the path a session
    hands `find --plan`. MEASURED 2026-10-04 on trade-rules-dev-search: phase 10 asked
    `find --plan engine/.workflows/plan/P1-ENG-PLRV.md`, matched nothing, concluded
    `swarm: false` and never reported. Its ledger row had no task_id yet (the ledger is
    built before /implement mints TaskIDs), so no TaskID route could have rescued it.
    The header is the one link from the copy back to the set, and it is exact.
    """
    m = ADOPTED_SOURCE.search(text or "")
    return m.group(1).strip() if m else None


def plan_needles(needle):
    """Every path `find --plan` should try: the path itself, then what it was adopted from."""
    if not needle:
        return []
    out = [needle]
    try:
        with open(needle, encoding="utf-8") as fh:
            src = adopted_source(fh.read(4096))
    except OSError:
        src = None
    if src and src not in out:
        out.append(src)
    return out


def task_from_plan(needle):
    """`.../P1-ENG-PLRV.md` -> `P1-ENG-PLRV`: an adopted copy is named by its TaskID."""
    stem = Path(needle).stem if needle else ""
    return stem if TASK_STEM.match(stem) else None


def find_payload(ledger, ledger_file, phase_n):
    """The answer `find` prints, for a phase hit and an index hit alike."""
    phases = ledger.get("phases", [])
    out = {"swarm": True, "slug": ledger["slug"], "phase": phase_n,
           "coordinator": ledger.get("coordinator"),
           "coordinator_session_id": ledger.get("coordinator_session_id"),
           "addressing_note":
               "confirm this name is still in ListAgents before sending; names are "
               "mutable and reused, and a stale one delivers your report to a "
               "stranger. If it is gone, tell the user -- do not guess.",
           "ledger": str(ledger_file),
           "peers": [child_name("impl", ledger["slug"], p["n"])
                     for p in phases if p["n"] != phase_n]}
    if phase_n is None:
        out["phase_note"] = (
            "matched the SET'S INDEX, which names the set but not which phase you "
            "are. Pass --phase N for your own row; `peers` here lists every phase, "
            "yours included. `swarm: true` is the load-bearing half: this set has a "
            "coordinator, so do NOT land it yourself.")
    return out


def cmd_find(args):
    """Which swarm, if any, owns this plan file or TaskID -- discovery over flags.

    /do and /implement must not need a --swarm argument: a session launched by hand
    would never carry one, and then the report would silently go nowhere.
    """
    repo = main_worktree(os.getcwd())
    if not repo:
        return soft("not inside a git repository")
    root = Path(repo) / ORCH_DIR
    if not root.is_dir():
        return soft("no orchestration directory", repo=repo)
    needle = str(Path(args.plan).expanduser()) if args.plan else None
    needles = plan_needles(needle)
    tasks = {t for t in (args.task, task_from_plan(needle)) if t}
    ledgers = [(f, load(f)) for f in sorted(root.glob("*/ledger.json"))]

    # A TaskID or a phase body identifies ONE phase exactly, so it must win over an
    # index match in some other set -- hence two passes over every ledger rather than
    # one pass that takes whichever kind of hit a sorted scan reaches first.
    for ledger_file, ledger in ledgers:
        for phase in ledger.get("phases", []):
            hit = (phase.get("task_id") in tasks) or any(
                plan_matches(n, phase.get("plan"), ledger.get("slug"))
                for n in needles)
            if hit:
                print(json.dumps(find_payload(ledger, ledger_file, phase["n"]),
                                 indent=2))
                return 0

    for ledger_file, ledger in ledgers:
        if needle and index_matches(needle, ledger.get("plan"), ledger.get("slug")):
            n = getattr(args, "phase", None)
            if n is not None and not any(p.get("n") == n
                                         for p in ledger.get("phases", [])):
                n = None                       # a phase this set does not have
            print(json.dumps(find_payload(ledger, ledger_file, n), indent=2))
            return 0

    return soft("no swarm owns that", plan=args.plan, task=args.task)


TRACK_BLOCK = """
# --- swarm orchestration (added by skills/swarm/swarm.py track) ---
# An orchestrated plan set must outlive the machine that started it: another laptop
# resumes it by reading these files out of the repo. Generated scratch plans stay
# ignored above; only sets someone is actively driving live here, and the orchestrator
# prunes the phase bodies when the set lands so this stays kilobytes.
{negations}
# The runtime half -- tmux window ids, pane ids, session names -- is meaningless on
# any other machine and would conflict on every write. It never leaves this box.
.workflows/orchestration/**/.runtime.json
"""


def check_ignored(repo, path):
    """The .gitignore rule excluding `path`, or None if nothing excludes it."""
    try:
        out = subprocess.run(["git", "check-ignore", "-v", "--no-index", str(path)],
                             cwd=repo, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    rule = out.stdout.strip()
    if not rule:
        return None
    # `check-ignore -v` reports the LAST pattern that matched, and a negation matching
    # last means the path is included, not excluded. Reading any output as "ignored"
    # would make this command believe its own fix had failed.
    pattern = rule.split("\t")[0].rsplit(":", 1)[-1]
    return None if pattern.startswith("!") else rule


def cmd_track(args):
    """Make .workflows/orchestration/ tracked, whatever the repo already ignores.

    Repos ignore .workflows/ broadly and for good reason -- one of them holds 218 files
    of generated plans. Un-ignoring the lot would undo a deliberate decision, so this
    re-includes exactly the orchestration path and nothing else. Git cannot re-include
    a file whose PARENT directory is excluded, so every excluded ancestor needs its own
    negation, deepest last.
    """
    repo = main_worktree(os.getcwd())
    if not repo:
        return soft("not inside a git repository")
    probe = Path(repo) / ORCH_DIR / "probe" / "ledger.json"

    rule = check_ignored(repo, probe)
    if not rule:
        print(json.dumps({"swarm": True, "tracked": True,
                          "reason": "nothing ignores .workflows/orchestration/ already",
                          "gitignore": str(Path(repo) / ".gitignore")}, indent=2))
        return 0

    # Deepest last: git applies the last matching pattern, so `!.workflows/` must come
    # before `!.workflows/orchestration/` or the directory stays excluded.
    # Descend without un-ignoring the siblings. Git cannot re-include a file whose
    # parent directory is excluded, so each ancestor is re-included -- but a bare
    # `!.workflows/` would also start tracking todos.md and analysis_report.md, which
    # this repo ignored on purpose. Re-excluding `<ancestor>/*` right after each
    # negation reopens the door only wide enough to walk through it.
    ancestors, part = [], Path(ORCH_DIR)
    while str(part) not in (".", "/"):
        ancestors.append(str(part))
        part = part.parent
    lines = []
    for ancestor in reversed(ancestors):
        lines.append(f"!{ancestor}/")
        if ancestor != ORCH_DIR:
            lines.append(f"{ancestor}/*")
    lines.append(f"!{ORCH_DIR}/**")
    negations = "\n".join(lines)

    gitignore = Path(repo) / ".gitignore"
    existing = gitignore.read_text() if gitignore.exists() else ""
    if "swarm orchestration (added by" in existing:
        print(json.dumps({"swarm": True, "tracked": None,
                          "reason": "the swarm block is already in .gitignore",
                          "blocked_by": rule}, indent=2))
        return 0
    if args.dry_run:
        print(json.dumps({"swarm": True, "dry_run": True, "blocked_by": rule,
                          "would_append": TRACK_BLOCK.format(negations=negations),
                          "gitignore": str(gitignore)}, indent=2))
        return 0

    with open(gitignore, "a") as handle:
        if existing and not existing.endswith("\n"):
            handle.write("\n")
        handle.write(TRACK_BLOCK.format(negations=negations))

    still = check_ignored(repo, probe)
    print(json.dumps({"swarm": True, "tracked": still is None,
                      "was_blocked_by": rule, "still_blocked_by": still,
                      "gitignore": str(gitignore),
                      "appended": TRACK_BLOCK.format(negations=negations)}, indent=2))
    return 0


def cmd_launch(args):
    """Open one named Claude Code session in a new tmux window. No ledger required.

    `spawn` needs a ledger and a phase; this does not. It exists so a session can hand
    its work to a fresh session without a human retyping a command -- /analyze finishing
    at 22:30 and starting the orchestrator itself, rather than the plan sitting untouched
    until someone wakes up and pastes one line.
    """
    cwd = str(Path(args.cwd or os.getcwd()).resolve())
    if not Path(cwd).is_dir():
        return soft(f"cwd {cwd} does not exist")
    repo = args.repo or main_worktree(cwd) or cwd
    name = slugify(args.name)
    model, label, refusal = resolve_model(args.model, getattr(args, "force_model", False))
    if refusal:
        return soft(refusal, hint="pass --model sonnet, or --force-model to run it anyway")
    # A launch is anonymous unless it is given a whole identity. --kind without the set and
    # the member's id would start a session the deck cannot place, and it would look fine.
    slug, member, kind = getattr(args, "slug", None), getattr(args, "member", None), getattr(args, "kind", None)
    if kind and not (slug and member):
        return soft("--kind needs --slug and --member",
                    hint="e.g. --kind brainstorm --slug brainstorm-<launcher> --member P1-CC-A001")
    if bool(slug) != bool(member):
        return soft("--slug and --member go together: a set with no member id, or a member "
                    "with no set, arms nothing in the child")
    if slug and not kind:
        return soft("--slug/--member on a launch need --kind: a phase of a ledgered set is "
                    "started with `spawn`, which records it",
                    hint=f"--kind is one of: {', '.join(GATED_KINDS)}")
    argv = spawn_argv(name, cwd, args.prompt, args.permission_mode, model,
                      slug=slugify(slug) if slug else None, phase=slugify(member) if member else None,
                      coordinator=getattr(args, "coordinator", None), kind=kind)
    trust = ensure_trusted(cwd, repo, enabled=not args.no_trust)

    if args.dry_run:
        print(json.dumps({"swarm": True, "dry_run": True, "name": name, "cwd": cwd,
                          "model": label, "trust": trust, "prompt": args.prompt,
                          "argv": argv}, indent=2))
        return 0
    if trust.get("action") == "refused":
        return soft("would hang on the folder trust prompt", trust=trust,
                    hint=f"open it once by hand: cd {cwd} && claude")
    if not os.environ.get("TMUX"):
        return soft("not inside tmux -- cannot open a window",
                    hint=f"run this by hand: cd {cwd} && claude -n {name} "
                         f"{shlex.quote(args.prompt)}")
    existing = windows_named(name)
    if existing and not args.allow_duplicate:
        return soft(f"a window named {name!r} already exists -- refusing to launch a second",
                    existing=existing, name=name,
                    hint="THIS LAUNCH ALREADY WORKED. tmux registers the window a beat "
                         "AFTER this command returns, so an empty `tmux list-windows` "
                         "immediately after a launch is NOT a failed launch -- re-reading "
                         "it that way is what puts two sessions on one plan, each burning "
                         "a full model budget. Check the launch's own JSON instead. If you "
                         "genuinely want a second session on the same name, pass "
                         "--allow-duplicate.")
    handle = tmux(*argv[1:])
    if handle is None:
        return soft("tmux new-window failed", argv=argv)
    window, _, pane = handle.partition(" ")
    out = {"swarm": True, "launched": name, "window": window, "pane": pane.strip(), "model": label,
           "cwd": cwd, "trust": trust, "prompt": args.prompt}
    if kind:
        out["set"] = slugify(slug)
        out["member"] = slugify(member)
        out["kind"] = kind
        out["deck"] = f"/fleet shows it in this session; /fleet {slugify(slug)} from any other"
    if not args.permission_mode:
        out["warning"] = ("no --permission-mode given: an unattended session on a mode "
                          "that prompts will stop at the first prompt and wait all night")
    print(json.dumps(out, indent=2))
    return 0


def cmd_gate(args, environ=None):
    """Say where this gated session stands. The swarm-deck mod reads it off the command line.

    The deck already knows when a gated session's turn has ended; it cannot know WHY. This
    is the session's own word for it, and the only thing that separates "a proposal is
    waiting for you" from "it stopped and nobody knows why" on the launcher's band.

    It changes no file and talks to nobody: the mod's tool.call hook sees the command and
    republishes the session's row. Run anywhere else it is refused, so a phase or a person's
    own session that runs it by mistake is told, instead of believing something was recorded.
    """
    env = os.environ if environ is None else environ
    slug, member, kind = env.get("SWARM_SLUG"), env.get("SWARM_PHASE"), env.get("SWARM_KIND")
    if kind not in GATED_KINDS or not slug or not member:
        return soft("this is not a gated session, so there is no gate to mark",
                    hint="`gate` is for a session started by `launch --kind " + "|".join(GATED_KINDS) + "`")
    if args.state not in GATE_STATES[kind]:
        return soft(f"a {kind} session has no gate {args.state!r}",
                    hint="its gates are: " + ", ".join(GATE_STATES[kind]))
    print(json.dumps({"swarm": True, "gate": args.state, "set": slug, "member": member,
                      "means": GATE_STATES[kind][args.state]}, indent=2))
    return 0


# ------------------------------------------------------------------------- selftest

INDEX = """# Plan: Demo

**Slug:** branch-sort-order
**Worktree:** `/tmp/wt`
**Branch:** `feature/branch-sort-order` (base: `main` @ `abc1234`)
**Phases:** 4
**Status:** planned

## Phases

| # | Title | Satisfies | Package | Files | Depends on | Difficulty | Plan | TaskID | Card |
|---|-------|-----------|---------|-------|-----------|------------|------|--------|------|
| 1 | Serve order | R1 | `serve` | 6 | — | NORMAL | `.workflows/plan/x/phase-1.md` | — | — |
| 2 | Docs | R1 | `docs` | 4 | 1 | EASY | `.workflows/plan/x/phase-2.md` | P2-TP-A012 | — |
| 3 | Harness | R2 | `e2e` | 2 | — | NORMAL | `.workflows/plan/x/phase-3.md` | — | — |
| 4 | Wire up | R1, R2 | `serve` | 3 | 2, 3 | HARD | `.workflows/plan/x/phase-4.md` | — | — |

## Rollback
"""

# The same index as /analyze writes it since EARS criteria (2026-11-11): an R table and,
# beneath it, an Acceptance Criteria table under ## Requirements, both ahead of the phase
# table. Neither may be read as phases -- the R table's header does not start with `#`,
# the criteria rows start `R1.1`, not a number -- and Satisfies stays R-level.
REQUIREMENTS = """## Requirements

| ID | What the user asked for (verbatim) | Phases |
|---|---|---|
| R1 | sort the branch list by last commit | 1, 2, 4 |
| R2 | an e2e harness that proves it | 3, 4 |

### Acceptance Criteria

| ID | Pattern | Criterion | Phases | Journeys |
|---|---|---|---|---|
| R1.1 | event | WHEN the branch list loads THE SYSTEM SHALL order it by last commit, newest first | 1, 4 | P1.J1, P4.J1 |
| R1.2 | ubiquitous | THE SYSTEM SHALL document the order in the README | 2 | P2.J1 |
| R2.1 | unwanted | IF a branch has no commits THEN THE SYSTEM SHALL list it last | 3, 4 | P3.J1, P4.J2 |

"""

INDEX_EARS = INDEX.replace("## Phases\n", REQUIREMENTS + "## Phases\n", 1)

# An index planned before EARS criteria: the R table alone, under its old header, and no
# Acceptance Criteria table. It must parse exactly as it always did.
INDEX_LEGACY = INDEX.replace("## Phases\n", """## Requirements

| ID | What the user asked for | Phases |
|---|---|---|
| R1 | sort the branch list by last commit | 1, 2, 4 |
| R2 | an e2e harness that proves it | 3, 4 |

## Phases
""", 1)


def selftest():
    import tempfile

    failures = []

    def eq(label, got, want):
        if got != want:
            failures.append(f"{label}: got {got!r}, want {want!r}")

    meta, phases = parse_index(INDEX)
    eq("slug", meta["slug"], "branch-sort-order")
    eq("branch keeps only the ref", meta["branch"], "feature/branch-sort-order")
    eq("a bare ref needs no backticks", _ref("main @ abc1234"), "main")
    eq("worktree path survives", meta["worktree"], "/tmp/wt")
    eq("four phases", len(phases), 4)
    eq("em dash is no dependency", phases[0]["depends_on"], [])
    eq("one dependency", phases[1]["depends_on"], [1])
    eq("two dependencies", phases[3]["depends_on"], [2, 3])
    eq("em dash is not a TaskID", phases[0]["task_id"], None)
    eq("a real TaskID survives", phases[1]["task_id"], "P2-TP-A012")
    eq("multi-R", phases[3]["satisfies"], ["R1", "R2"])
    eq("difficulty", phases[3]["difficulty"], "HARD")

    # --- EARS acceptance criteria are invisible to the phase parse (R5.1, R5.3) ------
    # Each fixture is first checked to really carry what it claims, so a template edit
    # that makes a .replace() above match nothing fails here instead of passing vacuously.
    eq("the EARS fixture carries a criteria table",
       "### Acceptance Criteria" in INDEX_EARS and "| R1.1 | event |" in INDEX_EARS, True)
    eq("an Acceptance Criteria table changes no phase", parse_index(INDEX_EARS),
       parse_index(INDEX))
    eq("the legacy fixture carries an R table and no criteria table",
       "| R1 | sort" in INDEX_LEGACY and "### Acceptance Criteria" not in INDEX_LEGACY, True)
    eq("a legacy index parses as before", parse_index(INDEX_LEGACY), parse_index(INDEX))
    strayed = INDEX_EARS.replace("| Wire up | R1, R2 |", "| Wire up | R1.1, R1.2, R2.1 |")
    eq("the stray-criteria fixture differs", strayed != INDEX_EARS, True)
    eq("criterion ids in Satisfies stay R-level and deduplicated",
       parse_index(strayed)[1][3]["satisfies"], ["R1", "R2"])
    eq("_ids: a criterion id is its R", _ids("R2.1"), ["R2"])
    eq("_ids: two criteria of one R are one R", _ids("R2.1, R2.2"), ["R2"])
    eq("_ids: first-seen order is kept", _ids("R3, R1.2, R3.1, R1"), ["R3", "R1"])
    eq("_ids: R12.1 is R12, not R1", _ids("R12.1"), ["R12"])
    eq("_ids: an em dash is no requirement", _ids("—"), [])

    # A column added in the middle must not shift the parse -- this is why the header
    # is read by name. Same table, one extra column before Depends on.
    shifted = INDEX.replace("| Files | Depends on |", "| Files | Risk | Depends on |")
    shifted = re.sub(r"\| (\d) \| ([^|]+)\| (R[^|]*)\| ([^|]+)\| (\d+) \|",
                     r"| \1 | \2| \3| \4| \5 | low |", shifted)
    _, moved = parse_index(shifted)
    eq("a new column does not shift depends_on", [p["depends_on"] for p in moved],
       [[], [1], [], [2, 3]])

    ledger = {"phases": phases}
    eq("waves", [w.get("phases") for w in waves(ledger)], [[1, 3], [2], [4]])
    eq("both roots are runnable at once", runnable(ledger), [1, 3])

    phases[0]["status"] = "done"
    eq("finishing 1 unblocks 2", runnable(ledger), [2, 3])
    phases[2]["status"] = "failed"
    eq("a failure does not block its sibling", runnable(ledger), [2])
    eq("but it strands everything downstream", stalled(ledger), [4])
    phases[0]["integrated"] = False
    eq("a done dependency still on its own branch holds its dependents back",
       runnable(ledger), [])
    phases[0].pop("integrated")

    # A `failed` mark is a verdict; git cannot overturn it. Deriving it to `pending`
    # (no commit) or `done` (commit on the branch) un-stalled its dependents.
    marked = {"branch": "feature/nope", "phases": [
        {"n": 1, "status": "failed", "commit": None, "depends_on": [], "task_id": None}]}
    eq("verify never derives a failed phase away", verify("/nonexistent-repo", marked), [])
    eq("and stamps it failed", marked["phases"][0]["derived"], "failed")

    # Isolated mode, in a real repo: a phase commit on `phase-<N>-<slug>` is finished but
    # not integrated -- not pending (that respawns it) and not landable (that ships
    # a set branch without it).
    with tempfile.TemporaryDirectory() as tmp:
        def sh(*a):
            subprocess.run(("git",) + a, cwd=tmp, capture_output=True, check=True)
        sh("init", "-q", "-b", "main")
        sh("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
           "-m", "base")
        sh("branch", "feature/iso")
        sh("checkout", "-q", "-b", "phase-1-iso")
        sh("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
           "-m", "phase 1")
        sha = git("rev-parse", "HEAD", cwd=tmp)
        iso = {"slug": "iso", "branch": "feature/iso", "phases": [
            {"n": 1, "status": "done", "commit": sha, "depends_on": [], "task_id": None},
            {"n": 2, "status": "pending", "commit": None, "depends_on": [1],
             "task_id": None}]}
        eq("an unintegrated phase keeps its done", verify(tmp, iso), [])
        eq("but is stamped not integrated", iso["phases"][0]["integrated"], False)
        eq("so its dependent is not runnable yet", runnable(iso), [])
        eq("and the set is not landable", any("not integrated" in b
                                               for b in landable(tmp, iso)), True)
        eq("cleanup finds the phase branch", [n for n, _ in phase_worktrees(tmp, "iso")],
           ["phase-1-iso"])
        eq("and no other set's", phase_worktrees(tmp, "other"), [])
        sh("checkout", "-q", "feature/iso")
        sh("merge", "-q", "--ff-only", "phase-1-iso")
        eq("once integrated it is done and integrated", verify(tmp, iso), [])
        eq("integrated", iso["phases"][0]["integrated"], True)
        eq("and its dependent runs", runnable(iso), [2])

    # --- discovery must answer for the index, not only for the phase bodies -------
    # Both directions are failures with the same shape: a session acting on a wrong
    # answer that looked right. Too loose matched a stranger's set (the basename bug);
    # too tight matched nobody, and a last phase then auto-landed a set that already
    # had a live coordinator landing it.
    idx = "/repo/.workflows/orchestration/branch-sort-order/PLAN.md"
    body = "/repo/.workflows/orchestration/branch-sort-order/phase-2.md"
    eq("index filename transform", index_name_for("branch-sort-order"),
       "BRANCH_SORT_ORDER_PLAN.md")
    eq("a phase body still matches as a phase body",
       plan_matches(body, body, "branch-sort-order"), True)
    eq("the index is not a phase body",
       plan_matches(idx, body, "branch-sort-order"), False)
    eq("the index matches the index",
       index_matches(idx, idx, "branch-sort-order"), True)
    eq("the worktree copy /analyze wrote matches too",
       index_matches("/wt/BRANCH_SORT_ORDER_PLAN.md", idx, "branch-sort-order"), True)
    eq("a phase body is not the index",
       index_matches(body, idx, "branch-sort-order"), False)
    eq("another set's index does not match",
       index_matches("/repo/.workflows/orchestration/other-set/PLAN.md", idx,
                     "branch-sort-order"), False)
    eq("a bare PLAN.md in a stranger's directory does not match",
       index_matches("/somewhere/else/PLAN.md", idx, "branch-sort-order"), False)
    eq("no slug, no basename fallback",
       index_matches("/somewhere/else/PLAN.md", idx, None), False)

    # --- an adopted copy must lead back to its phase ----------------------------------
    # /implement runs a phase from `{pkg}/.workflows/plan/{TaskID}.md`, not from the
    # set's phase body; a phase that probed with that path found no swarm and never
    # reported (trade-rules-dev-search phase 10).
    adopted = ("> Adopted from `BRANCH_SORT_ORDER_PLAN.md` phase 2. Source: "
               "`.workflows/plan/branch-sort-order/phase-2.md`.\n"
               "> Written and reconciled by /analyze — edit the source, not this copy.\n\n"
               "# Phase 2: Docs\n")
    eq("the adoption header names the source", adopted_source(adopted),
       ".workflows/plan/branch-sort-order/phase-2.md")
    eq("the source matches the ledger's phase body",
       plan_matches(adopted_source(adopted), ".workflows/plan/branch-sort-order/phase-2.md",
                    "branch-sort-order"), True)
    eq("a plan with no header has no source", adopted_source("# Phase 2: Docs\n"), None)
    eq("a Source: in prose is not a header",
       adopted_source("we said Source: `x/phase-1.md` once\n"), None)
    eq("an adopted copy is named by its TaskID",
       task_from_plan("/wt/engine/.workflows/plan/P1-ENG-PLRV.md"), "P1-ENG-PLRV")
    eq("a phase body is not a TaskID", task_from_plan("/wt/.workflows/plan/x/phase-2.md"),
       None)
    eq("the index is not a TaskID", task_from_plan("/wt/BRANCH_SORT_ORDER_PLAN.md"), None)
    eq("no plan, no TaskID", task_from_plan(None), None)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "P2-TP-A012.md"
        copy.write_text(adopted, encoding="utf-8")
        eq("plan_needles reads the copy and adds its source", plan_needles(str(copy)),
           [str(copy), ".workflows/plan/branch-sort-order/phase-2.md"])
        eq("a missing file is only itself", plan_needles(str(Path(tmp) / "gone.md")),
           [str(Path(tmp) / "gone.md")])

    fixture = {"slug": "branch-sort-order", "coordinator": "orch-branch-sort-order",
               "phases": [{"n": 1}, {"n": 2}, {"n": 3}]}
    eq("an index hit still names the coordinator",
       find_payload(fixture, "/l", None)["coordinator"], "orch-branch-sort-order")
    eq("an index hit with no phase is still swarm: true",
       find_payload(fixture, "/l", None)["swarm"], True)
    eq("peers with no phase lists every phase",
       find_payload(fixture, "/l", None)["peers"],
       ["impl-branch-sort-order-p1", "impl-branch-sort-order-p2",
        "impl-branch-sort-order-p3"])
    eq("peers with a phase excludes only that phase",
       find_payload(fixture, "/l", 2)["peers"],
       ["impl-branch-sort-order-p1", "impl-branch-sort-order-p3"])
    eq("a phase hit carries no index caveat",
       "phase_note" in find_payload(fixture, "/l", 2), False)

    cyclic = {"phases": [{"n": 1, "depends_on": [2], "status": "pending"},
                         {"n": 2, "depends_on": [1], "status": "pending"}]}
    eq("a cycle is reported, not looped on", waves(cyclic)[-1].get("cycle"), [1, 2])

    eq("child name", child_name("impl", "branch-sort-order", 2),
       "impl-branch-sort-order-p2")
    long = child_name("impl", "x" * 90, 12)
    eq("a long slug is truncated, never the phase", long.endswith("-p12"), True)
    eq("and stays addressable", len(long) <= MAX_NAME, True)

    argv = spawn_argv("impl-x-p1", "/tmp", "/implement -f P.md --phase 1",
                      permission_mode="acceptEdits")
    eq("detached so it does not steal the coordinator's focus", "-d" in argv, True)
    eq("names the session at launch", "-n" in argv, True)
    eq("the pane outlives claude", "exec ${SHELL:-/bin/sh}" in argv[-1], True)
    eq("the prompt is quoted, not concatenated",
       "'/implement -f P.md --phase 1'" in argv[-1], True)
    eq("permission mode is passed through", "--permission-mode acceptEdits" in argv[-1],
       True)
    eq("every thread pool is capped at 1 by default",
       [a for a in spawn_argv("n", "/tmp", "p", environ={}) if "=" in a and "_THREADS" in a],
       [f"{v}=1" for v in THREAD_CAPS if "THREADS" in v])
    eq("the veclib cap too", "VECLIB_MAXIMUM_THREADS=1" in spawn_argv("n", "/tmp", "p",
                                                                     environ={}), True)
    eq("an explicit value in the coordinator is forwarded, not overridden",
       "OMP_NUM_THREADS=4" in spawn_argv("n", "/tmp", "p", environ={"OMP_NUM_THREADS": "4"}),
       True)
    eq("every cap is a tmux -e pair", thread_cap_env({}).count("-e"), len(THREAD_CAPS))
    eq("the command stays last, after the env flags",
       spawn_argv("n", "/tmp", "p", environ={})[-1].startswith(OWN_SCOPE + "in_scope claude -n n"), True)

    # A child learns which phase it is from its environment, because the swarm-deck
    # mod has to arm its no-ask guard before the first prompt -- see identity_env.
    ident = spawn_argv("n", "/tmp", "p", environ={}, slug="write-gate", phase=2,
                       coordinator="impl-write-gate")
    eq("a child is told its set", "SWARM_SLUG=write-gate" in ident, True)
    eq("and its phase", "SWARM_PHASE=2" in ident, True)
    eq("and who to report to", "SWARM_COORDINATOR=impl-write-gate" in ident, True)
    eq("phase 0 is a phase, not a missing one",
       "SWARM_PHASE=0" in spawn_argv("n", "/tmp", "p", environ={}, slug="s", phase=0),
       True)
    eq("an unidentified session gets no SWARM_ pair at all",
       [a for a in spawn_argv("n", "/tmp", "p", environ={}) if a.startswith("SWARM_")],
       [])
    eq("a slug with no phase arms nothing rather than half-arming the guard",
       [a for a in spawn_argv("n", "/tmp", "p", environ={}, slug="s") if "SWARM_" in a],
       [])
    eq("the coordinator is optional, the identity is not",
       [a for a in identity_env("s", 1) if a != "-e"],
       ["SWARM_SLUG=s", "SWARM_PHASE=1"])

    # A gated member carries its kind; a phase never does, and an unknown kind is dropped.
    eq("a gated member is told its kind",
       [a for a in identity_env("bs", "P1-CC-A001", kind="brainstorm") if a != "-e"],
       ["SWARM_SLUG=bs", "SWARM_PHASE=P1-CC-A001", "SWARM_KIND=brainstorm"])
    eq("a token-maxxing worker is told its kind",
       [a for a in identity_env("tm", "db-backup", kind="tokenmax") if a != "-e"],
       ["SWARM_SLUG=tm", "SWARM_PHASE=db-backup", "SWARM_KIND=tokenmax"])
    eq("a member is told its permission mode, for the deck to reopen it in",
       [a for a in spawn_argv("n", "/tmp", "p", "bypassPermissions", environ={}, slug="tm", phase="x",
                              kind="tokenmax") if a.startswith("SWARM_MODE")],
       ["SWARM_MODE=bypassPermissions"])
    eq("each kind has its own gates, and no word means two things",
       len({w for g in GATE_STATES.values() for w in g}), sum(len(g) for g in GATE_STATES.values()))
    eq("a phase carries no kind", [a for a in identity_env("s", 1) if "KIND" in a], [])
    eq("an unknown kind is not passed on",
       [a for a in identity_env("s", 1, kind="whatever") if "KIND" in a], [])
    eq("a kind with no identity arms nothing", identity_env(None, None, kind="brainstorm"), [])
    eq("a TaskID survives as a member id, case and all", slugify("P1-CC-A001"), "P1-CC-A001")

    # The parent's session id travels to the child so mcp-notes can draw an exact
    # parent link instead of guessing one from names -- see parent_env.
    sid = "d5c27d87-c38b-4fb8-83b5-1b1afaa5991f"
    parented = spawn_argv("n", "/tmp", "p", environ={"CLAUDE_CODE_SESSION_ID": sid})
    eq("a child is told who spawned it",
       f"{PARENT_SESSION_VAR}={sid}" in parented, True)
    eq("the parent id is a tmux -e pair",
       parented[parented.index(f"{PARENT_SESSION_VAR}={sid}") - 1], "-e")
    eq("the command still stays last", parented[-1].startswith(OWN_SCOPE + "in_scope claude -n n"), True)
    eq("no session id, no parent pair",
       [a for a in spawn_argv("n", "/tmp", "p", environ={}) if "CC_PARENT" in a], [])
    eq("a blank session id is no session id",
       parent_env({"CLAUDE_CODE_SESSION_ID": "   "}), [])
    eq("surrounding whitespace is not part of the id",
       parent_env({"CLAUDE_CODE_SESSION_ID": f" {sid}\n"}),
       ["-e", f"{PARENT_SESSION_VAR}={sid}"])
    eq("a swarm phase gets both its identity and its parent",
       [a for a in spawn_argv("n", "/tmp", "p", slug="s", phase=1,
                              environ={"CLAUDE_CODE_SESSION_ID": sid})
        if a.startswith(("SWARM_", "CC_PARENT"))],
       ["SWARM_SLUG=s", "SWARM_PHASE=1", f"{PARENT_SESSION_VAR}={sid}"])

    # The plan a child is handed must exist: the recorded path is only a first guess.
    with tempfile.TemporaryDirectory() as tmp:
        repo_dir, wt = Path(tmp) / "repo", Path(tmp) / "wt"
        durable = orch_dir(repo_dir, "branch-sort-order") / "PLAN.md"
        durable.parent.mkdir(parents=True)
        wt.mkdir()
        gone = {"plan": str(wt / ORCH_DIR / "branch-sort-order" / "PLAN.md")}
        eq("a recorded plan that is gone and nothing else exists -> None",
           spawn_plan(gone, repo_dir, "branch-sort-order", wt), None)
        durable.write_text("x")
        eq("falls back to the durable copy beside the ledger",
           spawn_plan(gone, repo_dir, "branch-sort-order", wt), str(durable))
        (wt / "BRANCH_SORT_ORDER_PLAN.md").write_text("x")
        eq("prefers the worktree's own index over the durable copy",
           spawn_plan(gone, repo_dir, "branch-sort-order", wt),
           str(wt / "BRANCH_SORT_ORDER_PLAN.md"))
        eq("a recorded plan that exists wins",
           spawn_plan({"plan": str(durable)}, repo_dir, "branch-sort-order", wt),
           str(durable))
        # Since 2026-10-09 /analyze files the index under docs/plans/ in a repo that
        # has a docs/ tree. Without this candidate the worktree guess sees nothing and
        # the child is handed the durable copy -- or, with no durable copy, nothing.
        docs_idx = wt / "docs" / "plans" / "BRANCH_SORT_ORDER_PLAN.md"
        docs_idx.parent.mkdir(parents=True)
        docs_idx.write_text("x")
        eq("prefers docs/plans/ over a root index left by an older set",
           spawn_plan(gone, repo_dir, "branch-sort-order", wt), str(docs_idx))
        (wt / "BRANCH_SORT_ORDER_PLAN.md").unlink()
        eq("finds the docs/plans/ index when the root holds none",
           spawn_plan(gone, repo_dir, "branch-sort-order", wt), str(docs_idx))
        # Since 2026-11-04 the index lives in .workflows/plan/, beside the phase bodies.
        wf_idx = wt / ".workflows" / "plan" / "BRANCH_SORT_ORDER_PLAN.md"
        wf_idx.parent.mkdir(parents=True)
        wf_idx.write_text("x")
        eq("prefers .workflows/plan/ over a docs/plans/ index left by an older set",
           spawn_plan(gone, repo_dir, "branch-sort-order", wt), str(wf_idx))

    # Reaping. The gate is the ledger backed by git, never what the pane looks like:
    # a claude that finished its phase sits at an idle prompt rather than exiting.
    mine = {"name": "impl-x-p2", "window": "@7", "pane": "%9",
            "machine": os.uname().nodename}
    empty = {"branch": None, "phases": []}
    eq("nothing recorded, nothing to close",
       reap_verdict({"n": 2, "status": "done"}, None, "/nonexistent", empty)[0], False)
    eq("a running phase keeps its window",
       reap_verdict({"n": 2, "status": "running"}, mine, "/nonexistent", empty)[0], False)
    eq("--force closes it anyway",
       reap_verdict({"n": 2, "status": "running"}, mine, "/nonexistent", empty,
                    force=True)[0], True)
    eq("a done phase with nothing to check against is closed",
       reap_verdict({"n": 2, "status": "done"}, mine, "/nonexistent", empty)[0], True)
    eq("a failure stays on screen by default",
       reap_verdict({"n": 2, "status": "failed"}, mine, "/nonexistent", empty)[0], False)
    eq("until asked for by name",
       reap_verdict({"n": 2, "status": "failed"}, mine, "/nonexistent", empty,
                    include_failed=True)[0], True)
    eq("another machine closes its own windows",
       reap_verdict({"n": 2, "status": "done"}, dict(mine, machine="somewhere-else"),
                    "/nonexistent", empty)[0], False)
    eq("reaping twice is not an error, it is a no-op",
       reap_verdict({"n": 2, "status": "done"}, dict(mine, reaped_at=now()),
                    "/nonexistent", empty)[0], False)
    # The one that protects shipped work: `done` is a claim until git agrees with it.
    eq("a done phase whose commit is not on the branch keeps its window",
       reap_verdict({"n": 2, "status": "done", "commit": "f" * 40}, mine,
                    "/nonexistent-repo", {"branch": "feature/x"})[0], False)
    eq("no swarm, no reaping -- and still not an error", cmd_reap(argparse.Namespace(
        slug="no-such-slug-selftest", phase=None, all=False, include_failed=False,
        force=False, no_log=False, dry_run=True)), 0)

    eq("launch needs no ledger", cmd_launch(argparse.Namespace(
        name="orch-x", prompt="/analyze-orchestrator -f P.md", cwd="/nonexistent-dir",
        repo=None, permission_mode=None, model=None, no_trust=True, dry_run=True)), 0)

    # The cross-machine hazard, in one assertion: a ledger that says `done` must
    # survive a clone that cannot see the commit yet.
    unknown = {"phases": [{"n": 1, "status": "done", "commit": "deadbeef" * 5,
                           "depends_on": [], "task_id": None}],
               "branch": "feature/nope"}
    eq("an unfetched commit never downgrades a landed phase",
       verify("/nonexistent-repo", unknown), [])
    eq("and the phase keeps its status", unknown["phases"][0]["status"], "done")

    # Trust is propagated, never invented: an untrusted repo must refuse rather than
    # mark itself trusted, because that prompt is the user's decision to make.
    eq("an unknown path under an untrusted repo is refused",
       ensure_trusted("/nonexistent/wt", "/nonexistent/repo")["action"] in
       ("refused", "no ~/.claude.json to read"), True)
    eq("--no-trust never writes",
       ensure_trusted("/nonexistent/wt", "/nonexistent/repo", enabled=False)["action"]
       in ("left alone (--no-trust)", "no ~/.claude.json to read"), True)

    # Landing. The gate is the DERIVED status, not the ledger's word -- a phase whose
    # commit is not on the branch is a claim, and merging on a claim ships nothing.
    claimed = {"branch": "feature/nope", "phases": [
        {"n": 1, "status": "done", "commit": "a" * 40, "depends_on": [], "task_id": None},
        {"n": 2, "status": "running", "commit": None, "depends_on": [1], "task_id": None}]}
    blockers = landable("/nonexistent-repo", claimed)
    eq("a phase that is not done blocks the landing",
       any("phase 2" in b for b in blockers), True)
    eq("an unfetched done is not held against it",
       any("phase 1" in b for b in blockers), False)
    eq("a ledger with no branch cannot be merged",
       any("no branch" in b for b in landable("/nonexistent-repo", {"phases": []})), True)

    # The guard that makes cleanup safe to run unattended: it deletes the directory the
    # session may be standing in, so standing in it is a refusal, not a crash.
    eq("cwd inside the worktree is a refusal", inside("/tmp/wt/pkg/x", "/tmp/wt"), True)
    eq("a sibling path is not inside it", inside("/tmp/wt-other", "/tmp/wt"), False)
    eq("no worktree recorded, nothing to be inside", inside("/tmp/x", None), False)

    # Two branches off one base can each mint a 0004. Different filenames, so git sees
    # no conflict -- and a migrator that only applies entries newer than the last
    # applied row skips it, exits 0, and the table never exists.
    survey = migration_survey("/nonexistent-repo", "origin/main", "feature/x")
    eq("no repo, no migrations, no exception", survey["collisions"], [])
    eq("a numbered migration is recognised",
       bool(MIGRATION_NUM.match("0004_add_nina_tuning.sql")), True)
    eq("drizzle, alembic and supabase all match",
       [bool(MIGRATION_DIR.search(p)) for p in
        ("db/migrations/0004_x.sql", "alembic/migrations/0004_x.py",
         "supabase/migrations/0004_x.sql", "src/migrate/0004_x.go",
         "docs/migrating.md")], [True, True, True, True, False])
    eq("a drizzle-kit out folder counts, its meta bookkeeping does not",
       [is_migration(p, {"drizzle"}) for p in
        ("drizzle/0015_session_forks.sql", "drizzle/meta/0015_snapshot.json",
         "drizzle/meta/_journal.json", "drizzle.config.ts", "src/db/schema.ts")],
       [True, False, False, False, False])
    eq("without a drizzle config, a bare drizzle/ folder is not assumed",
       is_migration("drizzle/0015_x.sql", set()), False)

    eq("landing a set that has no ledger is a soft no", cmd_land(argparse.Namespace(
        slug="no-such-slug-selftest", step="check", message=None, retries=3,
        keep_remote=False, force=False, dry_run=True)), 0)

    eq("a missing plan is a soft no", cmd_init(argparse.Namespace(
        plan="/nonexistent/NOPE_PLAN.md", slug=None, coordinator=None,
        coordinator_session_id=None)), 0)

    # quota economy: the mod's file decides; a missing, stale or odd file is the normal rules
    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    with tempfile.TemporaryDirectory() as tmp:
        qpath = Path(tmp) / "quota.json"

        def write_quota(**kw):
            qpath.write_text(json.dumps(dict(
                {"seven_day": 91, "threshold": 85, "economy": True, "resetsAt": None, "at": now_ms},
                **kw)))

        eq("no quota file: normal rules", resolve_model(None, path=qpath, now_ms=now_ms),
           (None, None, None))
        write_quota()
        eq("economy, unnamed: sonnet with the percentage",
           resolve_model(None, path=qpath, now_ms=now_ms),
           ("sonnet", "sonnet (quota economy 91%)", None))
        eq("economy, haiku kept", resolve_model("haiku", path=qpath, now_ms=now_ms),
           ("haiku", "haiku", None))
        eq("economy, sonnet kept", resolve_model("sonnet", path=qpath, now_ms=now_ms),
           ("sonnet", "sonnet", None))
        r = resolve_model("opus", path=qpath, now_ms=now_ms)
        eq("economy, opus refused", (r[0], r[1], r[2] is not None), (None, None, True))
        r = resolve_model("fable", path=qpath, now_ms=now_ms)
        eq("economy, fable refused", (r[0], r[1], r[2] is not None), (None, None, True))
        eq("economy, opus forced through", resolve_model("opus", True, path=qpath, now_ms=now_ms),
           ("opus", "opus", None))
        write_quota(at=now_ms - QUOTA_FRESH_MS - 1000)
        eq("stale reading: normal rules", resolve_model(None, path=qpath, now_ms=now_ms),
           (None, None, None))
        write_quota(economy=False)
        eq("economy false: opus untouched", resolve_model("opus", path=qpath, now_ms=now_ms),
           ("opus", "opus", None))
        qpath.write_text("{ not json")
        eq("unreadable file: normal rules", resolve_model("opus", path=qpath, now_ms=now_ms),
           ("opus", "opus", None))

    # watch: durations, the Bash wrapper, and which readings page the coordinator.
    eq("5m", parse_duration("5m"), 300)
    eq("bare seconds", parse_duration("90"), 90)
    eq("1h", parse_duration("1h"), 3600)
    eq("junk", parse_duration("soon"), None)
    eq("zero is no limit", parse_duration("0"), None)
    wrapped = ("/usr/bin/zsh -c source /home/u/.claude/shell-snapshots/snapshot-zsh-1.sh "
               "2>/dev/null || true && eval 'pytest -q tests/' && pwd -P >| /tmp/claude-1-cwd")
    eq("the wrapper is peeled", shell_command(wrapped), "pytest -q tests/")
    table = {10: (1, 900, "bash"), 11: (10, 900, "claude -n impl-x-p4"),
             12: (11, 400, wrapped), 13: (12, 399, "python -m pytest"),
             14: (11, 900, "node mcp-server.js"),
             15: (11, 30, wrapped.replace("pytest -q tests/", "git push"))}
    found = pane_shells(10, table)
    eq("tool calls only, outermost, oldest first", [s["pid"] for s in found], [12, 15])
    seed = {"4": {"status": "spawned", "derived": "pending", "commit": None, "window": "@1",
                  "shells": [{"pid": 12, "seconds": 290, "command": "pytest"}]}}
    eq("first reading seeds", watch_events(None, seed, 300), [])
    crossed = {"4": dict(seed["4"], shells=[{"pid": 12, "seconds": 305, "command": "pytest"}])}
    ev = watch_events(seed, crossed, 300)
    eq("a shell crossing the line pages once", (len(ev), ev[0][:21] if ev else None),
       (1, "SHELL phase 4: runnin"))
    eq("and not again inside the same step", watch_events(crossed, crossed, 300), [])
    done = {"4": dict(crossed["4"], status="done", derived="done", commit="abc12345", shells=[])}
    ev = watch_events(crossed, done, 300)
    eq("a finished phase is an ACT line", any(e.startswith("ACT phase 4 is done at abc12345")
                                              for e in ev), True)
    eq("the long shell's return is said", any("returned after" in e for e in ev), True)
    eq("all terminal says land", ev[-1], "ACT every phase is terminal: land the set (Step 5)")
    gone = {"4": dict(seed["4"], window=None, shells=[])}
    eq("a window closing on unfinished work is an ACT line",
       any("window closed but it is not done" in e for e in watch_events(seed, gone, 300)), True)

    # watch: is a long shell moving? (carry_progress, shell_label)
    a = {"4": {"status": "spawned", "derived": "pending", "commit": None, "window": "@1",
               "shells": [{"pid": 12, "seconds": 400, "command": "npm run test:int",
                           "cpu": 10, "kids": [13]}]}}
    a = carry_progress(None, a, 1000.0)
    b = {"4": dict(a["4"], shells=[dict(a["4"]["shells"][0], cpu=10, kids=[13])])}
    b = carry_progress(a, b, 1300.0)
    eq("no CPU, no new process: progress time kept", b["4"]["shells"][0]["progress_at"], 1000.0)
    eq("five quiet minutes is idle-hung", shell_label(b["4"]["shells"][0], 1300.0, 180)[:9],
       "idle-hung")
    c = {"4": dict(a["4"], shells=[dict(a["4"]["shells"][0], cpu=10, kids=[13, 99])])}
    c = carry_progress(b, c, 1310.0)
    # The self-matching pgrep loop: a fresh `sleep` and `pgrep` every tick, a sliver of CPU.
    loop = "/usr/bin/zsh -c until [ -z \"$(pgrep -f vitest)\" ]; do sleep 10; done"
    tick = {70: (1, 600, loop), 71: (70, 3, "sleep 10"), 72: (70, 0, "pgrep -f vitest")}
    cpu0, kids0 = tree_sample(70, tick, {70: 1})
    eq("pollers are not work", kids0, [])
    s0 = {"2": {"status": "spawned", "derived": "pending", "commit": None, "window": "@2",
                "shells": [{"pid": 70, "seconds": 600, "command": loop, "cpu": cpu0,
                            "kids": kids0}]}}
    s0 = carry_progress(None, s0, 0.0)
    tick2 = {70: (1, 900, loop), 73: (70, 1, "sleep 10")}
    cpu1, kids1 = tree_sample(70, tick2, {70: 2})
    s1 = {"2": dict(s0["2"], shells=[dict(s0["2"]["shells"][0], seconds=900, cpu=cpu1,
                                          kids=kids1)])}
    s1 = carry_progress(s0, s1, 300.0)
    eq("a self-matching pgrep loop reads idle-hung, not progressing",
       shell_label(s1["2"]["shells"][0], 300.0, 180)[:9], "idle-hung")
    eq("a new worker is progress", shell_label(c["4"]["shells"][0], 1310.0, 180), "progressing")
    eq("a DB probe answer wins", shell_label(c["4"]["shells"][0], 1310.0, 180, "pid 9 blocked"),
       "waiting on DB: pid 9 blocked")
    under = {"4": dict(a["4"], shells=[dict(a["4"]["shells"][0], seconds=290)])}
    ev = watch_events(under, {"4": dict(b["4"], shells=[dict(b["4"]["shells"][0], seconds=305)])},
                      300, lambda n, sh: "progressing")
    eq("the SHELL line carries the label", any("[progressing]" in e for e in ev), True)

    # watch: one page per long shell, then only news (MEASURED 2026-11-13: 5m and 10m lines
    # for the same progressing pytest, each one a coordinator turn that changed nothing)
    def at(seconds, **extra):
        return {"4": {"status": "spawned", "derived": "pending", "commit": None, "window": "@1",
                      "shells": [dict({"pid": 12, "seconds": seconds, "command": "pytest"},
                                      **extra)]}}
    says = {"label": "progressing"}
    lab = lambda n, sh: says["label"]                                    # noqa: E731
    r0 = at(290)
    r1 = at(305)
    eq("5m pages", len(watch_events(r0, r1, 300, lab)), 1)
    r2 = at(605)
    eq("10m of the same progressing shell does not", watch_events(r1, r2, 300, lab), [])
    says["label"] = "idle-hung (no CPU or new processes for 3m05s)"
    r3 = at(700)
    ev = watch_events(r2, r3, 300, lab)
    eq("a shell that stops moving pages at once", (len(ev), "[idle-hung" in (ev or [""])[0]),
       (1, True))
    says["label"] = "idle-hung (no CPU or new processes for 4m00s)"
    r4 = at(755)
    eq("and the same state a minute on does not", watch_events(r3, r4, 300, lab), [])
    r5 = at(1805)
    eq("thirty minutes pages again whatever the state", len(watch_events(r4, r5, 300, lab)), 1)
    eq("a watch armed on an old shell does not page for it",
       watch_events(at(700), at(710), 300, lab), [])
    eq("the kind of a label drops its numbers", (shell_kind("idle-hung (no CPU for 3m05s)"),
       shell_kind("waiting on DB: pid 9 blocked"), shell_kind("progressing"), shell_kind(None)),
       ("idle-hung", "waiting on DB", "progressing", None))

    # watch: the heartbeat the deck reads, so one of the two speaks about a shell, not both
    with tempfile.TemporaryDirectory() as tmp:
        beat = Path(tmp) / ".runtime.json"
        beat.write_text(json.dumps({"sessions": {"4": {"name": "impl-x-p4"}}}))
        eq("the first beat is written", watch_beat(beat, 1000.0, 10.0, None), 1000.0)
        got = json.loads(beat.read_text())
        eq("with who and how often", (got["watch"]["at"], got["watch"]["interval"],
                                      got["watch"]["pid"] == os.getpid()), (1000.0, 10.0, True))
        eq("and the sessions beside it are kept", got["sessions"], {"4": {"name": "impl-x-p4"}})
        eq("not rewritten every tick", watch_beat(beat, 1010.0, 10.0, 1000.0), 1000.0)
        eq("but refreshed within the half minute", watch_beat(beat, 1031.0, 10.0, 1000.0), 1031.0)
        watch_beat(beat, None, 10.0, 1031.0)
        eq("a watch that ends says so", "watch" in json.loads(beat.read_text()), False)

    # watch: two sessions on one resource (resource_users, contention, queue_lines)
    decl = {"pg": {"match": ["test:int"], "isolate": "none", "max_concurrent": None,
                   "probe": None, "notes": ""},
            "iso": {"match": ["test-iso"], "isolate": "per-checkout", "max_concurrent": None,
                    "probe": None, "notes": ""}}
    ptab = {1: (0, 9, "init"),
            20: (1, 300, wrapped.replace("pytest -q tests/", "npm run test:int")),
            21: (20, 299, "npm run test:int"), 22: (21, 298, "node vitest run"),
            30: (1, 200, wrapped.replace("pytest -q tests/", "npm run test:int")),
            40: (1, 100, "python3 swarm.py lease pg -- npm run test:int"),
            41: (40, 99, "npm run test:int"),
            50: (1, 50, "bash test-iso"), 60: (1, 50, "bash test-iso")}
    where = {20: "/wt/p2", 30: "/wt/p5", 40: "/wt/p6", 50: "/wt/p2", 60: "/wt/p5"}
    users = resource_users(ptab, decl, where=lambda pid: where.get(pid))
    eq("outermost callers only", sorted(u["pid"] for u in users["pg"]), [20, 30, 40])
    eq("a leased caller is known", [u["leased"] for u in users["pg"] if u["pid"] == 40], [True])
    found = contention(users, decl, lambda c: {"/wt/p2": "p2", "/wt/p5": "p5",
                                               "/wt/p6": "p6"}.get(c, c))
    eq("one contention line for the shared resource", list(found), ["pg@*"])
    eq("it names the sessions and the unleased count",
       found["pg@*"].startswith("CONTENTION pg: p2, p5, p6 (2 of 3 unleased)"), True)
    eq("per-checkout isolation is not contention across checkouts", "iso@/wt/p2" in found, False)
    eq("an all-leased resource is not contention",
       contention({"pg": [{"pid": 1, "checkout": "a", "leased": True, "command": ""},
                          {"pid": 2, "checkout": "b", "leased": True, "command": ""}]}, decl), {})
    q = queue_lines({"pg": {"capacity": 1, "holding": [{"who": "p5", "for": "4m"}],
                            "waiting": [{"who": "p2", "for": "1m"}]},
                     "idle": {"capacity": 1, "holding": [], "waiting": []}})
    eq("a queue with a waiter is said", q, {"pg": "QUEUE pg (capacity 1): p5 holding 4m · "
                                                  "p2 waiting #1"})

    # doctor: deny lists, the mod path, shell noise -- the three things that broke 2026-11-11.
    with tempfile.TemporaryDirectory() as tmp:
        repo_dir, home_dir = Path(tmp) / "repo", Path(tmp) / "home"
        (repo_dir / ".claude").mkdir(parents=True)
        (home_dir / ".claude").mkdir(parents=True)
        (repo_dir / ".claude" / "settings.local.json").write_text(json.dumps({"permissions": {
            "deny": ["SendMessage", "LSP", "mcp__notes__create", "mcp__notes__get"]}}))
        (home_dir / ".claude" / "settings.json").write_text(json.dumps(
            {"env": {"CLAUDE_CODE_PLUGIN_DIRS": "/x/mods/swarm-deck"}}))
        lists = deny_lists(repo_dir, home_dir)
        eq("one deny list found", len(lists), 1)
        eq("swarm tool and notes tools named", blocked_tools(lists[0][1]),
           (["SendMessage"], ["mcp__notes__create", "mcp__notes__get"]))
        eq("mod dir from settings env", mod_dirs(home_dir, environ={}), ["/x/mods/swarm-deck"])
        eq("env wins over settings", mod_dirs(home_dir, environ={"CLAUDE_CODE_PLUGIN_DIRS": "/a:/b"}),
           ["/a", "/b"])
        eq("no sec-default option: mods may not lift asks", mods_may_lift_asks(home_dir), False)
        (home_dir / ".claude" / "settings.json").write_text(json.dumps({"pluginConfigs": {
            "cc-plugin-sec-default@builtin": {"options": {"allowModsToOverrideDenyRules": True}}}}))
        eq("sec-default option set: mods may lift asks", mods_may_lift_asks(home_dir), True)
    dump ="cd () {\n\t_encode x\n}\n_encode () {\n\techo x\n}\nls () {\n\tcommand ls\n}"
    eq("the snapshot keeps cd and ls and drops the _ helper",
       snapshot_functions(dump), "cd () {\n\t_encode x\n}\nls () {\n\tcommand ls\n}\n")
    eq("zle is not noise", shell_noise("(eval):1: can't change option: zle\n"), [])
    eq("gvm is noise", shell_noise("setValueForKeyFakeAssocArray:27: command not found: _encode\n"),
       ["setValueForKeyFakeAssocArray:27: command not found: _encode"])

    if failures:
        for line in failures:
            print(f"FAIL {line}", file=sys.stderr)
        return 1
    print(f"selftest: all assertions passed ({len(INDEX.splitlines())} line fixture)")
    return 0


def main(argv=None):
    summary = (__doc__ or "Mechanics for orchestrating a plan set.").splitlines()[0]
    parser = argparse.ArgumentParser(description=summary)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create a ledger from a plan index")
    p.add_argument("--plan", required=True)
    p.add_argument("--slug")
    p.add_argument("--coordinator")
    p.add_argument("--coordinator-session-id",
                   help="defaults to this session's, when init runs in the coordinator")

    for name, help_text in (("waves", "what can run now"), ("status", "the table")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--slug", required=True)

    p = sub.add_parser("spawn", help="launch one phase in its own session")
    p.add_argument("--slug", required=True)
    p.add_argument("--phase", type=int, required=True)
    p.add_argument("--prefix", default="impl")
    p.add_argument("--prompt")
    p.add_argument("--cwd")
    p.add_argument("--permission-mode")
    p.add_argument("--model")
    p.add_argument("--force-model", action="store_true",
                   help="in economy mode, run an explicit opus or fable anyway")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-trust", action="store_true",
                   help="do not propagate the repo's trust to the worktree")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("reap", help="close the tmux windows of finished phases")
    p.add_argument("--slug", required=True)
    p.add_argument("--phase", type=int, action="append",
                   help="repeatable; every phase in the set when omitted")
    p.add_argument("--all", action="store_true",
                   help="accepted for clarity -- reaping the whole set is the default")
    p.add_argument("--include-failed", action="store_true",
                   help="also close failed and blocked phases (their log is kept)")
    p.add_argument("--force", action="store_true",
                   help="close a window even while its session may still be working")
    p.add_argument("--no-log", action="store_true",
                   help="skip the scrollback capture -- the window's output is lost")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("report", help="record a phase's outcome")
    p.add_argument("--slug", required=True)
    p.add_argument("--phase", type=int, required=True)
    p.add_argument("--status", required=True, choices=list(LIVE + TERMINAL))
    p.add_argument("--commit")
    p.add_argument("--task")
    p.add_argument("--note")

    p = sub.add_parser("verify", help="re-derive status from git and todos.md")
    p.add_argument("--slug", required=True)
    p.add_argument("--apply", action="store_true", help="write the derivation back")

    p = sub.add_parser("watch", help="stream status changes and long shells, for Monitor")
    p.add_argument("--slug", required=True)
    p.add_argument("--interval", type=float, default=10.0, help="seconds between readings")
    p.add_argument("--max-shell",
                   help="flag a shell running this long (default $MAX_SHELL_SCRIPT_DURATION, "
                        "else 5m)")
    p.add_argument("--once", action="store_true", help="print one reading and exit")

    sub.add_parser("doctor", help="check the machine before a swarm runs on it")

    p = sub.add_parser("land", help="merge the set to main, push it, delete the branch")
    p.add_argument("--slug", required=True)
    p.add_argument("--step", required=True,
                   choices=("check", "merge", "push", "cleanup"),
                   help="the two steps needing judgement -- resolving a conflict and "
                        "applying the migrations -- sit between merge and push")
    p.add_argument("--message", help="the merge commit subject")
    p.add_argument("--retries", type=int, default=3,
                   help="how many times to merge a base that moved and push again")
    p.add_argument("--keep-remote", action="store_true",
                   help="leave origin/<branch> in place (an open PR still needs it)")
    p.add_argument("--force", action="store_true",
                   help="merge with phases not derived done, or clean up an unmerged "
                        "branch -- both are decisions, not defaults")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("find", help="which swarm owns this plan file or TaskID")
    p.add_argument("--plan")
    p.add_argument("--task")
    # --plan may name the set's INDEX, which says which set but not which phase.
    # A child knows its own number from its /implement invocation; passing it back
    # turns an index hit into the same answer a phase-body hit gives.
    p.add_argument("--phase", type=int)

    p = sub.add_parser("launch", help="open one named session in a new tmux window")
    p.add_argument("--name", required=True)
    p.add_argument("--prompt", required=True)
    p.add_argument("--cwd")
    p.add_argument("--repo")
    p.add_argument("--permission-mode")
    p.add_argument("--model")
    p.add_argument("--force-model", action="store_true",
                   help="in economy mode, run an explicit opus or fable anyway")
    p.add_argument("--no-trust", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--allow-duplicate", action="store_true",
                   help="launch even if a window of this name already exists "
                        "(default: refuse -- a second session on one plan burns a whole "
                        "model budget for nothing)")
    p.add_argument("--kind", choices=GATED_KINDS,
                   help="launch a gated member of a set: it shows on /fleet and lights the "
                        "launcher's band when it waits for a person")
    p.add_argument("--slug", help="with --kind: the set the session belongs to")
    p.add_argument("--member", help="with --kind: the session's id in that set, e.g. a TaskID")
    p.add_argument("--coordinator", help="with --kind: the launcher's session name, if known")

    p = sub.add_parser("gate", help="in a gated session: say where it stands")
    p.add_argument("state", choices=sorted({s for states in GATE_STATES.values() for s in states}))

    p = sub.add_parser("lease", help="run a command holding a FIFO lease on a shared resource")
    p.add_argument("--status", action="store_true", help="list holders and the queue")
    p.add_argument("--front", type=int, metavar="TICKET",
                   help="move this waiting ticket ahead of every other")
    p.add_argument("--repo", help="any directory inside the repo (default: cwd)")
    p.add_argument("--wait-max", type=float, metavar="SECONDS",
                   help=f"give up after waiting this long (exit {lease.WAIT_EXIT}, nothing run)")
    p.add_argument("--capacity", type=int,
                   help="holders at once (default: the resource's max_concurrent, else 1)")
    p.add_argument("resource", nargs="?")

    p = sub.add_parser("track", help="make .workflows/orchestration/ survive .gitignore")
    p.add_argument("--dry-run", action="store_true")

    sub.add_parser("selftest", help="offline checks, no git or tmux needed")

    argv = list(sys.argv[1:] if argv is None else argv)
    command = None
    # `lease RES [opts] -- CMD...`: everything after the first `--` is the command, verbatim,
    # and options may sit on either side of RES. An argparse REMAINDER took `--capacity 2 --
    # npm ...` as the command and Popen'd "--capacity" -- after the lease was acquired.
    if argv[:1] == ["lease"] and "--" in argv:
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = parser.parse_args(argv)
    if args.cmd == "lease":
        args.command = command
    return {"init": cmd_init, "waves": cmd_waves, "spawn": cmd_spawn,
            "reap": cmd_reap, "report": cmd_report, "land": cmd_land,
            "verify": cmd_verify, "status": cmd_status, "watch": cmd_watch, "doctor": cmd_doctor,
            "find": cmd_find, "track": cmd_track, "launch": cmd_launch, "gate": cmd_gate, "lease": cmd_lease,
            "selftest": lambda _: selftest()}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
