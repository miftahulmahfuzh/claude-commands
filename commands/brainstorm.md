# Brainstorm Command - Investigate One Problem, Propose a Fix, Wait

Open a separate Claude Code session on ONE problem. That session traces the problem to its cause,
proposes a fix, **and stops**. It implements only after the user says so in that session.

```
/brainstorm <TaskID>              # a task in any .workflows/todos.md, e.g. P1-CC-A001
/brainstorm query <N> [<N> ...]   # the task whose card says "Compare query: N" (newest date wins)
/brainstorm query 8 9             # two queries, two sessions: every number after "query" is one
/brainstorm <free text>           # a problem with no task yet
        [--model <m>]             # default: fable
        [--permission-mode <mode>]# default: bypassPermissions
/brainstorm --run <target>        # what the spawned session itself runs; not typed by hand
```

## Why this exists beside `/analyze`

`/analyze` is unattended by design: it plans and starts the implementation with nobody watching.
That is wrong for a problem whose value is still unknown. `/brainstorm` is the opposite on purpose:
**one human gate, between the proposal and the change.** The user reads the proposal to decide
three things `/analyze` never asks about: is this worth fixing at all, is the proposed fix sound,
or is it a forced fix that papers over the cause.

So the two halves have different rules:

| | Stage 1: investigate and propose | Stage 2: implement |
|---|---|---|
| Starts | immediately | only after an explicit go-ahead from the user |
| Changes files | no (scratchpad only) | yes |
| Where | its own git worktree, from the first step | the same worktree |
| Asks the user | never; it decides how to investigate | never; it finishes and lands |

Do not use the `/analyze` skill, do not write a plan file, and do not write an analysis document
in either stage. The proposal is the terminal message.

---

## Launcher mode (no `--run`): resolve, spawn, report

1. **Resolve the target to a name and a brief.**
   - `<TaskID>`: find the card with the `task-locator` agent (or `grep -rn "<TaskID>"` over
     `**/.workflows/todos.md`). If no card has it, say so and stop.
   - `query <N> [<N> ...]`: **every number after the word `query` is a separate query**, so
     `/brainstorm query 8 9` is two targets (query 8 and query 9), exactly as if they had been
     typed as two commands. Numbers may also be separated by commas or "and". For each: `grep -rn "Compare query\*\*: <N> " --include=todos.md .` and take the card with
     the newest date among ACTIVE tasks. None found: say so, list the active tasks of that
     todos file, and stop.
   - free text: there is no card. Make a slug of three or four words from it.
2. **Name.** One form, always, so the windows sort together and are found by reading the tab bar:
   - a task: `brainstorm-<TaskID exactly as the card writes it>`, e.g. `brainstorm-P1-CC-A001`.
     Keep the upper case: the id is what the user reads on the tab, and it should look like the
     id on the card. The worktree directory and branch carry the same name, case included.
   - free text: `brainstorm-<slug>`, e.g. `brainstorm-per-missing-in-sector-map`
3. **Make sure the card is on the remote default branch.** The session works in a worktree cut
   from `origin/<default branch>`, so a card that exists only as an uncommitted or unpushed edit
   in this checkout is invisible to it. If `git status --short` or `git log origin/<default>..`
   shows the card's `todos.md` is not there yet, commit and push **that one file** first with the
   `pusher` agent (a `paths` allowlist of exactly that file). Never sweep other dirty files in.
4. **Cut a worktree per target.** Always, even for a single target: several brainstorm sessions
   are usually open on one repo at once, and one that implements in the shared checkout collides
   with the rest.

   ```bash
   REPO=$(basename "$(git rev-parse --show-toplevel)")
   git fetch origin
   git worktree add -b "<name>" "$HOME/.worktrees/$REPO/<name>" "origin/<default branch>"
   ```

   The branch and the directory both carry the session name. If the worktree already exists
   (an earlier brainstorm on the same target), reuse it and say so. If this is not a git repo, or
   `git worktree add` fails, launch in the repo root and say plainly that the session is NOT
   isolated.
