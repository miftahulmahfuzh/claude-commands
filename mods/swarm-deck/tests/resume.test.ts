import { expect, mock, test } from 'claude-code/testing'

// `go` on a deck row whose tmux window was closed. MEASURED 2026-12-10: the owner closed a
// brainstorm's window, pressed `go`, and got "Could not switch to P1-CC-A005: can't find
// pane: %1". Now the deck reopens the session -- `claude --resume <id>` in a new window --
// unless it still runs somewhere, in which case it goes there and never starts it twice.

const START = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const
const USAGE = { value: { startedAt: 0, context: { tokens: 1, window: 100, percent: 1 }, rateLimits: [], cost: {} } }
const SET = 'brainstorm-daily-compare'
const ID = 'P1-CC-A005'
const ROW = 'swarm/' + SET + '/phase/' + ID
const SID = '0b5e8d3c-7a1f-4c2e-9d6b-2f4a8e1c3b70'
const LAUNCHER = '9c1d2e3f-4a5b-4c6d-8e7f-0a1b2c3d4e5f'
const WORKTREE = '/home/me/.worktrees/repo/brainstorm-P1-CC-A005'
const CHECKOUT = '/home/me/repo'

const PANE = {
  plugin: 'swarm-deck', component: 'Pane', requestId: 'fleet', surface: 'terminal',
  viewport: { columns: 120, rows: 40 },
  props: { title: 'swarm', isFocused: true, bodyColumns: 64, placement: 'dock', scroll: { offset: 0, bodyRows: 20 }, view: {} },
} as const

function storeSpy(on: any, seed: Record<string, unknown> = {}) {
  const saved = new Map<string, unknown>(Object.entries(seed))
  on('store.get', ($: any, e: any) => ({ value: saved.get(e.key) }))
  on('store.set', ($: any, e: any) => { saved.set(e.key, e.value); return { value: undefined } })
  on('store.keys', () => ({ value: [...saved.keys()] }))
  return saved
}

