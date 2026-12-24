# swarm-deck — a Claude Code mod for the swarm

Design, 2026-10-27. Target: Claude Code v2.1.311 (mods need ≥ 2.1.287; this machine was
on 2.1.269 and was updated as the first step of this work).

## Why a mod and not a hook

A **mod** is a plugin with a `hooks/` JavaScript module whose functions Claude Code calls
*inside its own process*, as middleware: each hook may **observe** (`return next(e)`),
**rewrite** (`next({...e, text})`), or **answer** the event itself (`return { deny }` — the
tool never runs). A settings hook, by contrast, is a shell command fired at a lifecycle
event. Four things a mod can do that a settings hook cannot, all of which this design needs:

- `$.clock.every(ms, fn)` — background work **outside any turn**, so watching a fleet costs
  zero tokens and zero turns.
- `$.store` — a JSON key-value store **shared by every session on the machine**. The docs
  state plainly that `$.fs.write` is not atomic and that data several sessions change belongs
  here.
- `$.session.send({ to, text })` — session-to-session messaging from the mod itself.
- `$.ui.open` / `AbovePrompt` / `command.register({ immediate: true })` — a pane, a band, and
  a `/command` that runs **while Claude is working**.

## What this fixes

The repo's most expensive MEASURED failure: *a phase-2 session held an `AskUserQuestion` for
eight hours and stalled a six-phase set whose answer was rung 1 of the precedence ladder.*

Iron rule 4, the ladder, "both executors are unattended: they never ask" — every bit of that
is currently enforced by **prose in a prompt**. A mod makes it mechanical: the tool call
cannot complete, so the stall cannot happen. That is the whole thesis. The dashboard half is
a convenience; the guard half is the one that pays.

A second, smaller fix: `swarm.py spawn` prints a warning it cannot act on — a child whose
permission mode differs from the coordinator's has its reports *held for approval*, and the
set stalls **silently**. A mod can see the undelivered report and make it loud.

## What already exists elsewhere

The fleet-dashboard niche is crowded (michaelt604/fleet, bennewton999/claude-code-mods,
TheoGegout/claude-agent-watch, leowei31/agent-dashboard-mod, Flightdeck). None of them know
what a phase, a wave, a `depends_on` DAG or a ledger is, and showing that a session is
"waiting for you" still means a human notices at 9am. Our problem is not seeing the stall.
It is that the stall happened.

## Shape

One plugin, two halves sharing one module-level state object. The **marshal** writes (guards,
decisions, heartbeats); the **deck** reads (pane, band). One mod rather than two, because the
deck is only interesting showing what the marshal records, and splitting them would duplicate
the ledger lookup and the `$.store` keys.

```
mods/swarm-deck/
├── .claude-plugin/plugin.json
├── hooks/
│   ├── hooks.json          # { "modules": ["./register.js"] }
│   └── register.js         # the hooks module
└── tests/*.test.ts         # claude plugin test — offline
```

### How it loads: not through sync.sh

Installed plugins are cached by version; the docs are explicit that edits do not reach the
installed copy until the version is bumped and it is installed again. That is the `~/.claude/`
drift scar in CLAUDE.md rebuilt with extra steps. Instead, in `~/.claude/settings.json`:

```jsonc
{ "env": { "CLAUDE_CODE_PLUGIN_DIRS": "/home/miftah/claude-commands/mods/swarm-deck" } }
```

The repo directory **is** the loaded mod, in every session including the `claude -n` children
`swarm.py spawn` opens. One source of truth, no deploy step, no second tree to diverge.
`sync.sh` is untouched and keeps its three artifact types.

### How a session knows what it is

At `session.start` the mod reads `SWARM_SLUG` / `SWARM_PHASE` / `SWARM_COORDINATOR`, which
`swarm.py spawn` passes through tmux's `-e`. No ledger parsing in JavaScript — `swarm.py`
stays the single reader of the ledger format.

An earlier draft of this document said the mod would call `swarm.py find` against the cwd.
That was wrong and slice 1 disproved it: `find` keys on a plan path or a TaskID, not a
directory, so a child that has moved out of its worktree answers *"no swarm owns that"* and
the guard disarms in precisely the session that needed it. Identity travels in the
environment instead.

