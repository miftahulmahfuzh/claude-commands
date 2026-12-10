# Package: swarm-deck

**Location**: `mods/swarm-deck`
**Last Updated**: 2026-12-10

## Overview

swarm-deck is a Claude Code mod (a JavaScript hooks module, `hooks/register.js`) that makes the
swarm's no-ask invariant mechanical: a phase session spawned by `swarm.py spawn` cannot block on a
human, and a coordinator can watch the whole fleet on a `/fleet` deck without spending a turn. It
also gives gated members (`/brainstorm` sessions launched with `swarm.py launch --kind brainstorm`)
their own states, so a person knows which session needs them and which does not.

**Key responsibilities:**
- Refuse `AskUserQuestion` (and interactive Bash commands) in a phase or gated member, handing back
  the precedence ladder. Fail closed through `.catch` handlers.
- Publish one row per session into the machine-shared `$.store` on a 15 s heartbeat that runs
  outside any turn.
- Draw the `/fleet` pane and the above-prompt band. The band lights only when a person is needed.
- Wake the coordinator (`$.prompt.submit`) for facts it provably does not know yet, after a grace
  period.
- Answer permission dialogs (`tool.check`) in a swarm, and deny a short list of irreversible
  commands.
- Queue shared test resources through `swarm.py lease`. Apply quota economy (refuse `verifier`,
  downgrade subagent models) above 85% weekly use.
- Attach the resolved plan graph (`plan_graph.py --json`) to `/implement` and
  `/analyze-orchestrator` prompts.

## Exported API

The module exports one function. Everything else is reached through Claude Code events and the
`/fleet` slash command.

### Functions

#### register
```js
export function register(on)
```

Purpose: wires every hook. Claude Code calls it once when it loads the module (listed in
`hooks/hooks.json`).

Hooks registered:
- `session.start`: reads identity (`SWARM_SLUG`, `SWARM_PHASE`, `SWARM_COORDINATOR`, `SWARM_KIND`,
  `CC_PARENT_SESSION`, the tmux pane) and starts the 15 s heartbeat (`$.clock.every`). In a gated
  member still in `background`, the heartbeat re-settles the row first.
- `command.run` `fleet` (`immediate: true`) and `ui.render` `Pane` / `AbovePrompt`: the deck and
  the band.
- `tool.call` `AskUserQuestion` → `guard` (`.catch(failClosed)`); `tool.call` `Bash` → `shellGuard`
  (`.catch(shellFailClosed)`) plus the lease rewrite; `tool.call` (all) → `watch`.
- `tool.check` → `autoAnswer`. `prompt.submit` → `promptContext` (plan graph and quota line).
- `agent.spawn` → `verifierGuard`, `modelGuard`, and `completion-handler` → `finalizing`.
- `turn.start` / `turn.complete`: the state machine. `session.send`: report mirror.
  `session.end`: `done` (not on `/clear` or `/resume`).

Thread-safety: hooks share module-level state (`phaseState`, `waitingSince`, `shells`, `gate`,
and so on). The engine serializes hook calls within one session. Cross-session state goes only
through `$.store`, one key per writer.

### Slash command

- `/fleet`: opens the deck pane for the session's set (found from identity, from
  `.workflows/orchestration/`, or from a gated member's launcher key). Each live row with a valid
  tmux pane gets a `go` button (`tmux switch-client -t <pane>`).

### Constants (module-level, notable)

- `GATED = 'brainstorm'`, `GATES = ['proposal', 'implementing', 'closed']`: gated-member kind and
  the words `swarm.py gate` can report.
- `LIVE = ['pending', 'running', 'waiting']`: `$.agent.list()` statuses that mean a gated member
  still has its own work in flight.
- `CLAIM_MS = 45000`: three missed heartbeats, after which another session may take over a row.
- `GRACE`, `BUSY_MAX_MS`, `SHELL_REPEAT`, `STALE_MS`, `ABANDONED_MS`, `TERMINAL`: wake and
  staleness timing for the deck.
- `LADDER`, `INTERACTIVE`, `NEVER`: the refusal text, the interactive-command patterns and the
  catastrophic-path set.
- `QUOTA_PCT = 85` (override `CLAUDE_QUOTA_ECONOMY_PCT`), `HEAVY = /opus|fable/i`: quota economy.

## Internal Architecture

### Session states (`phaseState`)

Phase: `starting` → `working` ↔ `idle`. Then `finalizing` (sticky, set when `completion-handler` is
spawned) → `finished` (sticky) → `done`.

Gated member: `working` while a turn runs. When the turn ends, `settleGated($)` picks one of:
- `closed`: sticky. `swarm.py gate closed` was seen.
- `background`: the turn ended while `$.agent.list()` shows an agent of its own in a `LIVE`
  status, usually a backgrounded Agent call. Nobody is needed, because Claude Code wakes the
  session when that work ends. `waitingSince` is null.
- `proposal`: `swarm.py gate proposal` was the last gate.
- `waiting`: any other stop.

`settleGated` is the only place where `phaseState` and `waitingSince` change together.
`waitingSince` is stamped only on entry to `proposal` or `waiting`, so a wait counts from the
moment the last agent ended, not from when the turn ended. The heartbeat calls `settleGated` only
while the row is in `background`. If the agent listing throws, `liveAgents` returns false and the
row reads `proposal` or `waiting` as it did before `background` existed.

### Key internal functions

