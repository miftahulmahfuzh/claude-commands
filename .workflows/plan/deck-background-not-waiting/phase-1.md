# Phase 1: BACKGROUND state for gated members, and a state-aware hint

**Plan set:** `DECK_BACKGROUND_NOT_WAITING_PLAN.md`
**Analysis:** `.workflows/analyze/20261210-080610-FA63_code_analyzer.md`
**Satisfies:** R1, R2: a gated member whose turn ended on its own background agent is not shown as waiting for a person, and a row that stopped without a proposal is not told to answer "go"
**Criteria:** R1.1, R1.2, R1.3, R1.4, R1.5, R2.1
**Depends on:** none
**Difficulty:** NORMAL
**Package:** `mods/swarm-deck`

---

## Goal

Before this phase, a gated member's row reads `waiting` (or `proposal`) whenever its main loop's turn ends, including a turn that ended only because the model backgrounded an Agent call. The launcher's deck then draws `WAITING`, lights the band, counts the row as "waiting for you", notifies, and tells the person to answer "go". After this phase, such a turn end publishes `background`. The deck draws it as `BACKGROUND`, with no band, no count and no notification. The row moves to `proposal`/`waiting` only once nothing of its own is in flight, and that moment is stamped as `waitingSince`. The deck also treats a `waiting`/`proposal` row with a running subagent shell as `BACKGROUND`. The "go" hint now shows only for proposals. A row that stopped without one tells the person to open its window and see why it stopped.

**Root cause (Principle 6).** Reproduction: J1 below fails on today's code, because `status` reads `waiting` where `background` is expected. Cause: `mods/swarm-deck/hooks/register.js:2314-2320`, the gated branch of `turn.complete`, runs `phaseState = gatedRest()` with no look at the session's live agents. `shown()` (`register.js:906-932`) maps `waiting` to `needs: 'waiting'` without consulting `row.shells`. `draw()` (`register.js:1595-1600`) prints one fixed hint for every kind of wait.

## Interface Contract