A session with no `SWARM_*` pair gets no question guard, no heartbeat and no rows. The quota
economy hooks and the lease check are not swarm features and run in every session.

## The marshal

### Guard 1 — `AskUserQuestion` cannot complete in a swarm session

```js
on('tool.call', { tool: 'AskUserQuestion' }, guard).catch(failClosed)
```

Returns `{ deny }` without calling `next`, so the question never renders and the child reads
the deny text as the tool result. The text is the precedence ladder verbatim, ending with an
instruction to decide and record the decision in `completion_report.decisions`. It does not
quote the plan index's `## Decisions`: the child already read them from the index, which is
where they are inherited from.

It deliberately does **not** call `$.model.complete` to answer the question, even though
model-call time is exempt from the hook's 10-second budget. The child already holds the plan,
the code and the ladder; a detached side-call holds none of that and would decide worse.

The `.catch` handler is load-bearing: `claude plugin validate` warns `gating hook without
.catch`, and a hook that throws is **skipped** — which would let the question reach a human
and stall the night. It must **fail closed**, returning the same deny.

### Guard 2 — interactive shell commands

`tool.call { tool: 'Bash' }` denying `git rebase -i`, `$EDITOR`, pagers, `top`/`watch`. These
are worse than a dialog in one respect: they hold the Bash tool open with *nothing on screen*,
so the session looks like it is working rather than waiting.

**Over-matching is the real hazard here, not under-matching.** A missed case costs what it
costs today; a false deny blocks legitimate work with no way around it. Two rules keep that in
check, and both exist because the first draft failed them:

- **Anchor at a command position** — start of line, or after `;`, `&&`, `||`, `|`, optionally
  behind `sudo` or an inline `VAR=value`. Unanchored, `echo "on top of that"` matches `top`.
- **Blank quoted strings before matching** — a commit message is not a command. Without it,
  `git commit -m "add -i support"` reads as an interactive rebase.

The list stays short and the comment says so: Anthropic's own `blast-radius` sample documents
that its regex misses `git push -f`. This is a reminder, not a sandbox — anything that truly
must not run belongs in a permission deny rule.

### Guard 3 — the assumption was wrong, so the design changed

The flagged assumption was checked at the top of slice 4, before any code leaned on it, and it
is **false**. The engine's own type declarations settle it:

> `isDelivered: true` — "the message reached its recipient's **queue or inbox**"
> `isDelivered: false` — "nobody by that name, several by it, the recipient gone or refusing,
> or a hook's refusal"

A message *held for the user to approve* has reached the inbox. It reports success. The
detector cannot see the failure it was built for, and would have shipped as a green light that
means nothing — worse than no detector, because the deck would have asserted health.

**So the channel is not made observable; it is made non-essential.** Every outgoing report is
also written to `swarm/<slug>/sent/<n>`, which no approval gate sits in front of, and the
coordinator reads it there. A held message stops being a lost night and becomes a slow one.
This is the better fix regardless of the assumption: removing a silent failure mode beats
detecting it.

`isDelivered: false` is still recorded, because it covers a real misconfiguration — a typo'd
coordinator name, or a coordinator that is gone — which the band should and does surface.

### Addressing

`SessionSendAddress = string | { sessionId } | { agentId }`, where the bare string is "the
tool's own spelling (a name, an agent id, a received `from` address)" — the same name-based
addressing `ListAgents`/`SendMessage` already use. `swarm.py spawn` sets each child's name
with `claude -n`, so the coordinator is addressable by the name the ledger already records.
No session-id bookkeeping to invent.

Verified against the generated declarations for 2.1.311, not the copy on GitHub — that one
lags and has no `$.session.send` at all.

## The deck

### Shared state

**One key per phase, not one per set** — revised during slice 2, and the revision matters.
The original sketch was a single `swarm/<slug>` document holding every phase's row. But
`$.store` is shared by every session on the machine, and the phases of a set run concurrently
*by construction*: N children doing read-modify-write on one document lose each other's rows,
silently, exactly when the set is busiest. Per-phase keys mean no two writers ever touch the
same key:

```js
'swarm/<slug>/phase/<n>'    // written only by phase n
  { slug, phase, coordinator, status, lastTool, contextPct, decided, updatedAt }

'swarm/<slug>/decided/<n>'  // written only by phase n
  [ { phase, question, at }, ... ]
```

The deck reassembles the set with `$.store.keys()` rather than reading one document. The store
is capped at 4 MiB of JSON in total, so rows stay small. The committed ledger remains the
durable record; this is the live view.

### Failure direction is declared per hook

The module has two `tool.call` hooks and they fail in opposite directions, which
`claude plugin validate` prints back as two `gating hook with .catch` lines:

- the **guard** fails **closed** — its failure would stall the night
- the **watcher** (which only records the last tool name) fails **open** — telemetry must
  never be able to refuse work

The `prompt.submit` plan resolver (below) fails **open** too, and never drops: it is help.

### Ordering inside `session.start`

Identity is assigned *before* the heartbeat timer starts. A hook that throws partway is
skipped, so if the timer fails to start the session still cannot ask — it just goes dark on
the deck. The reverse order would trade the invariant for the dashboard.

### Heartbeat

Each child runs `$.clock.every(15_000, …)` writing its own row, refreshed additionally on
`turn.complete` (via `$.session.usage()` → context percent, cost, rate limits) and on
`tool.call` (last tool). This is the part that is impossible without a mod: it runs outside
any turn, so a coordinator watching ten phases spends no tokens to do it.

### Pane

`/fleet`, registered with `immediate: true` so it opens **while Claude is mid-turn**. One row
per phase: wave, status, context bar, last tool, elapsed. Below, a **Decided without asking**
section that fills in live — CLAUDE.md calls that the morning's review queue, and today it is
reconstructed at termination. Here it writes itself as decisions happen, and survives a
coordinator that dies.

### QUIET beats working

A row that still says `working` and stopped heartbeating an hour ago is the exact picture of
the stall this mod exists to remove, so staleness overrides reported status. A row with **no**
timestamp at all is QUIET too: "I cannot tell when this last reported" is not evidence of
health, and on a deck built to spot quiet sessions the unknown case has to fall on the safe
side. (A truthiness check — `row.updatedAt && ...` — gets this wrong twice over, treating both
epoch 0 and a missing field as fresh. A test caught it.)

### Band

`AbovePrompt` draws **nothing** unless something needs a human: an undelivered report, a guard
trip, or a wave fully green and ready to land. A band that is always lit is noise.

### Deliberate omission: no Raster, no Image

Both are terminal-only, and an `Image` inside tmux needs `allow-passthrough`, `focus-events`,
a non-popup pane and a kitty/Ghostty/iTerm2 host. That is a minefield for a tool we run inside
tmux every day. `Box` + `Text` + `Code` draw identically in the terminal, the Desktop app and
the VS Code extension.

## Constraints the validator enforces

Not style preferences — `claude plugin validate` fails on these, and a hook it cannot see is a
hook Claude Code never calls:

- every call written in full (`$.store.get(…)`); `const s = $.store` fails with
  `$.store is used as a value`
- `$` may be passed only to a **top-level** function — which is exactly the shape the `.catch`
  pattern needs anyway (`guard` and `failClosed` both top-level)
- event names must be string literals; no looping over a list of names
- ES modules, relative imports only; the one bare import allowed is `claude-code`
- do not shadow `on` inside `register`

## Tests

`claude plugin test` runs offline — no session, no sign-in, no network, 5 seconds per test.
Same spirit as `swarm.py selftest`.

1. `AskUserQuestion` in a child → denied, ladder text present, `next` never called
2. guard throws → `.catch` still denies (**fails closed**)
3. **non-swarm session → `AskUserQuestion` passes through untouched**
4. heartbeat writes the expected store row
5. `/fleet` renders against an empty store without crashing

Test 3 is the important one. This mod denies a tool in *every* session on the machine, so
`role: null` dormancy is the safety property the whole design rests on. If it regresses it
breaks ordinary interactive work, not just swarms.

## Build order

