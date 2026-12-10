# Plan: swarm-deck — a gated member waiting on its own background agent is not waiting for a person

**Slug:** deck-background-not-waiting
**Date:** 2026-12-10 08:06 WIB
**Analysis:** `.workflows/analyze/20261210-080610-FA63_code_analyzer.md`
**Worktree:** `/home/miftah/.worktrees/claude-commands/deck-background-not-waiting`
**Branch:** `feature/deck-background-not-waiting` (base: `HEAD` @ `381e977`)
**Phases:** 1
**Status:** complete
**Coordinator:** —

---

## Why

From note 8-N51: "there is a bug in fleet sidepanel P1-CC-A005 is NOT waiting for me, it is waiting for a background agent to finish. it's good that we can detect background agent waiting, but we need to differentiate it with waiting for human permission"

EXPECTED (same note): "a gated session whose turn ended with a live background agent (or shell) of its own gets a distinct state on the deck (for example RUNNING or BACKGROUND), lights no band and raises no notification; WAITING stays for a stop with nothing running that needs a person."

And: "Note also that "go" had already been given in that window, so the hint "go to implement" is wrong for this row."

## Requirements

| ID | What the user asked for (verbatim) | Phases |
|---|---|---|
| R1 | "it's good that we can detect background agent waiting, but we need to differentiate it with waiting for human permission" | 1 |
| R2 | "Note also that "go" had already been given in that window, so the hint "go to implement" is wrong for this row." | 1 |

### Acceptance Criteria

| ID | Pattern | Criterion | Phases | Journeys |
|---|---|---|---|---|
| R1.1 | event | WHEN a gated member's main-loop turn ends while `$.agent.list()` reports one of its agents `pending`, `running` or `waiting` THE SYSTEM SHALL publish its row with status `background` and `waitingSince` null | 1 | P1.J1 |
| R1.2 | state | WHILE a gated member's row is `background` THE SYSTEM SHALL draw it as `BACKGROUND` on /fleet, count it in no "waiting for you" line, light no band and send no notification to its launcher | 1 | P1.J4 |
| R1.3 | event | WHEN a `background` row's last live agent has ended and no new turn has started THE SYSTEM SHALL move the row to `proposal` or `waiting` as its gate says, stamping `waitingSince` at that moment | 1 | P1.J2 |
| R1.4 | unwanted | IF `$.agent.list()` throws THEN THE SYSTEM SHALL publish the row exactly as before this change (`proposal`, `waiting` or `closed` by its gate) | 1 | P1.J3 |
| R1.5 | unwanted | IF a gated row reads `waiting` or `proposal` while its `shells` list a subagent's running shell THEN THE SYSTEM SHALL show it as `BACKGROUND` and not as waiting for a person | 1 | P1.J5 |
| R2.1 | state | WHILE a gated row needs a person only because it stopped (`WAITING`, no proposal) THE SYSTEM SHALL not tell the person to answer "go" to implement, and SHALL say instead to open that session's window to see why it stopped | 1 | P1.J6 |

## Scope

**In scope:** `mods/swarm-deck/hooks/register.js` (the member's turn-end and heartbeat state, `shown()`, `draw()` hint), `mods/swarm-deck/tests/gated.test.ts`, `mods/swarm-deck/README.md` (state table, gated section), `commands/brainstorm.md` Stage 2's stop sentence.
**Out of scope:** phases (non-gated rows) keep `idle`/`finished` as now. Background Bash shells of the main loop have no listing API, so they are not detected member-side. The `SHELL` long-shell alarm is unchanged. The "ui.render hook skipped: ran past its 10s budget" symptom was not investigated.

## Invariants

1. A phase row (kind `phase`) never gets status `background`, and its behaviour is byte-for-byte unchanged.
2. Telemetry never refuses work: any `$.agent.list()` failure falls back to today's state, and nothing new throws out of a hook.
3. `closed` stays sticky: a closed gated member never reads `background`.
4. `claude plugin test` passes in `mods/swarm-deck` (all existing tests plus the new ones).

## Phases

| # | Title | Satisfies | Package | Files | Depends on | Difficulty | Plan | TaskID | Card |
|---|-------|-----------|---------|-------|-----------|------------|------|--------|------|
| 1 | BACKGROUND state for gated members, and a state-aware hint | R1, R2 | `mods/swarm-deck` | 4 | — | NORMAL | `.workflows/plan/deck-background-not-waiting/phase-1.md` | P1-CL-A029 | — |

### Phase 1 — BACKGROUND state for gated members, and a state-aware hint
**Satisfies:** R1, R2 (one small mod change; splitting it would leave two halves editing the same `shown()`/`draw()` code)
**Owns:** everything in Scope.
**Does not touch:** `skills/swarm/swarm.py`, phase-row behaviour, the lease, quota and guard code.
**Exit criteria:** `claude plugin test` green in `mods/swarm-deck`, with new tests covering R1.1 through R2.1. `claude plugin validate .` is clean. README and brainstorm.md describe `BACKGROUND`.

## Reconciliation Log

| Conflict | Phases | Resolution |
|---|---|---|
| single phase — nothing to reconcile | 1 | — |

## Decisions

| Fork | Chosen | Rung |
|---|---|---|

## Open Questions

## Rollback

Revert the phase's commit; the mod is redeployed by `./sync.sh`.

## Next

Execute the phases one at a time, starting at phase 1:

    /implement -f .workflows/plan/DECK_BACKGROUND_NOT_WAITING_PLAN.md --phase 1