5. **Spawn** one session per target, in its worktree:

   ```bash
   python3 ~/.claude/skills/swarm/swarm.py launch \
       --name "<name>" --cwd "$HOME/.worktrees/$REPO/<name>" \
       --kind brainstorm --slug "<set>" --member "<TaskID or slug>" \
       --model <--model, or fable by default> --force-model \
       --permission-mode <--permission-mode, or bypassPermissions by default> \
       --prompt "/brainstorm --run <TaskID, or the free text in quotes>"
   ```

   `<set>` is one name for every brainstorm THIS session launches, so they show together:
   `brainstorm-<this session's name>` (`python3 ~/.claude/skills/task/session.py name` prints
   it; if that prints nothing, `brainstorm-<repo>-<YYYY-MM-DD>`). Reuse the same set name for
   every later `/brainstorm` in this session.

   `--kind brainstorm` is what puts the session on the deck: `/fleet` in this session lists
   every brainstorm it launched with its state, the band above the prompt lights when one has
   a proposal waiting, a notification is raised once per wait, and each row has a `go` button
   that switches tmux to that session's window. Without those three flags the session runs
   but nothing here can see it.

   `launch` names the tmux window; the session renames itself to the same name as its first step.
   If a window of that name already exists, `launch` refuses: tell the user it is already open
   instead of starting a second one.
6. **Report** in two or three lines per target: the window name, the worktree path, the task title, that
   `/fleet` in this session shows them all and will say when a proposal is waiting, and that the proposal will
   appear in that window and nothing is changed until they approve it there. Then stop. Do not
   investigate the problem yourself in this session.

Several targets in one call (`/brainstorm P1-CC-A001 P2-CC-A002`, `/brainstorm query 8 9`) get
one worktree and one session each; do steps 4 and 5 once per target, one visible command at a
time.

---

## Run mode (`--run`): what the spawned session does

### Step 0: Name this session

```bash
python3 ~/.claude/skills/task/session.py rename "<the same name the launcher used>" --no-widen
```

It renames the Claude Code session (the `/resume` row and the name peers address) and the tmux
window together. It cannot fail by design (`renamed: false` with a reason, exit 0); never let it
stop the work. Derive the name by the rule in launcher step 2, so a session started by hand with
`--run` gets the same name.

**Then check where you are.** `git rev-parse --show-toplevel` should be a worktree named after
this session, on a branch of the same name. If it is the main checkout instead (started by hand,
or the launcher could not cut one), cut the worktree now by launcher step 4 and do everything
from inside it with absolute paths. Everything this session writes, in either stage, goes in the
worktree or the scratchpad; the shared checkout is never edited.

### Step 1: Read the card and the repo's rules

Read the whole card (every field, every occurrence). Read the repo's `CLAUDE.md` and any memory
it loads before touching anything: they say where logs live, which environments may be read,
which credentials may be used and how a change is verified and deployed. Those rules win over
this file.

### Stage 1: Investigate (read-only), then propose

Work the way a careful engineer would with a debugger and a terminal, one visible step at a time
(one command per step, a line of text between steps; no long silent blocks):

