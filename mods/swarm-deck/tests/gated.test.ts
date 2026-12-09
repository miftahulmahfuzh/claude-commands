import { expect, mock, test } from 'claude-code/testing'

// A GATED member of a set (/brainstorm): a session that stops once, on purpose, for a person.
// It keeps every guard a phase has and adds the states a phase must never have -- the ones
// that mean "a person is needed" -- so the session that launched it can see, in one place,
// which of its brainstorms has a proposal waiting.

const START = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const
const USAGE = { value: { startedAt: 0, context: { tokens: 1, window: 100, percent: 1 }, rateLimits: [], cost: {} } }
const SET = 'brainstorm-daily-compare'
const ID = 'P2-CC-A003'
const ROW = 'swarm/' + SET + '/phase/' + ID
const GATE = 'python3 ~/.claude/skills/swarm/swarm.py gate '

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

/** The world every session here shares: a clock-driven deck, a band, and tool calls that run. */
function world(on: any) {
  on('session.usage', () => USAGE)
  on('session.start', () => ({ cwd: '/work' }))
  on('session.repo', () => ({ value: { root: '/work', remote: null } }))
  on('fs.list', () => { throw new Error('ENOENT: this repo has never run an orchestrated set') })
  on('ui.log', () => ({ value: undefined }))
  on('command.register', () => ({ value: undefined }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.render', () => ({ type: 'Text', props: {}, children: ['drawn by Claude Code'] }))
  on('turn.start', ($: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  on('tool.call', () => ({ result: 'ran' }))
}

/** A session `swarm.py launch --kind brainstorm` started. */
function asMember(on: any, over: Record<string, string> = {}) {
  mock.env(on, { SWARM_SLUG: SET, SWARM_PHASE: ID, SWARM_KIND: 'brainstorm',
                 CC_PARENT_SESSION: 'launcher', TMUX_PANE: '%47', ...over })
  on('session.id', () => ({ value: 'member' }))
  world(on)
}

/** The session that launched it: no identity of its own, and no ledger anywhere. */
function asLauncher(on: any) {
  mock.env(on, {})
  on('session.id', () => ({ value: 'launcher' }))
  world(on)
  const told: string[] = []
  on('ui.notify', ($: any, e: any) => { told.push(e.text); return { value: { isSent: true, channel: 'terminal' } } })
  const woken: string[] = []
  on('prompt.submit', ($: any, e: any) => { woken.push(e.text); return { text: e.text } })
  return { told, woken }
}

function member(over: Record<string, unknown> = {}) {
  return { slug: SET, phase: ID, kind: 'brainstorm', session: 'member', parent: 'launcher', pane: '%47',
           status: 'working', gate: null, waitingSince: null, turns: 1, lastTool: 'Bash',
           contextPct: 20, decided: 0, updatedAt: 0, ...over }
}

async function turn($: any, body?: () => Promise<void>) {
  await $.turn.start({ turnId: 't' })
  if (body) await body()
  await $.turn.complete({ turnId: 't' })
}

test('a gated member that stops is waiting on a person, without having to say so', async ($, on) => {
  asMember(on)
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  await turn($)

  // No `gate` command was run. A phase would read `idle` here; a gated session that has
  // stopped is waiting for someone by construction, and the deck must not depend on a
  // model remembering to announce it.
  const row: any = saved.get(ROW)
  expect(row.kind).toBe('brainstorm')
  expect(row.status).toBe('waiting')
  expect(row.pane).toBe('%47')
  expect(row.parent).toBe('launcher')
})

test('`swarm.py gate` is the session\'s own word, and it survives a follow-up question', async ($, on) => {
  asMember(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on)
  const status = () => (saved.get(ROW) as any).status

  await $.session.start(START)
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'proposal' }) })
  expect(status()).toBe('proposal')
  const since = (saved.get(ROW) as any).waitingSince

  // The person asks something about the proposal. The session answers and stops again:
  // the proposal is STILL waiting, and a deck that dropped to `idle` here would hide it.
  await clock.advance(60000)
  await $.turn.start({ turnId: 'q' })
  expect(status()).toBe('working')
  await $.turn.complete({ turnId: 'q' })
  expect(status()).toBe('proposal')
  expect((saved.get(ROW) as any).waitingSince).toBeGreaterThan(since)

  // The go-ahead: unattended again. If it stops before closing, it stopped for a reason.
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'implementing' }) })
  expect(status()).toBe('waiting')

  // Landed (or closed as won't-fix): sticky, and nothing to wait for.
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'closed' }) })
  expect(status()).toBe('closed')
  await turn($)
  expect(status()).toBe('closed')
})