1. ~~`role` detection + guard 1 + tests 1–3~~ — **shipped**, closes the eight-hour bug
2. ~~heartbeat + `$.store`~~ — **shipped**, 8 tests
3. ~~`/fleet` pane~~ — **shipped**, 12 tests, verified live in tmux
4. ~~band + guards 2 and 3~~ — **shipped**; guard 3's assumption was verified and disproved
   first, and the design changed rather than the assumption being quietly kept
5. ~~the coordinator's deck~~ — **shipped**; see *Identity and discovery are not the same
   lookup* below
6. ~~the status vocabulary~~ — **shipped**; see *QUIET meant three different things* below

## QUIET meant three different things

Found by looking at a real deck with nothing running: every row of a finished set read
`QUIET` in yellow and the band stayed lit, for a run that had ended days earlier. `QUIET`
was defined as nothing more than "no heartbeat for 60 seconds", which cannot tell apart:

- a phase wedged mid-run — **the thing the deck exists to catch**
- a phase that finished and exited cleanly
- a row left over from last week, since rows are never deleted from the store

So the mod was committing the failure it was built to prevent: a band that is always lit,
which is how the one night it matters gets scrolled past.

The fix adds a status the session reports (`starting` → `working` → `finalizing` → `done`)
and lets the deck override it with the clock only where the clock knows better. `done`
comes from `session.end`, skipping `clear` and `resume`, which end a conversation rather
than a session. `finalizing` comes from `agent.spawn` matched on `completion-handler`, and
is sticky, because the handler's own turns would otherwise drag the phase back to
`working`. An unexplained silence is `QUIET` for two hours and `stale` after that.

**A tmux window closed by `swarm.py reap` reads `done`, not QUIET** — closing it sends
`SIGHUP` and Claude Code exits cleanly. That was checked live, and it is what makes `QUIET`
worth a colour: it now means a hard kill, a crash, or a machine that went away.

### What `claude plugin test` cannot reach

The kit cannot fire `agent.spawn` or `session.end` through its `$`: both answer "no
implementation" with a stub registered, in either result shape, and with no other stub in
the file. They are mods API call paths, and a test cannot fire one.

So those two hooks are verified in a live session, and the suite tests where the logic
actually lives — `shown()`, driven by seeded rows. That is also closer to the real case: a
coordinator reads rows other sessions wrote.

## Identity and discovery are not the same lookup

Slice 5 reintroduces the cwd lookup slice 1 rejected — for the deck only, and the asymmetry is
the point:

- **Identity** (`SWARM_SLUG` / `SWARM_PHASE`) arms the guards. A wrong answer disarms a guard
  in precisely the session that needed it: a lost night. It stays in the environment.
- **Discovery** (list `.workflows/orchestration/` under `$.session.repo().root`) only points
  the dashboard. A wrong answer shows the wrong set, or none. Read-only, no safety property.

Same mechanism, different blast radius, different answer. The code says so at both sites, and
a test asserts that a session which *discovered* a set still passes `AskUserQuestion` and
`vim` straight through — because if the two are ever merged, every ordinary session in a repo
that once ran a swarm loses the ability to ask its user anything.

One set is adopted silently; several are listed for the user to name. A dashboard confidently
showing the wrong run is worse than one that asks.

### The bug slice 5 fixes

The refresh timer was started inside slice 2's `slug && phase` branch — a phase-only path. A
coordinator that ran `/fleet` therefore got one snapshot and a deck that never updated again.
The refresh belongs to the deck, not to being a phase. **A dashboard that silently stops
updating is worse than no dashboard, because it still looks right.**

### What the test suite could not catch

Two defects in slice 5 survived a green suite and were found by running it in a real repo:

- `$.fs.list` reports a directory as `kind: 'dir'`, not `'directory'`. The filter matched
  nothing — and **the unit test agreed, because its stub was written from the same wrong
  guess.** A stub written from memory validates the memory, not the engine.
- Claude Code prefixes a command's reply with the plugin's name, so text beginning
  `'swarm-deck: '` renders as `swarm-deck: swarm-deck: …` — the same duplicate the slice 3
  live run turned up in `$.ui.log`, reintroduced in a different call.