- `publish($)`: writes this session's row (`swarm/<slug>/...`, one key per phase or member),
  guarded by `ownsRow` (session id plus the `CLAIM_MS` takeover; headless sessions never write).
- `shown(row, now)`: maps a stored row to its deck label, colour, `alarm` and `needs`. Staleness
  overrides the reported status (`QUIET`, `stale`). A gated row reads `BACKGROUND` (cyan, no
  `needs`) when its status is `background`, or when it is `proposal`/`waiting` but one of its
  shells has `agent === true` (`agentShell(row)`). That covers members still on an older mod.
  `needs: 'proposal'` gives `PROPOSAL` (magenta) and `needs: 'waiting'` gives `WAITING` (yellow).
- `draw($, e)`: renders the pane. It counts `proposals` and `stopped` separately and adds one hint
  per kind. PROPOSAL: answer `"go"` / `"no"` in the member's window. WAITING: it stopped without a
  proposal, so open its window to see why it stopped.
- `refresh($)`, `attention`, `changes`, `wake`: the coordinator's backstop wakes, with the grace
  table documented in `README.md`.
- `guard`, `shellGuard`, `leaseGuard`, `autoAnswer`, `catastrophe`: the refusals and the
  permission auto-answer.
- `attachPlan`, `planGraph`, `resumeIndex`: the plan-set context block.
- `reading`, `quota`, `refreshQuota`, `modelGuard`, `verifierGuard`: quota economy. Writes
  `~/.claude/swarm-deck/quota.json`.

### Data flow

Identity env (from `swarm.py spawn` / `launch`) → `session.start` arms the guards and the
heartbeat. Turn and tool events update the module state, and `publish` writes it to `$.store`.
Another session's `/fleet` / band reads the rows through `$.store.keys()`, maps them with
`shown`, draws them, and may call `$.ui.notify` or `$.prompt.submit` (coordinator only).
`swarm.py` reads the gate words, `.runtime.json` and the quota file. The mod reads the ledger and
the runtime facts. `swarm.py` remains the single owner of those formats.

## Dependencies

### External packages
None. Only the Claude Code mod runtime (`$` API: `store`, `clock`, `agent.list`, `ui`, `prompt`,
`env`, `session`, shell exec). Requires Claude Code v2.1.287+.

### Internal (repo) dependencies
- `skills/swarm/swarm.py`: identity env, `gate`, `lease`, `verify`/`reap`/`land` commands the mod
  reads off command lines, `.runtime.json`, `doctor` (checks the mod is in
  `CLAUDE_CODE_PLUGIN_DIRS`).
- `skills/swarm/plan_graph.py`: plan resolution for the attached context block.
- `skills/swarm/lease.py`: the FIFO lease the Bash guard rewrites commands through.

## Reverse Dependencies

- `commands/analyze-orchestrator.md`: relies on the attached plan-set block, the wake, the quota
  line and the permission auto-answer.
- `commands/brainstorm.md`: a gated member. It waits by ending its turn. The deck reads
  `PROPOSAL` / `WAITING` / `BACKGROUND` / `closed` from it.
- `commands/implement.md`: gets its phase's plan block.
- `skills/swarm/swarm.py`: writes the env and the files the mod reads, and reads `quota.json`.

## Concurrency

Not concurrent in-process. Concurrency is across sessions: every session on the machine shares
`$.store`. Each session writes only its own key (`ownsRow`), and readers reassemble sets with
`$.store.keys()`. A row is taken over only after `done` or `CLAIM_MS` of silence. Wakes require
agreement across two refreshes where noted.

## Error Handling

- Gating hooks fail closed. `guard` and `shellGuard` carry `.catch` handlers that re-issue the
  refusal (`claude plugin validate` reports "gating hook with .catch").
- Non-gating hooks fail open: `.catch(($, e, next) => next(e))`. The plan block, quota economy,
  lease rewrite and auto-answer all step aside on error.
- `liveAgents` swallows listing errors and returns false, so a gated member is never left in an
  unconfirmable `background`.

## Performance

The heartbeat is one `$.store.set` per 15 s per session, outside any turn, with no token cost. The
deck refresh is a timer in the viewing session. `plan_graph.py` and the quota read run as
subprocesses on `prompt.submit`.

## Usage

### Initialization
Load from the repo, not via `sync.sh`:
```jsonc
{ "env": { "CLAUDE_CODE_PLUGIN_DIRS": "/path/to/claude-commands/mods/swarm-deck" } }
```

### Develop
```bash
claude plugin validate .
claude plugin test        # tests/*.test.ts, offline
claude --plugin-dir .
```

### Gotchas
- Outside a swarm the guard, heartbeat and rows are dormant. Only quota economy and leases run in
  every session.
- A phase never gains gated states, and an unknown `SWARM_KIND` is a phase. Tests pin both.
- `BACKGROUND` lights no band, counts toward no "waiting for you" total and sends no notification.
  The row turns `PROPOSAL`/`WAITING` on the heartbeat after the last agent ends, so up to 15 s
  late.
- `closed` stays sticky whatever agents are still running.
- `lifecycle.test.ts` "said goodbye is never quiet" can time out at 5 s on slow machines. This
  happens on base too.

## Notes

Documentation Created: 2026-12-10 (via /update-readme during P1-CL-A029, which added the gated
`BACKGROUND` state and the per-kind PROPOSAL/WAITING hint). The user-facing narrative and the
"why" of each piece live in `mods/swarm-deck/README.md`.