function world(on: any) {
  on('session.usage', () => USAGE)
  on('session.start', () => ({ cwd: '/work' }))
  on('session.repo', () => ({ value: { root: '/work', remote: null } }))
  on('ui.log', () => ({ value: undefined }))
  on('command.register', () => ({ value: undefined }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.render', () => ({ type: 'Text', props: {}, children: ['drawn by Claude Code'] }))
  on('turn.start', ($: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  on('tool.call', () => ({ result: 'ran' }))
}

function member(over: Record<string, unknown> = {}) {
  return { slug: SET, phase: ID, kind: 'brainstorm', session: SID, parent: LAUNCHER, pane: '%1',
           cwd: WORKTREE, root: CHECKOUT, mode: 'bypassPermissions',
           status: 'closed', gate: 'closed', waitingSince: null, turns: 3, lastTool: 'Bash',
           contextPct: 20, decided: 0, updatedAt: 0, ...over }
}

/**
 * The launcher's machine. `panes` is what tmux lists; `registry` is ~/.claude/sessions
 * (null: unreadable); `dirs` is what exists on disk. Every tmux argv is recorded.
 */
function machine(on: any, opts: { panes: string[], registry?: Record<string, unknown> | null,
                                  dirs?: string[], newPane?: string }) {
  mock.env(on, { HOME: '/home/me', TMUX_PANE: '%9' })
  on('session.id', () => ({ value: LAUNCHER }))
  world(on)
  const runs: string[][] = []
  const panes = [...opts.panes]
  on('process.run', ($: any, e: any) => {
    const argv: string[] = e.argv
    runs.push(argv)
    const ok = (stdout: string) => ({ value: { exitCode: 0, stdout, stderr: '' } })
    if (argv[1] === 'switch-client') {
      return panes.includes(argv[3]) ? ok('')
        : { value: { exitCode: 1, stdout: '', stderr: "can't find pane: " + argv[3] + '\n' } }
    }
    if (argv[1] === 'list-panes') return ok(panes.join('\n') + '\n')
    if (argv[1] === 'display-message') return ok('$4\n')
    if (argv[1] === 'new-window') {
      const made = opts.newPane ?? '%30'
      panes.push(made)
      return ok(made + '\n')
    }
    return { value: { exitCode: 1, stdout: '', stderr: 'unexpected' } }
  })
  const registry = opts.registry === undefined ? {} : opts.registry
  const dirs = new Set(opts.dirs ?? [])
  on('fs.list', ($: any, e: any) => {
    if (e.path === '/home/me/.claude/sessions' && registry !== null) {
      return { value: Object.keys(registry).map(name => ({ name, kind: 'file', size: 1 })) }
    }
    throw new Error('ENOENT: ' + e.path)
  })
  on('fs.read', ($: any, e: any) => {
    const name = String(e.path).split('/').pop() as string
    if (registry !== null && name in registry) return { value: JSON.stringify(registry[name]) }
    throw new Error('ENOENT: ' + e.path)
  })
  on('fs.stat', ($: any, e: any) => {
    if (dirs.has(e.path)) return { value: { kind: 'dir', size: 0, isSymlink: false } }
    throw new Error('ENOENT: ' + e.path)
  })
  const toasts: string[] = []
  on('ui.toast', ($: any, e: any) => { toasts.push(e.text ?? e.message); return { value: undefined } })
  return { runs, toasts }
}

async function press($: any, seed: Record<string, unknown>, key = 'go:' + ID, times = 1) {
  await $.session.start(START)
  await $.command.run({ command: 'fleet', args: SET })
  const ui = await $.ui.mount(PANE)
  const button = await ui.find({ type: 'Button', key })
  if (button) for (let i = 0; i < times; i += 1) await ui.press({ key })
  await ui.unmount()
  return button
}

const SCRUB = ['-u', 'CLAUDECODE', '-u', 'CLAUDE_CODE_CHILD_SESSION', '-u', 'CLAUDE_CODE_SESSION_ID',
  '-u', 'CLAUDE_CODE_ENTRYPOINT', '-u', 'CC_PARENT_SESSION', '-u', 'SWARM_SLUG', '-u', 'SWARM_PHASE',
  '-u', 'SWARM_COORDINATOR', '-u', 'SWARM_KIND', '-u', 'SWARM_MODE']

test('a pane that is still there is switched to, exactly as before: one tmux call', async ($, on) => {
  const { runs, toasts } = machine(on, { panes: ['%1', '%9'] })
  mock.clock(on)
  storeSpy(on, { [ROW]: member({ status: 'proposal', gate: 'proposal' }) })

  await press($, {})

  expect(runs).toEqual([['tmux', 'switch-client', '-t', '%1']])
  expect(toasts).toEqual(['Switched to ' + ID])
})

test('a closed window is reopened: claude --resume, its identity, its mode, the main checkout', async ($, on) => {
  // The worktree went with the card (P1-CC-A005's did); the checkout is still there.
  const { runs, toasts } = machine(on, { panes: ['%9'], dirs: [CHECKOUT] })
  mock.clock(on)
  storeSpy(on, { [ROW]: member() })

  const button = await press($, {})

  // A closed gated member keeps its button: it is the one `go` exists to bring back.
  expect(button).toBeDefined()
  const made = runs.find(a => a[1] === 'new-window')
  expect(made).toEqual(['tmux', 'new-window', '-t', '$4:', '-c', CHECKOUT, '-n', 'brainstorm-' + ID,
    '-P', '-F', '#{pane_id}', 'env', ...SCRUB,
    'SWARM_SLUG=' + SET, 'SWARM_PHASE=' + ID, 'SWARM_KIND=brainstorm', 'SWARM_MODE=bypassPermissions', 'CC_PARENT_SESSION=' + LAUNCHER,
    'claude', '--resume', SID, '--permission-mode', 'bypassPermissions'])
  // The window opens in the session the deck runs in, and the person is taken to it.
  expect(runs).toContainEqual(['tmux', 'display-message', '-p', '-t', '%9', '#{session_id}'])
  expect(runs.at(-1)).toEqual(['tmux', 'switch-client', '-t', '%30'])
  expect(toasts).toEqual(['Resumed ' + ID + ' in a new window in ' + CHECKOUT + ' (' + WORKTREE +
    ' is gone), bypassPermissions'])
})

test('its own directory is used while it exists, and no mode means none is passed', async ($, on) => {
  const { runs } = machine(on, { panes: ['%9'], dirs: [WORKTREE, CHECKOUT] })
  mock.clock(on)
  storeSpy(on, { [ROW]: member({ mode: null }) })

  await press($, {})

  const made = runs.find(a => a[1] === 'new-window') as string[]
  expect(made.slice(4, 6)).toEqual(['-c', WORKTREE])
  expect(made.slice(-3)).toEqual(['claude', '--resume', SID])
})

test('a session that still runs elsewhere is gone to, never resumed a second time', async ($, on) => {
  const { runs, toasts } = machine(on, {
    panes: ['%9', '%22'], dirs: [CHECKOUT, '/proc/4242'],
    registry: { '4242.json': { pid: 4242, sessionId: SID, tmux: 'm:@7.%22' },
                '17.json': { pid: 17, sessionId: LAUNCHER, tmux: 'm:@1.%9' } },
  })
  mock.clock(on)
  storeSpy(on, { [ROW]: member() })

  await press($, {})

  expect(runs.some(a => a[1] === 'new-window')).toBe(false)
  expect(runs.at(-1)).toEqual(['tmux', 'switch-client', '-t', '%22'])
  expect(toasts).toEqual(['Switched to ' + ID])
})

test('running outside tmux, or a registry that cannot be read, stops the resume', async ($, on) => {
  const { runs, toasts } = machine(on, {
    panes: ['%9'], dirs: [CHECKOUT, '/proc/4242'],
    registry: { '4242.json': { pid: 4242, sessionId: SID, tmux: null } },
  })
  mock.clock(on)
  storeSpy(on, { [ROW]: member() })

  await press($, {})

  expect(runs.some(a => a[1] === 'new-window')).toBe(false)
  expect(toasts).toEqual([ID + ' still runs (pid 4242) outside tmux -- not resuming it a second time'])
})

test('an unreadable registry is "I cannot tell", and that never resumes', async ($, on) => {
  const { runs, toasts } = machine(on, { panes: ['%9'], dirs: [CHECKOUT], registry: null })
  mock.clock(on)
  storeSpy(on, { [ROW]: member() })

  await press($, {})

  expect(runs.some(a => a[1] === 'new-window')).toBe(false)
  expect(toasts[0]).toMatch(/cannot read ~\/\.claude\/sessions/)
})

test('a leftover registry file whose process is gone does not count as running', async ($, on) => {
  const { runs } = machine(on, {
    panes: ['%9'], dirs: [CHECKOUT],
    registry: { '4242.json': { pid: 4242, sessionId: SID, tmux: 'm:@7.%22' } },
  })
  mock.clock(on)
  storeSpy(on, { [ROW]: member() })

  await press($, {})

  expect(runs.filter(a => a[1] === 'new-window').length).toBe(1)
})

test('a second press before the row catches up goes to the window the first one opened', async ($, on) => {
  const { runs, toasts } = machine(on, { panes: ['%9'], dirs: [CHECKOUT] })
  mock.clock(on)
  storeSpy(on, { [ROW]: member() })

  await press($, {}, 'go:' + ID, 2)

  expect(runs.filter(a => a[1] === 'new-window').length).toBe(1)
  expect(runs.at(-1)).toEqual(['tmux', 'switch-client', '-t', '%30'])
  expect(toasts[1]).toBe('Switched to ' + ID)
})

test('only validated words reach tmux and claude', async ($, on) => {
  const { runs } = machine(on, { panes: ['%9'], dirs: ['/home/me'] })
  mock.clock(on)
  storeSpy(on, {
    [ROW]: member({ cwd: '/tmp/#(touch /tmp/pwned)', root: '/home/me/repo; rm -rf /',
                    mode: 'yolo', coordinator: 'x; rm -rf /', parent: '$(id)' }),
    // No session id to resume and no pane: nothing to go to, so no button.
    ['swarm/' + SET + '/phase/P2-CC-A006']: member({ phase: 'P2-CC-A006', session: 'not-a-uuid', pane: null }),
  })

  await press($, {})
  const other = await press($, {}, 'go:P2-CC-A006')

  expect(other).toBeUndefined()
  const made = runs.find(a => a[1] === 'new-window') as string[]
  // A cwd tmux would expand, and a root a shell would split, both fall back to $HOME.
  expect(made.slice(4, 6)).toEqual(['-c', '/home/me'])
  expect(made.join(' ')).not.toMatch(/pwned|rm -rf|yolo|\$\(id\)/)
  expect(made.slice(-3)).toEqual(['claude', '--resume', SID])
})

test('a finished phase still has no button; a finished gated member that can be resumed does', async ($, on) => {
  machine(on, { panes: ['%9'], dirs: [CHECKOUT] })
  mock.clock(on)
  storeSpy(on, {
    [ROW]: member({ status: 'done' }),
    ['swarm/' + SET + '/phase/3']: member({ phase: '3', kind: 'phase', status: 'done' }),
  })

  expect(await press($, {})).toBeDefined()
  expect(await press($, {}, 'go:3')).toBeUndefined()
})

test('a member publishes where and how to reopen it, and a resumed one keeps its word', async ($, on) => {
  mock.env(on, { SWARM_SLUG: SET, SWARM_PHASE: ID, SWARM_KIND: 'brainstorm',
                 CC_PARENT_SESSION: LAUNCHER, TMUX_PANE: '%47' })
  on('session.id', () => ({ value: SID }))
  world(on)
  on('process.hookEnv', () => ({ value: { CLAUDE_PID: '4242' } }))
  on('fs.read', ($: any, e: any) => {
    if (e.path === '/proc/4242/cmdline') {
      return { value: ['claude', '-n', 'brainstorm-' + ID, '--permission-mode', 'bypassPermissions',
                       '--model', 'fable', '/brainstorm --run ' + ID, ''].join('\0') }
    }
    throw new Error('ENOENT')
  })
  on('fs.list', () => { throw new Error('ENOENT') })
  mock.clock(on)
  // Its row from before the window closed: same session id, and it had closed its card.
  const saved = storeSpy(on, { [ROW]: member({ status: 'closed', gate: 'closed', updatedAt: 0 }) })

  await $.session.start({ ...START, cwd: WORKTREE })
  await $.turn.start({ turnId: 't' })
  await $.turn.complete({ turnId: 't' })

  const row: any = saved.get(ROW)
  expect(row.cwd).toBe(WORKTREE)
  expect(row.root).toBe('/work')
  expect(row.mode).toBe('bypassPermissions')
  expect(row.pane).toBe('%47')
  // Not `waiting`: a reopened won't-fix is not a person being waited on.
  expect(row.status).toBe('closed')
})
