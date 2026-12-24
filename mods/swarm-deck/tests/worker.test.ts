import { expect, mock, test } from 'claude-code/testing'

// A WORKER: a session /token-maxxing N fanned out. It is on the deck the way a brainstorm is,
// with no ledger, but it never waits for a person, and being traced gives it no new permission.

const START = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const
const USAGE = { value: { startedAt: 0, context: { tokens: 1, window: 100, percent: 1 }, rateLimits: [], cost: {} } }
const LAUNCHER = '2d05c4ed-3d3d-485d-9885-76fd46d21018'
const SID = 'cc82dfca-26ee-4b45-bcb3-dd85d1c8d0dc'
const SET = 'tokenmax-orch-2026-12-24'
const ID = 'db-backup'
const ROW = 'swarm/' + SET + '/phase/' + ID
const DERIVED = 'swarm/tokenmax-2d05c4ed/phase/' + ID
const GATE = 'python3 ~/.claude/skills/swarm/swarm.py gate '
const MINUTE = 60000

const PANE = {
  plugin: 'swarm-deck', component: 'Pane', requestId: 'fleet', surface: 'terminal',
  viewport: { columns: 120, rows: 40 },
  props: { title: 'swarm', isFocused: true, bodyColumns: 64, placement: 'dock', scroll: { offset: 0, bodyRows: 20 }, view: {} },
} as const
const BAND = {
  plugin: 'swarm-deck', component: 'AbovePrompt', requestId: 'band', surface: 'terminal',
  viewport: { columns: 120, rows: 40 },
  props: { hasSurvey: false, isWorking: false, maxRows: 4, bodyColumns: 100, scroll: { offset: 0, bodyRows: 4 }, view: {} },
} as const

function storeSpy(on: any, seed: Record<string, unknown> = {}) {
  const saved = new Map<string, unknown>(Object.entries(seed))
  on('store.get', ($: any, e: any) => ({ value: saved.get(e.key) }))
  on('store.set', ($: any, e: any) => { saved.set(e.key, e.value); return { value: undefined } })
  on('store.keys', () => ({ value: [...saved.keys()] }))
  return saved
}