## The plan set, resolved before the turn

Added 2026-11-05. A coordinator checked for its phase plans with `ls dirA/ dirB/ | head`. The
truncated output dropped `phase-7.md`, and it reported a committed plan as missing. Step 1 of
`/analyze-orchestrator` was patched in prose; this makes it a mechanism.

- `prompt.submit`, for the commands `analyze-orchestrator` and `implement`, in **any** session:
  the coordinator is not a phase, and `/implement` also runs standalone.
- The index is `-f <path>` against the session cwd, or for `--resume [slug]` the ledger's `plan`
  field, then `orchestration/<slug>/PLAN.md`. A bare `--resume` is answered only when exactly one
  set is unlanded. With several, the command's own rule picks.
- `plan_graph.py --json` is the only reader of the index. Its phases carry `plan_path` and
  `plan_bytes` (absolute, present plans only) and `missing_plans` carries `tried`, so the hook
  joins no paths of its own. A phase missing under the durable copy is looked for as the
  `phase-N.md` beside it, which orchestrator Step 2 copies there.
- One `context` block: index, root, a line per phase (only phase N for `/implement --phase N`),
  then "all N present; do not re-list" or the missing phases with the path tried.
- Fails open on every path: unparseable args, a missing index, a gate that crashes or predates
  `plan_path`. All of these leave the prompt as typed.

Verified live: `claude -n x '/implement -f <abs> --phase 2'`, the same shape `swarm.py launch`
and `spawn` use, raises `prompt.submit` with `command: {name: 'implement', args}` and
`origin: composer`, and the block arrived in the context that entered.

## Quota economy

MEASURED: a swarm hit 96% of a small company-paid weekly quota mid-run. Verification still matters,
so the mod cuts the independent part to the minimum rather than turning it off by prose.

- `quota($)` reads `$.session.usage()` (free for the plain call) and looks for `kind === 'seven_day'`.
  At or over 85 (env `CLAUDE_QUOTA_ECONOMY_PCT`) it answers `{ pct, resetsAt }`; otherwise, on an empty
  `rateLimits` (off a subscription) and on any throw, it answers null, meaning normal mode.
- `prompt.submit` adds `Weekly quota N% used (resets ...) -- ECONOMY MODE: ...` to the existing context
  block for `/do`, `/analyze`, `/implement` and `/analyze-orchestrator`. Under the threshold it adds nothing.
- `agent.spawn` with `subagentType: 'verifier'` returns `{ deny }` at or over the threshold, in any
  session. `agent.spawn` can deny exactly as `tool.call` can, so this is a true mechanical block, not
  advice. Unlike the guards it fails OPEN: it saves cost and protects nothing, so a broken hook must
  never stop a spawn.
- The command prose carries the rules the deny cannot: the phase's proof runs once on the cheapest
  journeys, paid/live ones are `inconclusive (quota economy)`, and no extra agents are dispatched.
- `agent.spawn` with no matcher rewrites `model` to `sonnet` when it is unnamed, `inherit`, or names Opus or
  Fable, and refuses a fork of an Opus or Fable parent (a fork ignores `model`). Explicit haiku and sonnet
  pass. The hook fails open, like the verifier refusal.
- The main session's model is not the mod's to change. `$.session.model()` feeds the context line and an
  AbovePrompt band line that name it; the swarm alarms keep the band's priority.
- `refreshQuota` writes `{ seven_day, threshold, economy, resetsAt, at }` to `~/.claude/swarm-deck/quota.json`
  on a 15s clock and on each prompt.submit. `swarm.py` reads it: fresh under 30 minutes and `economy: true`
  means `--model sonnet` by default, and an explicit Opus or Fable is refused unless `--force-model`.

## Nothing waits on a person: the wake, long shells, permission dialogs

Three stalls in one morning (2026-11-11, `ears-acceptance-criteria`), one design answer: the
coordinator is driven by state it can read, not by messages or people.