**Deletes:** the local `waiting` counter in `draw()` (`register.js:1563`, `:1569`), replaced by `proposals` and `stopped`. Also deleted: the single hint string `'Answer in that session\'s own window: "go" to implement, "no" to close it.'` (`register.js:1599`), replaced by two state-specific strings.
**Renames:** none
**Creates:**
- `LIVE` constant (`register.js`, after `gatedRest`), `['pending', 'running', 'waiting']`
- `liveAgents($)` (`register.js`, after `LIVE`): returns `true` when `$.agent.list()` lists an agent whose status is in `LIVE`, and `false` otherwise, on a throw included
- `settleGated($)` (`register.js`, after `liveAgents`): the one place a gated member's `phaseState` and `waitingSince` change at rest
- `agentShell(row)` (`register.js`, before `byPhase`'s doc comment)
- a new row status value `background`. Only a gated member (`kind: 'brainstorm'`) writes it, to `swarm/<slug>/phase/<id>`
- a new deck view label `BACKGROUND` (color `cyan`, `alarm: false`, no `needs`)
- a new engine call `$.agent.list()` (from `turn.complete` and from the member heartbeat)
**Signature changes:** none
**Requires (from earlier phases):** none
**Leaves alone (owned by others):** `skills/swarm/swarm.py` (its `gate` vocabulary is unchanged). Also untouched: phase-row (`kind: 'phase'`) states and transitions, `longShells`/`SHELL`, leases, quota, guards, `attention()`, `alarm()` and `jump()`. Those three change behaviour only through `shown()`.

## Files

| File | Action | What changes |
|---|---|---|
| `mods/swarm-deck/hooks/register.js` | modify | `LIVE`, `liveAgents`, `settleGated` after `gatedRest` (:162). `turn.complete` gated branch calls `settleGated` (:2314-2320). Member heartbeat re-settles a `background` row (:2143-2145). `shown()` gets the `BACKGROUND` view and the shells backstop (after :925). New `agentShell` (before :934). `draw()` uses per-state counters and hints (:1563, :1569, :1595-1600) |
| `mods/swarm-deck/tests/gated.test.ts` | modify | append 9 tests after the last test (after :389) |
| `mods/swarm-deck/README.md` | modify | gated state table gets a `BACKGROUND` row (:65-72). The gated bullet (:138-139) describes `BACKGROUND` and the two hints |
| `commands/brainstorm.md` | modify | Stage 2 stop sentence (:208-209) gets the background exception |

## Implementation Steps

All line numbers are against base `381e977` (the worktree as cut). The edits are listed top of file to bottom. Each edit after the first lands at a line shifted by the lines added above it, so match on the quoted `old` text, not on the number.

### Step 1: Know when a gated member still has work in flight, and settle it in one place
**File:** `mods/swarm-deck/hooks/register.js:162` (directly after the closing `}` of `gatedRest()`, before the `/** The forks this phase settled alone` comment at :164)
**Change:** Insert the block below. Leave `gatedRest()` itself unchanged.
**Code:**
```js

/**
 * The agent states that mean work is still in flight. `idle` is a teammate between turns and
 * the rest have ended, so none of those keeps a session busy.
 */
const LIVE = ['pending', 'running', 'waiting']

/**
 * True when an agent of this session is still in flight -- a backgrounded Agent call above all.
 * False when none is, AND when the engine cannot say: a listing that fails leaves the row
 * reading what it read before `background` existed, never a new state nobody can confirm.
 */
async function liveAgents($) {
  try {
    const agents = await $.agent.list()
    return Array.isArray(agents) && agents.some(a => a !== null && typeof a === 'object' && LIVE.includes(a.status))
  } catch (err) {
    return false
  }
}

/**
 * Settle a gated member whose main loop is not in a turn. The ONE place its `phaseState` and
 * `waitingSince` change together, so a `background` row can never carry a wait's start time.
 *
 * A main-loop turn also ends when the model backgrounds an Agent call and stops to wait for
 * its notification. Claude Code wakes the session when that agent finishes, so nobody is
 * needed yet: the row reads `background`, and only once nothing of its own is in flight does
 * it read `proposal` or `waiting`, stamped at THAT moment. `closed` stays sticky whatever runs.
 */
async function settleGated($) {
  const rest = gatedRest()
  const state = rest !== 'closed' && (await liveAgents($)) ? 'background' : rest
  if (phaseState !== state) {
    waitingSince = state === 'proposal' || state === 'waiting' ? await $.clock.now() : null
  }
  phaseState = state
}
```
**Impact:** Nothing calls these yet, so behaviour is unchanged until Step 2. `liveAgents` never throws: it answers `false` on a throw and on a non-array result. In the test kit an unmocked `agent.list` throws `no implementation for agent.list` (verified), so every existing test keeps today's states.

### Step 2: The gated turn end goes through `settleGated`
**File:** `mods/swarm-deck/hooks/register.js:2314-2320` (inside `on('turn.complete', ...)`)
**Change:** Replace these lines:
```js
        // Its main loop stopped, so it is waiting on a person -- that is the whole meaning
        // of a gated member, and the reason no model has to remember to say so. Stamped
        // only on the way IN, so "waiting 12m" counts from when it began.
        const rest = gatedRest()
        if (phaseState !== rest) waitingSince = rest === 'closed' ? null : await $.clock.now()
        phaseState = rest
```
with:
**Code:**
```js
        // Its main loop stopped, so it is waiting on a person -- that is the whole meaning
        // of a gated member, and the reason no model has to remember to say so -- unless an
        // agent of its own is still running, which settleGated reads as `background`.
        await settleGated($)
```
The surrounding `if (gated()) { ... } else if (phaseState === 'finalizing') ...` structure and the `await publish($)` after it stay as they are.
**Impact:** Fixes R1.1. Stamping is unchanged for the old states. `turn.start` sets `working`, so a turn end into `proposal`/`waiting` still stamps `now`, and `closed` still sets `null` (`settleGated` sets `null` for anything that is not `proposal`/`waiting`). The phase branch (`else if`) is untouched, so a phase row never reads `background`.

### Step 3: The member heartbeat notices a background agent that ended
**File:** `mods/swarm-deck/hooks/register.js:2143-2145` (inside `session.start`, the `if (slug && phase)` branch, the first `$.clock.every(15000, ...)`. Do NOT touch the second one at :2175, the quota timer.)
**Change:** Replace:
```js
      $.clock.every(15000, async () => {
        await publish($)
      })
      await publish($)
    }
```
with:
**Code:**
```js
      $.clock.every(15000, async () => {
        // A backgrounded agent that ends while nothing re-invokes the session fires no hook
        // here, so the heartbeat is what notices it. Only from `background`: a turn.start
        // moves the row to `working`, so this never overrides a turn that has begun.
        if (gated() && phaseState === 'background') await settleGated($)
        await publish($)
      })
      await publish($)
    }
```
**Impact:** Fixes R1.3. A phase's heartbeat is byte-for-byte unchanged in effect, because `gated()` is false. A gated row that is not `background` is unaffected. While the agent is still live, `settleGated` keeps `background` and `waitingSince` stays `null`.

### Step 4: `shown()` draws `background`, and the subagent-shell backstop
**File:** `mods/swarm-deck/hooks/register.js:925` (in `shown()`, directly after the line `if (row.status === 'starting') return { label: 'starting', dim: true, alarm: false }` and before the `// A gated member that stopped is waiting on a person` comment)
**Change:** Insert the block below. It sits after the `done`/`closed`/`stale`/`QUIET`/`SHELL` checks, so `closed` stays sticky and a long subagent shell still reads `SHELL`. It sits before the `proposal`/`waiting` lines, so the backstop wins over them.
**Code:**
```js
  // A gated member whose turn ended on work of its own -- a backgrounded agent -- is not
  // waiting for anyone: Claude Code wakes it when that work ends. Nor is one that still reads
  // `waiting` or `proposal` while a subagent's shell runs, which is how a member still on the
  // mod before `background` existed shows the same thing. No `needs`: no band, no count, no
  // notification.
  if (row.status === 'background' || ((row.status === 'proposal' || row.status === 'waiting') && agentShell(row))) {
    return { label: 'BACKGROUND', color: 'cyan', alarm: false }
  }
```
**File:** `mods/swarm-deck/hooks/register.js:934` (directly before the `/**` that opens the doc comment of `byPhase`, `* Order rows the way a person counts them: ...`)
**Change:** Insert:
**Code:**
```js
/** True when one of a row's running shells belongs to a subagent, not to its main loop. */
function agentShell(row) {
  return Array.isArray(row.shells) && row.shells.some(s => s !== null && typeof s === 'object' && s.agent === true)
}

```
**Impact:** Fixes R1.2 and R1.5. The view has no `needs`, so `attention()` (:970) never notifies for it, `alarm()` (:1688) lights nothing for it, and `draw()` counts it in no "waiting for you" line. These functions all read `shown()` and are not edited. `launched()` keeps adopting a set whose only live member reads `BACKGROUND`, because the label is not `done`/`stale`/`closed`, which is correct. `jump()` keeps the row's go-to-window button. `'BACKGROUND'` is 10 characters, exactly the `padEnd(10)` width of the label column.

### Step 5: One hint per kind of wait in `draw()`
**File:** `mods/swarm-deck/hooks/register.js:1563`
**Change:** Replace `  let waiting = 0` with:
**Code:**
```js
  let proposals = 0
  let stopped = 0
```
**File:** `mods/swarm-deck/hooks/register.js:1569`
**Change:** Replace `    if (view.needs) waiting += 1` with:
**Code:**
```js
    if (view.needs === 'proposal') proposals += 1
    else if (view.needs === 'waiting') stopped += 1
```
**File:** `mods/swarm-deck/hooks/register.js:1595-1600`
**Change:** Replace:
```js
  if (waiting > 0) {
    children.push(Text({ children: [' '] }))
    children.push(Text({ color: 'magenta', children: [waiting + ' waiting for you'] }))
    children.push(Text({ dimColor: true,
      children: ['Answer in that session\'s own window: "go" to implement, "no" to close it.'] }))
  }
```
with:
**Code:**
```js
  // One hint per kind of wait. "go" answers a proposal; a session that stopped without one has
  // already had its go-ahead, or never asked for one, so telling the person to say "go" there
  // sends them to give an answer nobody is waiting for.
  if (proposals + stopped > 0) {
    children.push(Text({ children: [' '] }))
    children.push(Text({ color: 'magenta', children: [(proposals + stopped) + ' waiting for you'] }))
    if (proposals > 0) {
      children.push(Text({ dimColor: true,
        children: ['PROPOSAL: answer in that session\'s own window, "go" to implement, "no" to close it.'] }))
    }
    if (stopped > 0) {
      children.push(Text({ dimColor: true,
        children: ['WAITING: it stopped without a proposal. Open that session\'s own window to see why it stopped.'] }))
    }
  }
```
**Impact:** Fixes R2.1. The count line keeps its exact wording, so the existing test that checks `'1 waiting for you'` still passes. `needs` has only the two values `proposal` and `waiting` today, so the sum equals the old `waiting` counter.

### Step 6: Tests
**File:** `mods/swarm-deck/tests/gated.test.ts:389` (append after the final `})` of the last test, `launching a gated member starts the launcher's deck, ...`)
**Change:** Append the block below. It reuses the file's own helpers (`asMember`, `asLauncher`, `world`, `storeSpy`, `member`, `turn`, `PANE`, `BAND`, `GATE`, `ROW`, `SET`, `ID`) and mocks only the engine op `agent.list`, the way the file mocks every other op. Apart from that op, the tests drive the real hooks: `session.start`, `turn.*`, `tool.call`, the clock, `/fleet`, and the pane and band renders.
**Code:**
```ts

// ----------------------------------------------------- waiting on its own work, not on a person

/** One agent of the session as `$.agent.list()` names it. */
function agent(status: string) {
  return { id: 'a-' + status, description: 'Ship ' + ID + ' to staging', type: 'general-purpose', status }
}

/** A subagent's foreground shell, as `watch` publishes it. */
function subagentShell(startedAt: number) {
  return { command: 'for i in $(seq 1 18); do glab api projects/:id/jobs/18643; sleep 10; done', startedAt, agent: true }
}

test('a gated member whose turn ends on its own background agent is BACKGROUND, not waiting', async ($, on) => {
  asMember(on)
  mock.clock(on)
  const saved = storeSpy(on)
  let agents: any[] = [agent('running')]
  on('agent.list', () => ({ value: agents }))
  const row = () => saved.get(ROW) as any

  await $.session.start(START)
  // The go-ahead came, and the session backgrounded an Agent call and ended its turn to wait
  // for it. Claude Code will wake it; nobody has to.
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'implementing' }) })
  expect(row().status).toBe('background')
  expect(row().waitingSince).toBe(null)

  // Every live status counts; an idle teammate and an ended agent do not.
  agents = [agent('pending')]
  await turn($)
  expect(row().status).toBe('background')
  agents = [agent('waiting')]
  await turn($)
  expect(row().status).toBe('background')
  agents = [agent('idle'), agent('completed'), agent('failed'), agent('killed')]
  await turn($)
  expect(row().status).toBe('waiting')
  expect(row().waitingSince).toBe(0)
})

test('a BACKGROUND member settles on the heartbeat once its last agent ends, stamped then', async ($, on) => {
  asMember(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on)
  let agents: any[] = [agent('running')]
  on('agent.list', () => ({ value: agents }))
  const row = () => saved.get(ROW) as any

  await $.session.start(START)
  await turn($)
  expect(row().status).toBe('background')

  // Still running: a heartbeat changes nothing.
  await clock.advance(15000)
  expect(row().status).toBe('background')
  expect(row().waitingSince).toBe(null)

  // It ended and nothing woke the session: now it is waiting, counted from now.
  agents = [agent('completed')]
  await clock.advance(15000)
  expect(row().status).toBe('waiting')
  expect(row().waitingSince).toBe(30000)
})

test('a BACKGROUND member with a proposal posted settles to PROPOSAL, and a new turn wins', async ($, on) => {
  asMember(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on)
  let agents: any[] = [agent('running')]
  on('agent.list', () => ({ value: agents }))
  const row = () => saved.get(ROW) as any

  await $.session.start(START)
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'proposal' }) })
  expect(row().status).toBe('background')
  agents = []
  await clock.advance(15000)
  expect(row().status).toBe('proposal')
  expect(row().waitingSince).toBe(15000)

  // Background again, then a turn starts before the agent ends: the heartbeat must not
  // override the turn that is running.
  agents = [agent('running')]
  await turn($)
  expect(row().status).toBe('background')
  await $.turn.start({ turnId: 'next' })
  agents = []
  await clock.advance(15000)
  expect(row().status).toBe('working')
})

test('a member that cannot list its agents reads exactly as it did before BACKGROUND existed', async ($, on) => {
  asMember(on)
  mock.clock(on)
  const saved = storeSpy(on)
  on('agent.list', () => { throw new Error('agent.list is unavailable') })
  const row = () => saved.get(ROW) as any

  await $.session.start(START)
  await turn($)
  expect(row().status).toBe('waiting')
  expect(row().waitingSince).toBe(0)
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'proposal' }) })
  expect(row().status).toBe('proposal')
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'closed' }) })
  expect(row().status).toBe('closed')
  expect(row().waitingSince).toBe(null)
})

test('a closed member and a phase never read BACKGROUND, whatever is still running', async ($, on) => {
  asMember(on)
  mock.clock(on)
  const saved = storeSpy(on)
  on('agent.list', () => ({ value: [agent('running')] }))

  await $.session.start(START)
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'closed' }) })
  expect((saved.get(ROW) as any).status).toBe('closed')
})

test('a phase with a live agent still reads idle at the end of its turn', async ($, on) => {
  mock.env(on, { SWARM_SLUG: 'write-gate', SWARM_PHASE: '2', SWARM_COORDINATOR: 'impl-write-gate' })
  on('session.id', () => ({ value: 'phase-2' }))
  world(on)
  mock.clock(on)
  const saved = storeSpy(on)
  on('agent.list', () => ({ value: [agent('running')] }))

  await $.session.start(START)
  await turn($)
  expect((saved.get('swarm/write-gate/phase/2') as any).status).toBe('idle')
})

test('the launcher draws a BACKGROUND member as such, and is asked for nothing', async ($, on) => {
  const { told } = asLauncher(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member(),
  })

  await $.session.start(START)
  for (const at of [15000, 30000, 45000]) {
    saved.set(ROW, member({ status: 'background', gate: 'implementing', updatedAt: at }))
    await clock.advance(15000)
  }
  // Three refreshes of the same state: a `waiting` row would have been announced by now.
  expect(told).toEqual([])

  await $.command.run({ command: 'fleet', args: '' })
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /BACKGROUND/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /WAITING/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /waiting for you/ })).toBeUndefined()
  await ui.unmount()
  const band = await $.ui.mount(BAND)
  expect(await band.find({ type: 'Text', text: /waiting for/ })).toBeUndefined()
  await band.unmount()
})

test('a row still reading WAITING or PROPOSAL while a subagent\'s shell runs is drawn BACKGROUND', async ($, on) => {
  const { told } = asLauncher(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member(),
  })

  await $.session.start(START)
  // What a member on the mod before BACKGROUND publishes: `waiting`, with its subagent's
  // deploy poll in `shells`.
  for (const at of [15000, 30000, 45000]) {
    saved.set(ROW, member({ status: 'waiting', gate: 'implementing', waitingSince: 15000, updatedAt: at,
                            shells: [subagentShell(15000)] }))
    await clock.advance(15000)
  }
  expect(told).toEqual([])
  await $.command.run({ command: 'fleet', args: '' })
  let ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /BACKGROUND/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /waiting for you/ })).toBeUndefined()
  await ui.unmount()
  const band = await $.ui.mount(BAND)
  expect(await band.find({ type: 'Text', text: /waiting for/ })).toBeUndefined()
  await band.unmount()

  saved.set(ROW, member({ status: 'proposal', gate: 'proposal', waitingSince: 45000, updatedAt: 45000,
                          shells: [subagentShell(30000)] }))
  await $.command.run({ command: 'fleet', args: '' })
  ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /BACKGROUND/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /PROPOSAL/ })).toBeUndefined()
  await ui.unmount()
})

test('a member that stopped without a proposal is not answered with "go"', async ($, on) => {
  asLauncher(on)
  mock.clock(on)
  const saved = storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member({ status: 'waiting', gate: 'implementing', waitingSince: 0 }),
  })

  await $.session.start(START)
  await $.command.run({ command: 'fleet', args: '' })
  let ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: '1 waiting for you' })).toBeDefined()
  // It already had its go-ahead: "go" is an answer nobody is waiting for.
  expect(await ui.find({ type: 'Text', text: /"go" to implement/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /Open that session's own window to see why it stopped/ })).toBeDefined()
  await ui.unmount()

  // Beside a proposal, each wait gets its own hint.
  saved.set('swarm/' + SET + '/phase/P2-CC-A002',
    member({ phase: 'P2-CC-A002', session: 'other', pane: '%48', status: 'proposal', gate: 'proposal', waitingSince: 0 }))
  await $.command.run({ command: 'fleet', args: '' })
  ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: '2 waiting for you' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /"go" to implement, "no" to close it/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /see why it stopped/ })).toBeDefined()
  await ui.unmount()
})
```
**Impact:** Planning ran these tests against a scratch copy of the mod with Steps 1-5 applied, and the full suite passed: `130 pass, 0 fail` (121 existing + 9 new). `claude plugin validate .` passed as well. Against the unfixed `register.js`, 6 of the new tests fail, the R1.1, R1.3, R1.2, R1.5 and R2.1 ones. The R1.4 test and the two invariant tests pass on both versions, as regression guards should.

### Step 7: README: the state and the hints
**File:** `mods/swarm-deck/README.md:65` and `:71-72`
**Change:** In the sentence before the gated table, replace `A **gated member** (a \`/brainstorm\` session) has three more, because unlike a phase it is` with `A **gated member** (a \`/brainstorm\` session) has four more, because unlike a phase it is`. Then insert this row between the `WAITING` row (:71) and the `closed` row (:72):
**Code:**
```markdown
| `BACKGROUND` | its turn ended while an agent of its own is still running (a backgrounded Agent call), or a subagent's shell is still running: nobody is needed, Claude Code wakes it when that work ends. No band, no count, no notification. It turns `PROPOSAL` or `WAITING` once nothing of its own is in flight | cyan |
```
**File:** `mods/swarm-deck/README.md:138-139`
**Change:** Replace the bullet
```markdown
- reports `WAITING` whenever its main loop has stopped, with no help from the model. A gated
  session that is not working is waiting for someone by construction.
```
with:
**Code:**
```markdown
- reports `WAITING` whenever its main loop has stopped, with no help from the model. A gated
  session that is not working is waiting for someone by construction, unless its turn ended
  on work of its own: while `$.agent.list()` shows one of its agents `pending`, `running` or
  `waiting`, it reports `BACKGROUND` instead. Its heartbeat moves it to `PROPOSAL` or `WAITING`,
  stamping the wait from then, once that work ends. If the listing fails, it reports what it
  always did. The deck also draws a `WAITING` or `PROPOSAL` row whose shells include a
  subagent's as `BACKGROUND`.
- words the deck's hint by the kind of wait: a `PROPOSAL` is answered `"go"` or `"no"` in the
  member's window; a `WAITING` row already had its go-ahead (or never asked), so the hint says
  to open its window and see why it stopped.
```
**Impact:** Documentation only.

### Step 8: brainstorm.md: a background wait is not a stop
**File:** `commands/brainstorm.md:208-209`
**Change:** Replace:
```markdown
It tells the deck the proposal is no longer waiting. From here a stop means something went
wrong, and the deck says so.
```
with:
**Code:**
```markdown
It tells the deck the proposal is no longer waiting. From here a stop means something went
wrong, and the deck says so (`WAITING`). Ending a turn to wait for a backgrounded agent of your
own is not a stop: the deck shows `BACKGROUND`, and you are woken when the agent finishes.
```
**Impact:** Prompt text only. Deploy is `./sync.sh` from the main checkout after the set lands (see Handoffs).

## Principles applied

- Fix root causes: the plan names the reproduction (J1 fails on today's code with `status` `waiting`) and the cause line (`register.js:2314-2320`, the unconditional `gatedRest()` at turn end) before any change.
- Make illegal states unrepresentable: `phaseState` and `waitingSince` for a gated member at rest change only inside `settleGated`. `waitingSince` is set to a time for `proposal`/`waiting` and to `null` for everything else. A `background` row carrying a wait's start time therefore cannot be built, and the turn end and the heartbeat cannot disagree. Two hand-written copies of the stamping rule could have.
- Laziness protocol: there is no new timer, store key or module. The R1.3 re-check rides the existing member heartbeat, and the R1.5 backstop reuses the `shells` the row already publishes. `attention()`, `alarm()` and `launched()` are not edited, because they already derive everything from `shown()`.
- Test behavior, not implementation: the tests drive real hooks (`turn.*`, `tool.call`, the clock, `/fleet`, the pane and band renders) and assert on the published row, the rendered text and the notifications. The only mock added is the engine op `agent.list`, which is outside the unit.

## Verification

**Build:** none (plain JS module). `cd /home/miftah/.worktrees/claude-commands/deck-background-not-waiting/mods/swarm-deck && claude plugin validate .`
**Tests:** `cd /home/miftah/.worktrees/claude-commands/deck-background-not-waiting/mods/swarm-deck && claude plugin test`
**Proof:** The real artifact is the mod running inside the Claude Code mod test runner. `claude plugin test` loads `hooks/register.js` the way a session does, offline, and drives its hooks, clock, store and renders. `claude plugin test` has no name filter, so each journey runs the whole suite and greps for its test's pass line plus the summary.
- Harness: `no harness` (the repo has no `.claude/skills/verify-*`). The suite is run instead, from `MOD=/home/miftah/.worktrees/claude-commands/deck-background-not-waiting/mods/swarm-deck`
- Feature-map entries: none (the repo has no `features/` directory)
- Journeys:
  - **J1** · traces R1.1 — `cd $MOD && claude plugin test 2>&1 | grep -F -e '(pass) a gated member whose turn ends on its own background agent is BACKGROUND, not waiting' -e ' 0 fail'` → passes when both lines print. On the unfixed `register.js` this test prints `(fail)`, which reproduces the bug.
  - **J2** · traces R1.3 — `cd $MOD && claude plugin test 2>&1 | grep -F -e '(pass) a BACKGROUND member settles on the heartbeat once its last agent ends, stamped then' -e '(pass) a BACKGROUND member with a proposal posted settles to PROPOSAL, and a new turn wins' -e ' 0 fail'` → passes when all three lines print
  - **J3** · traces R1.4 — `cd $MOD && claude plugin test 2>&1 | grep -F -e '(pass) a member that cannot list its agents reads exactly as it did before BACKGROUND existed' -e ' 0 fail'` → passes when both lines print
  - **J4** · traces R1.2 — `cd $MOD && claude plugin test 2>&1 | grep -F -e '(pass) the launcher draws a BACKGROUND member as such, and is asked for nothing' -e ' 0 fail'` → passes when both lines print
  - **J5** · traces R1.5 — `cd $MOD && claude plugin test 2>&1 | grep -F -e "(pass) a row still reading WAITING or PROPOSAL while a subagent's shell runs is drawn BACKGROUND" -e ' 0 fail'` → passes when both lines print
  - **J6** · traces R2.1 — `cd $MOD && claude plugin test 2>&1 | grep -F -e '(pass) a member that stopped without a proposal is not answered with "go"' -e ' 0 fail'` → passes when both lines print
- Neighbor check: phase rows and the existing gated flow. `cd $MOD && claude plugin test 2>&1 | grep -F -e '(pass) a phase with a live agent still reads idle at the end of its turn' -e '(pass) a closed member and a phase never read BACKGROUND, whatever is still running' -e '(pass) a phase never gains the waiting states, whatever it runs' -e "(pass) \`swarm.py gate\` is the session's own word, and it survives a follow-up question" -e '(pass) the launcher is notified once per wait, and never for history or a blink' -e ' 0 fail'` passes when all six lines print, with a summary of `130 pass` and ` 0 fail`. Then `cd $MOD && claude plugin validate .` passes when it prints `Validation passed`.
- Cost: none (offline, no LLM turns)
**Exit criteria:** `claude plugin test` in `mods/swarm-deck` reports `130 pass` and `0 fail`. `claude plugin validate .` prints `Validation passed`. `grep -c BACKGROUND mods/swarm-deck/README.md` is at least 2. `grep -F 'not a stop' commands/brainstorm.md` prints the new Stage 2 sentence. `grep -F '"go" to implement, "no" to close it.' mods/swarm-deck/hooks/register.js` prints only the `PROPOSAL:` hint line.

## Handoffs

- **Deploy:** the mod loads straight from the main checkout (`CLAUDE_CODE_PLUGIN_DIRS`, `README.md` "Install"), so landing on `main` deploys it. Running sessions pick it up on their next start. `commands/brainstorm.md` needs `./sync.sh` from the main checkout after the set lands. Do not run it from this worktree, which would deploy unmerged text into `~/.claude/`. This belongs to the landing step (completion-handler), not to an implementation step.
- **Out of scope, not planned:** a main loop's own backgrounded Bash (`run_in_background`) has no listing API in the mod surface, so it is not detected member-side and still reads `WAITING`. Also not planned: the "ui.render hook skipped: ran past its 10s budget" symptom in note 8-N51. Each needs its own card if wanted.
- No other phase exists, so no criterion is handed off. Every owned criterion is traced.

## Rollback

Revert this phase's commit (`git revert <sha>`). Members on the reverted mod go back to publishing `waiting`/`proposal` at every turn end. A `background` row left in the store by a reverted member reads `idle` on the old deck (the unknown-status fallback in `shown()`), and its next heartbeat overwrites it.