function world(on: any, name = 'mcp-notes-1f', percent = 0) {
  on('session.usage', () => ({ value: { ...USAGE.value, context: { ...USAGE.value.context, percent } } }))
  on('session.start', () => ({ cwd: '/work' }))
  on('session.repo', () => ({ value: { root: '/work', remote: null } }))
  on('process.hookEnv', () => ({ value: { CLAUDE_PID: '4242' } }))
  on('fs.read', ($: any, e: any) => {
    if (e.path === '/home/me/.claude/sessions/4242.json') return { value: JSON.stringify({ pid: 4242, sessionId: SID, name }) }
    // What 2.1.357 answers. A test that faked this read passed while no real worker was seen.
    if (e.path.startsWith('/proc/4242/')) throw new Error('it names this process')
    throw new Error('ENOENT')
  })
  on('fs.list', () => { throw new Error('ENOENT: this repo has never run an orchestrated set') })
  on('ui.log', () => ({ value: undefined }))
  on('command.register', () => ({ value: undefined }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.render', () => ({ type: 'Text', props: {}, children: ['drawn by Claude Code'] }))
  on('turn.start', ($: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  on('tool.call', () => ({ result: 'ran' }))
}

/** A worker launched the way Step C5 says. */
function asWorker(on: any) {
  mock.env(on, { SWARM_SLUG: SET, SWARM_PHASE: ID, SWARM_KIND: 'tokenmax', SWARM_MODE: 'bypassPermissions',
                 CC_PARENT_SESSION: LAUNCHER, TMUX_PANE: '%1' })
  on('session.id', () => ({ value: SID }))
  world(on)
}

/** A worker launched with no flags: only its name and its parent say what it is. */
const BARE = 'tokenmax-' + ID
function asBare(on: any, name = BARE, env: Record<string, string> = { CC_PARENT_SESSION: LAUNCHER, TMUX_PANE: '%1' }) {
  mock.env(on, { HOME: '/home/me', ...env })
  on('session.id', () => ({ value: SID }))
  world(on, name)
}

function asLauncher(on: any) {
  mock.env(on, {})
  on('session.id', () => ({ value: LAUNCHER }))
  world(on)
  const told: string[] = []
  on('ui.notify', ($: any, e: any) => { told.push(e.text); return { value: { isSent: true, channel: 'terminal' } } })
  const woken: string[] = []
  on('prompt.submit', ($: any, e: any) => { woken.push(e.text); return { text: e.text } })
  return { told, woken }
}

function worker(over: Record<string, unknown> = {}) {
  return { slug: SET, phase: ID, kind: 'tokenmax', session: SID, parent: LAUNCHER, pane: '%1',
           status: 'working', gate: null, waitingSince: null, turns: 1, lastTool: 'Bash',
           contextPct: 20, decided: 0, updatedAt: 0, ...over }
}

async function turn($: any, command?: string) {
  await $.turn.start({ turnId: 't' })
  if (command) await $.tool.call({ tool: 'Bash', command })
  await $.turn.complete({ turnId: 't' })
}

test('a worker reports its row, and its launcher learns which set to watch', async ($, on) => {
  asWorker(on)
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  await $.turn.start({ turnId: 't' })
  expect((saved.get(ROW) as any).status).toBe('working')
  expect((saved.get(ROW) as any).kind).toBe('tokenmax')
  expect((saved.get(ROW) as any).mode).toBe('bypassPermissions')
  expect((saved.get('swarm-launcher/' + LAUNCHER) as any).slug).toBe(SET)
  await $.turn.complete({ turnId: 't' })
  // Never `waiting`: a worker's turn also ends on a test suite in the background.
  expect((saved.get(ROW) as any).status).toBe('idle')
})

test('a worker says how it ended, and a brainstorm\'s words mean nothing in it', async ($, on) => {
  asWorker(on)
  mock.clock(on)
  const saved = storeSpy(on)
  const status = () => (saved.get(ROW) as any).status

  await $.session.start(START)
  await turn($, GATE + 'proposal')
  expect(status()).toBe('idle')
  await turn($, GATE + 'failed')
  expect(status()).toBe('failed')
  await turn($, GATE + 'reported')
  expect(status()).toBe('finished')
})

test('a worker launched without the flags is recognised by its name and its parent', async ($, on) => {
  asBare(on)
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  const row: any = saved.get(DERIVED)
  expect(row.kind).toBe('tokenmax')
  // Nothing says its mode: null, so `go` never claims one it does not know.
  expect(row.mode).toBe(null)
  expect((saved.get('swarm-launcher/' + LAUNCHER) as any).slug).toBe('tokenmax-2d05c4ed')

  expect(row.status).toBe('starting')
  await $.tool.call({ tool: 'Bash', command: 'npm test' })
  expect((saved.get(DERIVED) as any).status).toBe('working')
})

test('a worker reloaded between turns is at rest, and one reloaded mid-turn shows it', async ($, on) => {
  mock.env(on, { HOME: '/home/me', CC_PARENT_SESSION: LAUNCHER })
  on('session.id', () => ({ value: SID }))
  world(on, BARE, 16)
  mock.clock(on)
  const saved = storeSpy(on)

  // Its last turn ended before this module loaded, so no turn.complete will ever say so.
  await $.session.start(START)
  expect((saved.get(DERIVED) as any).status).toBe('idle')
  // A tool call of its main loop is proof of a turn whose start this module never heard.
  await $.tool.call({ tool: 'Bash', command: 'npm test' })
  expect((saved.get(DERIVED) as any).status).toBe('working')
})

for (const [what, name, env, start] of [
  ['a person\'s own session of that name', BARE, {}, START],
  ['another name', 'orch-tokenmax-x', { CC_PARENT_SESSION: LAUNCHER }, START],
  ['a headless child', BARE, { CC_PARENT_SESSION: LAUNCHER }, { ...START, isInteractive: false }],
] as const) {
  test('not a worker: ' + what, async ($, on) => {
    asBare(on, name, env as any)
    mock.clock(on)
    const saved = storeSpy(on)
    await $.session.start(start as any)
    expect([...saved.keys()].filter(k => k.startsWith('swarm'))).toEqual([])
  })
}

test('being on the deck answers no permission dialog for a worker', async ($, on) => {
  asWorker(on)
  mock.clock(on)
  const saved = storeSpy(on)
  on('tool.check', () => ({ decision: 'ask', reason: 'the engine asked' }))

  await $.session.start(START)
  const out: any = await $.tool.check({ tool: 'Bash', input: { command: 'rm -f x' }, approver: 'person' } as any)
  expect(out.decision).toBe('ask')
  expect([...saved.keys()].some(k => k.includes('/approvals/'))).toBe(false)
})

test('a worker cannot open a dialog, and is told the ladder its command gives it', async ($, on) => {
  asWorker(on)
  mock.clock(on)
  storeSpy(on)
  await $.session.start(START)
  const out: any = await $.tool.call({ tool: 'AskUserQuestion', questions: [{ question: 'Which?', header: 'h', options: [], multiSelect: false }] } as any)
  expect(JSON.stringify(out)).toContain('stated Why')
  expect(JSON.stringify(out)).toContain('gate failed')
})

test('/fleet in the launcher lists its workers by name, and a quiet set lights nothing', async ($, on) => {
  asLauncher(on)
  mock.clock(on)
  storeSpy(on, {
    ['swarm-launcher/' + LAUNCHER]: { slug: SET, at: 0 },
    [ROW]: worker(),
    ['swarm/' + SET + '/phase/core-audit']: worker({ phase: 'core-audit', status: 'finished', gate: 'reported' }),
  })
  await $.session.start(START)
  await $.command.run({ command: 'fleet', args: '' })
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /^db-backup/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^core-audit/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^finished/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /waiting for you|to look at/ })).toBeUndefined()
  await ui.unmount()
  const band = await $.ui.mount(BAND)
  expect(await band.find({ type: 'Text', text: 'drawn by Claude Code' })).toBeDefined()
  await band.unmount()
})

test('an idle worker is only STOPPED after half an hour, and is said once, never as a wake', async ($, on) => {
  const { told, woken } = asLauncher(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on, { ['swarm-launcher/' + LAUNCHER]: { slug: SET, at: 0 }, [ROW]: worker() })
  await $.session.start(START)

  let now = 0
  const at = async (ms: number, over: Record<string, unknown>) => {
    saved.set(ROW, worker({ ...over, updatedAt: ms }))
    await clock.advance(ms - now)
    now = ms
  }
  await at(15000, { status: 'idle', waitingSince: 0 })
  await at(29 * MINUTE, { status: 'idle', waitingSince: 0 })
  expect(told).toEqual([])
  await at(31 * MINUTE, { status: 'idle', waitingSince: 0 })
  await at(31 * MINUTE + 15000, { status: 'idle', waitingSince: 0 })
  await at(32 * MINUTE, { status: 'idle', waitingSince: 0 })
  expect(told).toEqual(['db-backup stopped without reporting'])

  const band = await $.ui.mount(BAND)
  expect(await band.find({ type: 'Text', text: /db-backup stopped without reporting \(/ })).toBeDefined()
  await band.unmount()
  expect(woken).toEqual([])
})

test('a worker that failed is said to have failed', async ($, on) => {
  const { told } = asLauncher(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on, { ['swarm-launcher/' + LAUNCHER]: { slug: SET, at: 0 }, [ROW]: worker() })
  await $.session.start(START)
  saved.set(ROW, worker({ status: 'failed', gate: 'failed', waitingSince: 1000, updatedAt: 30000 }))
  await clock.advance(30000)
  expect(told).toEqual(['db-backup failed'])
})

// /resume and /clear change the session's id inside a running process, and no session.start
// comes for it (measured on 2.1.358: only session.end, reason `resume`). MEASURED 2026-12-24:
// after a crash a coordinator was started as a new `claude` and resumed its conversation there;
// `/fleet` went on asking for the set of the first id and listed thirty old sets instead.
test('a launcher that resumed its conversation in a running session finds its workers', async ($, on) => {
  let id = 'fresh-start'
  mock.env(on, {})
  on('session.id', () => ({ value: id }))
  world(on)
  mock.clock(on)
  storeSpy(on, { ['swarm-launcher/' + LAUNCHER]: { slug: SET, at: 0 }, [ROW]: worker() })

  await $.session.start(START)
  id = LAUNCHER
  await $.command.run({ command: 'fleet', args: '' })
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: 'set ' + SET })).toBeDefined()
  await ui.unmount()
})

test('a worker whose conversation changed keeps its row, under the id it has now', async ($, on) => {
  let id = SID
  mock.env(on, { SWARM_SLUG: SET, SWARM_PHASE: ID, SWARM_KIND: 'tokenmax', CC_PARENT_SESSION: LAUNCHER, TMUX_PANE: '%1' })
  on('session.id', () => ({ value: id }))
  world(on)
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  await turn($)
  expect((saved.get(ROW) as any).session).toBe(SID)
  id = '9f3c2c2a-1b80-4dce-95df-d40cde7c9283'
  await $.turn.start({ turnId: 't2' })
  // Not silent until the old row is three heartbeats old, and `go` reopens what is on screen.
  expect((saved.get(ROW) as any).status).toBe('working')
  expect((saved.get(ROW) as any).session).toBe(id)
})