- **The wake.** `SendMessage` did not exist in any session, so the report channel the swarm was
  designed around was silently absent. Detection moved to state: the phase publishes `finished`
  (sticky, set when the main turn that ran `completion-handler` ends), and the coordinator's
  `refresh` diffs each reading against the last (`changes()`, pure and tested) and calls
  `$.prompt.submit` with what changed. Ownership is `coordinator_session_id === $.session.id()` on
  an unlanded ledger — a bystander's `/fleet` never wakes anyone. `swarm.py watch` is the
  mod-independent twin, for a coordinator without the mod.
- **Long shells.** The unmatched `tool.call` hook already sees every Bash call open and close, so
  it times foreground ones into the row. Every 15s heartbeat is the progress report; the reader
  does the arithmetic against `MAX_SHELL_SCRIPT_DURATION`.
- **Permission dialogs.** `tool.check` runs after the engine's verdict and before the mode
  settles an ask, so a hook can turn `ask` into `allow` or `deny`. The deny list is the short set
  of irreversible-and-never-planned commands; everything else is allowed and logged. Failure
  direction: the `.catch` returns the engine's own verdict, so a broken hook leaves the dialog —
  the old behaviour — and never an allow nobody decided.

Tests: `tests/slice6.test.ts`.

## `go` brings a closed session back

Added 2026-12-10. The owner closed a brainstorm's window and pressed `go`: *"Could not switch
to P1-CC-A005: can't find pane: %1"*. Modelled on mcp-notes' `src/sessions/resume.ts`, which
solved the same problem for its Projects page.

- **The pane path is unchanged**: `switch-client -t <pane>`, one tmux call. Only when it fails
  AND `list-panes -a` no longer lists the pane does `go` try to resume.
- **Never twice.** Claude Code's own registry, `~/.claude/sessions/<pid>.json`, names each
  running session's id, pid and tmux pane. A match whose `/proc/<pid>` exists means it runs:
  `go` switches to its pane, or refuses when it has none. A registry the mod cannot list
  refuses too -- "I could not tell" must not put two processes on one transcript. A window the
  deck opened in the last 20 s is gone to directly, before the reopened session's row catches
  up. (Pid reuse behind a leftover registry file can make a dead session look live; the error
  is a refusal, the safe direction.)
- **What the row publishes** (`whoami`): `cwd` (where it started), `root`
  (`$.session.repo().root`, the main checkout even from a worktree) and `mode`. No mods API
  answers the session's permission mode, so `swarm.py` passes it in `SWARM_MODE` (2.1.357 refuses a mod its own
  `/proc` entry); for a session launched before that, `ownMode` reads `/proc/<CLAUDE_PID>/cmdline`
  (`$.process.hookEnv()` gives the pid) -- Linux only, and a shift+tab change is not seen.
  MEASURED on 2.1.332: `claude --resume` without `--permission-mode` came back in the settings
  default (auto), not the bypassPermissions it was launched in; with the flag it is restored.
- **Where.** The deck's own tmux session (`display-message -t $TMUX_PANE '#{session_id}'`),
  else the most recently attached one. Directory: `cwd`, else `root`, else `$HOME`.
- **Identity.** The new window runs `env -u <markers> SWARM_SLUG=… SWARM_PHASE=… [SWARM_KIND,
  SWARM_COORDINATOR, CC_PARENT_SESSION] claude --resume <id> [--permission-mode <mode>]`, so the
  reopened session arms the same guards and owns the same row. A resumed session has the same
  id, so at `session.start` a gated member takes back the `gate` its old row recorded: a
  won't-fix reopened from the deck reads `closed`, not `waiting`.
- **Validation.** tmux expands formats in `-c` and `-n`, so `#` must never reach them. Paths
  match `^/[A-Za-z0-9._@+/-]*$` without `..`; ids are uuids; slugs and names match
  swarm.py's slug alphabet; the mode is one of the six. A value that fails is left out (its
  fallback is used), never passed on. argv form throughout, no shell.
- **Not reached by tests**: `claude plugin test` cannot run tmux or claude, so the real path
  was driven live (a throwaway member, its window killed and worktree removed, `goTo` run
  against real tmux, registry and /proc). Tests: `tests/resume.test.ts`.

## Distribution

Unpublished. It encodes the precedence ladder, the ledger format and the swarm's invariants —
the technique in executable form.