1. **Get the evidence for the reported occurrence**: the stored record of that exact request
   (logs, the persisted turn, the plan it ran, each tool's raw output) by whatever read path the
   repo allows.
2. **Dissect the code path** it took. Cite `file:line`.
3. **Reproduce** with the smallest real call, then vary one thing at a time to find the boundary
   (another input, another mode, another time of day). Keep calls to production to a handful.
4. **Hunt for why your own explanation is wrong** before believing it. A cause is established
   only when a raw output or a line of code shows it.

Then mark the gate, write the proposal and **end the turn**, in that order:

```bash
python3 ~/.claude/skills/swarm/swarm.py gate proposal
```

That one command is how the session that launched you learns a proposal is waiting: its deck
turns your row to `PROPOSAL`, lights its band and raises a notification. Run it as its own
Bash call, immediately before the final message. If you stop for any other reason without it
(you are blocked, the target does not exist), your row reads `WAITING` instead, which asks for
a person just as loudly but says nobody knows why. Never use `AskUserQuestion` to wait: it is
refused in this session, because a dialog is invisible from the deck.

```
PROPOSAL: <TaskID or slug> — <title>

Cause        <one paragraph; file:line and the raw output that proves it>
Reproduces   <yes / no / only when ...; the exact call>
Reach        <how widely it applies: other inputs, tools, environments>
Whose        <ours / another team's data or service / the model's wording>
Fix          <the smallest change on our side: files, what changes, roughly how many lines>
Forced?      <honest: does this fix the cause, or hide the symptom? what would the real fix be>
Risk         <what could break; what the change cannot guarantee>
Proof        <how the fix will be shown to work on the real system>
Worth it?    <recommend one: fix now / fix later / do not fix, with the reason>
Not verified <what you could not establish>

Reply "go" to implement, "no" to close it as won't-fix, or tell me what to change.
```

Rules for the proposal: no optimistic framing; if the honest answer is "not achievable" or "not
ours", say that and recommend not fixing; never offer a fragile mechanism as an option; one
recommendation, not a menu.

### The gate

Stage 2 starts only on an explicit go-ahead in this session ("go", "implement it", "yes, fix
it"). A question, a comment on the proposal or silence is not a go-ahead: answer it, revise the
proposal if needed, and stop again.

If the reply is a question or a change to the proposal, answer it, post the revised proposal as
the final message and end the turn again. The gate stays at `proposal`; there is nothing to
re-run.

- **"no" / won't fix**: move the card to Completed Tasks marked `Won't fix`, with the cause and
  the reason in two lines, commit and push that one file (via the `pusher` agent, pushing `HEAD:<default branch>` after a
  rebase), remove the worktree and the branch, run `python3 ~/.claude/skills/swarm/swarm.py gate closed`,
  and finish.
- **Free-text target that turns out worth fixing**: create its card first (`/update-todos` in the
  package the fix belongs to) so Stage 2 has something to close.

### Stage 2: Implement, land, close the card (unattended from here)

After the go-ahead, never ask again; decide and record decisions. First, as its own Bash call:

```bash
python3 ~/.claude/skills/swarm/swarm.py gate implementing
```

It tells the deck the proposal is no longer waiting. From here a stop means something went
wrong, and the deck says so (`WAITING`). Ending a turn to wait for a backgrounded agent of your
own is not a stop: the deck shows `BACKGROUND`, and you are woken when the agent finishes.

1. **Worktree.** You are already in it (Step 0). `git fetch origin` and rebase it on
   `origin/<default branch>` before editing, since the proposal may have waited a while.
2. **Implement** the proposed fix, and only that. If the code contradicts the proposal in a way
   that changes the fix materially, stop and say so (a new proposal), rather than improvising.
3. **Test and verify** the way the repo's `CLAUDE.md` says a change is proven (its unit tests,
   then its verification skill on the real system for the journey this fix touches).
4. **Land and ship.** Rebase on `origin/<default branch>` and push `HEAD:<default branch>`. If the
   repo's `CLAUDE.md` defines a ship shortcut (for example a `p` instruction: push, deploy to
   staging, confirm the deployed commit, re-run the live check), follow it exactly as written,
   including the model and subagent it names. Otherwise use the `pusher` agent.
5. **Close the card**: move it to Completed Tasks with the date, the commit SHA, the cause in one
   line, what was changed, and how it was verified (and where: staging, production not yet).
   Update the file's Quick Stats. Commit and push that with the `pusher` agent. Remove the
   worktree and the branch.
6. **Close the gate**: `python3 ~/.claude/skills/swarm/swarm.py gate closed`, as its own Bash
   call. The deck stops asking for anyone on this row.
7. **Final message**: what landed (SHA), what was verified and where, what was not, and anything
   the user must still do (a production deploy is theirs unless the repo says otherwise).

If verification fails, do not ship: report the failure with its output, leave the card active
with a `Status` line saying what was tried, and stop. Do NOT run `gate closed`: the row then
reads `WAITING`, which is the truth.