test('only the main loop of a gated member marks a gate', async ($, on) => {
  asMember(on)
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  await turn($, async () => {
    // A subagent's shell is not the session's word, a quoted mention is not a command,
    // and an unknown state is not a state.
    await $.tool.call({ tool: 'Bash', command: GATE + 'proposal', agentId: 'a1' } as any)
    await $.tool.call({ tool: 'Bash', command: 'git commit -m "docs: swarm.py gate proposal explained"' })
    await $.tool.call({ tool: 'Bash', command: GATE + 'whatever' })
  })

  expect((saved.get(ROW) as any).status).toBe('waiting')
  expect((saved.get(ROW) as any).gate).toBe(null)
})

test('a phase never gains the waiting states, whatever it runs', async ($, on) => {
  mock.env(on, { SWARM_SLUG: 'write-gate', SWARM_PHASE: '2', SWARM_COORDINATOR: 'impl-write-gate' })
  on('session.id', () => ({ value: 'phase-2' }))
  world(on)
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'proposal' }) })

  // THE INVARIANT THIS MOD EXISTS FOR. A phase runs unattended; a row of its own that says
  // "waiting for a person" would be the stall, drawn as a feature.
  const row: any = saved.get('swarm/write-gate/phase/2')
  expect(row.status).toBe('idle')
  expect(row.kind).toBe('phase')
  expect(saved.has('swarm-launcher/launcher')).toBe(false)
})

test('an unknown SWARM_KIND is a phase, not a new way to wait', async ($, on) => {
  asMember(on, { SWARM_KIND: 'brainstrom' })
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  await turn($)

  expect((saved.get(ROW) as any).kind).toBe('phase')
  expect((saved.get(ROW) as any).status).toBe('idle')
})

test('a gated member still cannot open a dialog: its wait is the end of the turn', async ($, on) => {
  asMember(on)
  mock.clock(on)
  storeSpy(on)

  await $.session.start(START)
  const out: any = await $.tool.call({
    tool: 'AskUserQuestion',
    questions: [{ question: 'Shall I implement the fix?', options: [] }],
  })

  // A dialog is invisible from the launcher's deck, so the person it waits for would never
  // know. The refusal says what to do instead, in this session's own terms.
  expect(out.deny).toContain('END THE TURN')
  expect(out.deny).toContain('swarm.py gate proposal')
  expect(out.deny).toContain(ID)
})

test('the launcher finds its gated set with no ledger and no directory to read', async ($, on) => {
  const { woken } = asLauncher(on)
  mock.clock(on)
  // What a member writes at its own start: one key, under its launcher's session id.
  storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member({ status: 'proposal', gate: 'proposal', waitingSince: 0 }),
    ['swarm/' + SET + '/phase/P2-CC-A002']: member({ phase: 'P2-CC-A002', session: 'other', pane: '%48' }),
  })

  await $.session.start(START)
  await $.command.run({ command: 'fleet', args: '' })
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Text', text: 'set ' + SET })).toBeDefined()
  // Named by TaskID, as the card writes it -- not `pP2-CC-A003`.
  expect(await ui.find({ type: 'Text', text: /^P2-CC-A003/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^P2-CC-A002/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /PROPOSAL/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '1 waiting for you' })).toBeDefined()
  await ui.unmount()

  const band = await $.ui.mount(BAND)
  expect(await band.find({ type: 'Text', text: /P2-CC-A003: a proposal waiting for your go/ })).toBeDefined()
  await band.unmount()
  // A person is needed, not a turn: the launcher's Claude is never woken for it.
  expect(woken).toEqual([])
})

