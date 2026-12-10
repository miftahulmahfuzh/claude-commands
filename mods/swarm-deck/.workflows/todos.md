# Todos — mods/swarm-deck

**Package Path**: `mods/swarm-deck`
**Package Code**: CL

---

## Active Tasks

_No active tasks._

---

## Completed Tasks

- [x] **P1-CL-A029** Phase 1: BACKGROUND state for gated members, and a state-aware hint
  - **Difficulty**: NORMAL
  - **Type**: Bug
  - **Context**: Owns mods/swarm-deck/hooks/register.js (turn-end/heartbeat state, shown(), draw() hint), mods/swarm-deck/tests/gated.test.ts, mods/swarm-deck/README.md, commands/brainstorm.md Stage 2 stop sentence. Exit criteria: `claude plugin test` green in mods/swarm-deck with new tests covering R1.1–R2.1; `claude plugin validate .` clean; README and brainstorm.md describe BACKGROUND.
  - **Status**: completed
  - **Plan Set**: `.workflows/plan/DECK_BACKGROUND_NOT_WAITING_PLAN.md` (phase 1 of 1)
  - **Satisfies**: R1 — "it's good that we can detect background agent waiting, but we need to differentiate it with waiting for human permission"; R2 — "Note also that "go" had already been given in that window, so the hint "go to implement" is wrong for this row." · criteria: R1.1, R1.2, R1.3, R1.4, R1.5, R2.1
  - **Depends on**: —
  - **Plan**: `.workflows/plan/P1-CL-A029.md`
  - **Completed**: 2026-12-10 08:19
  - **Method**: /implement
  - **Files**: mods/swarm-deck/hooks/register.js, mods/swarm-deck/tests/gated.test.ts, mods/swarm-deck/README.md, commands/brainstorm.md, mods/swarm-deck/.workflows/todos.md, mods/swarm-deck/.workflows/plan/P1-CL-A029.md, .workflows/plan/DECK_BACKGROUND_NOT_WAITING_PLAN.md
  - **Proof**: verified-first-pass — 6 journeys, evidence /tmp/claude-1000/-home-miftah--worktrees-claude-commands-deck-background-not-waiting/4492bfae-f5b3-456d-8863-5516e840396e/scratchpad/test2.log
  - **Drift**:
    - Exit criterion '130 pass, 0 fail' reads 129 pass / 1 fail. The 1 is the pre-existing lifecycle.test.ts 5s timeout ('said goodbye is never quiet'), which also fails on base on this machine; not caused by this phase, and the test was not loosened.
    - Plan named a different last test in gated.test.ts; the new tests were appended at end of file as intended.
  - **Decided**:
    - Pre-existing timeout failure vs exit criterion '0 fail' -> proceed and record it; do not relax the test (a failing verification is never settled by relaxing the check; it reproduces on base).
    - TaskID package code CL (repo root todos.md is Package Code CL) rather than CC (surrounding convention, rung 6).