test('the launcher is notified once per wait, and never for history or a blink', async ($, on) => {
  const { told } = asLauncher(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member(),
  })
  const set = (over: Record<string, unknown>, at: number) => saved.set(ROW, member({ updatedAt: at, ...over }))

  await $.session.start(START)
  expect(told).toEqual([])

  // One reading is not a wait: a session between two turns of the same work looks like this.
  set({ status: 'waiting', waitingSince: 15000 }, 15000)
  await clock.advance(15000)
  set({ status: 'working' }, 30000)
  await clock.advance(15000)
  expect(told).toEqual([])

  // Seen waiting on two refreshes: announced, once.
  set({ status: 'proposal', gate: 'proposal', waitingSince: 45000 }, 45000)
  await clock.advance(15000)
  expect(told).toEqual([])
  set({ status: 'proposal', gate: 'proposal', waitingSince: 45000 }, 60000)
  await clock.advance(15000)
  expect(told).toEqual(['P2-CC-A003 has a proposal waiting for your go'])
  set({ status: 'proposal', gate: 'proposal', waitingSince: 45000 }, 75000)
  await clock.advance(15000)
  expect(told).toEqual(['P2-CC-A003 has a proposal waiting for your go'])

  // Answered, worked, and waiting again: a NEW wait, so a new notification.
  set({ status: 'working', gate: 'proposal' }, 90000)
  await clock.advance(15000)
  set({ status: 'proposal', gate: 'proposal', waitingSince: 105000 }, 105000)
  await clock.advance(15000)
  set({ status: 'proposal', gate: 'proposal', waitingSince: 105000 }, 120000)
  await clock.advance(15000)
  expect(told.length).toBe(2)
})

test('a proposal already waiting when the deck first reads the set is not re-announced', async ($, on) => {
  const { told } = asLauncher(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member({ status: 'proposal', gate: 'proposal', waitingSince: 0 }),
  })

  await $.session.start(START)
  for (const at of [15000, 30000, 45000]) {
    saved.set(ROW, member({ status: 'proposal', gate: 'proposal', waitingSince: 0, updatedAt: at }))
    await clock.advance(15000)
  }

  // A reload of the launcher must not ring for what it had already been told. The band and
  // the deck still show it, which is the durable half.
  expect(told).toEqual([])
  const band = await $.ui.mount(BAND)
  expect(await band.find({ type: 'Text', text: /a proposal waiting for your go/ })).toBeDefined()
  await band.unmount()
})

test('a set whose members have all closed is not adopted, and lights nothing', async ($, on) => {
  asLauncher(on)
  mock.clock(on)
  storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member({ status: 'closed', gate: 'closed' }),
  })

  await $.session.start(START)
  const answer = await $.command.run({ command: 'fleet', args: '' })

  // Rows are never deleted, so without this the launcher's deck would open on a set that
  // finished last week every time it started.
  expect(answer.text).toContain('/fleet <slug>')
})

test('someone else\'s gated set is not this session\'s to watch', async ($, on) => {
  asLauncher(on)
  mock.clock(on)
  storeSpy(on, {
    'swarm-launcher/somebody-else': { slug: SET, at: 0 },
    [ROW]: member({ parent: 'somebody-else', status: 'proposal', gate: 'proposal', waitingSince: 0 }),
  })

  await $.session.start(START)
  const band = await $.ui.mount(BAND)

  expect(await band.find({ type: 'Text', text: /waiting for your go/ })).toBeUndefined()
  await band.unmount()
})

test('the deck switches tmux to a row\'s session, and hands tmux nothing but a pane id', async ($, on) => {
  asLauncher(on)
  mock.clock(on)
  storeSpy(on, {
    'swarm-launcher/launcher': { slug: SET, at: 0 },
    [ROW]: member({ status: 'proposal', gate: 'proposal', waitingSince: 0 }),
    ['swarm/' + SET + '/phase/P2-CC-A002']: member({ phase: 'P2-CC-A002', session: 'other', pane: '%48; rm -rf /' }),
    ['swarm/' + SET + '/phase/P3-CC-A004']: member({ phase: 'P3-CC-A004', session: 'gone', pane: '%49', status: 'done' }),
  })
  const runs: string[][] = []
  on('process.run', ($: any, e: any) => { runs.push(e.argv ?? e.command ?? e.args); return { value: { exitCode: 0, stdout: '', stderr: '' } } })
  const toasts: string[] = []
  on('ui.toast', ($: any, e: any) => { toasts.push(e.text ?? e.message); return { value: undefined } })

  await $.session.start(START)
  await $.command.run({ command: 'fleet', args: '' })
  const ui = await $.ui.mount(PANE)

  await ui.press({ key: 'go:' + ID })
  // A pane id that is not one never reaches tmux, and a session that has ended has no
  // window to go to.
  expect(await ui.find({ type: 'Button', key: 'go:P2-CC-A002' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'go:P3-CC-A004' })).toBeUndefined()
  await ui.unmount()

  expect(runs).toEqual([['tmux', 'switch-client', '-t', '%47']])
  expect(toasts).toEqual(['Switched to ' + ID])
})

test('a member\'s own band is not lit by its own wait, only by its siblings\'', async ($, on) => {
  asMember(on)
  mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  await turn($, async () => { await $.tool.call({ tool: 'Bash', command: GATE + 'proposal' }) })
  await $.command.run({ command: 'fleet', args: '' })
  let band = await $.ui.mount(BAND)
  // The session that is waiting does not need a band telling it so.
  expect(await band.find({ type: 'Text', text: /waiting for your go/ })).toBeUndefined()
  await band.unmount()

  saved.set('swarm/' + SET + '/phase/P2-CC-A002',
    member({ phase: 'P2-CC-A002', session: 'other', status: 'proposal', gate: 'proposal', waitingSince: 0 }))
  await $.command.run({ command: 'fleet', args: '' })
  band = await $.ui.mount(BAND)
  expect(await band.find({ type: 'Text', text: /P2-CC-A002: a proposal waiting for your go/ })).toBeDefined()
  await band.unmount()
})

test('launching a gated member starts the launcher\'s deck, in a repo that never ran a set', async ($, on) => {
  const { told } = asLauncher(on)
  const clock = mock.clock(on)
  const saved = storeSpy(on)

  await $.session.start(START)
  // Nothing to watch yet, so no timer is running. The launch is what starts it.
  await $.tool.call({ tool: 'Bash', command:
    'python3 ~/.claude/skills/swarm/swarm.py launch --name brainstorm-' + ID + ' --kind brainstorm --slug ' +
    SET + ' --member ' + ID + ' --prompt "/brainstorm --run ' + ID + '"' })

  // The member starts, then posts its proposal.
  saved.set('swarm-launcher/launcher', { slug: SET, at: 0 })
  saved.set(ROW, member({ updatedAt: 15000 }))
  await clock.advance(15000)
  saved.set(ROW, member({ status: 'proposal', gate: 'proposal', waitingSince: 30000, updatedAt: 30000 }))
  await clock.advance(15000)
  saved.set(ROW, member({ status: 'proposal', gate: 'proposal', waitingSince: 30000, updatedAt: 45000 }))
  await clock.advance(15000)

  expect(told).toEqual(['P2-CC-A003 has a proposal waiting for your go'])
})
