/**
 * swarm-deck -- slice 1: the marshal's no-ask guard.
 *
 * MEASURED: a phase-2 session held an AskUserQuestion for eight hours and stalled a
 * six-phase set whose answer was rung 1 of the precedence ladder. Iron rule 4 ("a phase
 * that asks stalls its dependents, a coordinator that asks stalls the whole set") is
 * enforced today only by prose in a prompt -- and a prompt is advice, not a mechanism.
 * This hook answers the tool call instead of letting it render, so the stall cannot
 * happen rather than being asked not to.
 *
 * The session learns it belongs to a swarm from the environment `swarm.py spawn` hands
 * its child, not by parsing the ledger here: swarm.py stays the single reader of that
 * format, and an env var survives a cwd change that a path lookup would not.
 */

// Identity of this session, read once at session.start. Null outside a swarm, which is
// what keeps the guard dormant in ordinary interactive work -- the property test 3 pins.
let swarm = null

// This session's id, and whether it runs headless (`claude -p`), read at session.start. They
// decide who may write the phase's row (see ownsRow) and which set a launcher watches.
let me = null
let headless = false

// Every id this process has had. /resume and /clear change it with no new session.start
// (measured on 2.1.358), so whoever needs the id asks again, through ownId.
const mine = new Set()

/** This session's id as it is now, also kept in `me`; the last known one when none is told. */
async function ownId($) {
  try {
    const id = await $.session.id()
    if (id) {
      me = id
      mine.add(id)
    }
  } catch (err) {
    // The last known id stands.
  }
  return me
}

/**
 * A GATED member: a session of a set that, unlike a phase, is meant to stop and wait for a
 * person exactly once -- /brainstorm investigates, posts a proposal, and implements only on
 * a go-ahead. `swarm.py launch --kind brainstorm` says so with SWARM_KIND.
 *
 * It keeps every guard a phase has (the wait is the END OF A TURN, never a dialog or a pager,
 * so nothing here loosens), and adds the one thing a phase must never have: states that mean
 * "a person is needed", which light the band and notify the session that launched it.
 *
 *   gate        what the session last said about itself with `swarm.py gate <state>`:
 *                 proposal      its proposal is posted; it waits for the go-ahead
 *                 implementing  the go-ahead came; it is unattended again until it stops
 *                 closed        landed, or closed as won't-fix. Sticky, never alarms.
 *   waitingSince  when its main loop last went from working to waiting on a person
 *   parent      the id of the session that launched it (CC_PARENT_SESSION), which is how
 *               that session's deck finds the set with no ledger to read
 *   pane        this session's tmux pane, so the deck can switch to it
 *
 * And what the deck needs to bring the session BACK once that pane is gone (see goTo):
 *
 *   cwd         the directory it started in -- a brainstorm's worktree, which closing the
 *               card deletes, so it is only ever the first choice
 *   root        the repository's main checkout, the fallback when cwd is gone
 *   mode        the --permission-mode it was started with. `claude --resume` does NOT
 *               restore it (MEASURED 2026-12-10, 2.1.332: a session launched in
 *               bypassPermissions came back in the settings default, auto), so the deck
 *               has to pass it again or the session it reopens stops at its first prompt
 */
const GATED = 'brainstorm'

/**
 * A WORKER: one of the sessions `/token-maxxing N` fans out. Like a gated member it belongs to
 * a set with no ledger, is named by an id and is watched by the session that launched it. Unlike
 * one it never waits for a person: it does its one idea, reports, and stops.
 *
 *   gate   reported  its work is committed and reported; the session that launched it lands it
 *          failed    it could not finish, and its window says why
 *
 * It is TRACED, not trusted further: the no-ask and interactive-shell guards hold, because
 * /token-maxxing forbids asking anyway, but its permission dialogs are left to the person
 * (see autoAnswer). Being drawn on a deck must never widen what a session may do.
 */
const WORKER = 'tokenmax'

/** The kinds of member that a session launches with no ledger, and what each may say of itself. */
const GATES = {
  [GATED]: ['proposal', 'implementing', 'closed'],
  [WORKER]: ['reported', 'failed'],
}
const KINDS = Object.keys(GATES)

/** True for a kind that is a launched member, false for a phase and for any unknown word. */
function isMember(kind) {
  return KINDS.includes(kind)
}

/**
 * A worker idle for this long without having reported has stopped, not paused. Generous on
 * purpose: its turn also ends while a test suite runs in the background, and no mods API names
 * a session's background shells, so a short limit would raise a false alarm on every suite.
 */
const IDLE_MS = 30 * 60000
let gate = null
let waitingSince = null
let parent = null
let pane = null
let cwd = null
let root = null
let mode = null

/** Three missed heartbeats: a row this old has no live writer behind it. */
const CLAIM_MS = 45000

// What the heartbeat reports. Module-level so the hooks share it the way the engine
// intends: one hook records, another publishes.
let lastTool = null
let turns = 0
let decided = []

/**
 * What this phase says it is doing. The deck may override it with what the clock says
 * (see `shown`), but only a session can report these.
 *
 *   starting    booted, no turn yet
 *   working     a turn is running
 *   idle        between turns
 *   finalizing  completion-handler is running -- the endgame, and STICKY: a phase does
 *               not go back to idle once it has started handing off
 *   finished    the turn that ran completion-handler has ended: the work is handed off
 *               and the session is only idling. Sticky too. This is the state a
 *               coordinator has to act on, and the one that used to look like `idle`.
 *   done        the session ended on purpose
 */
let phaseState = 'starting'
let sent = []
let undelivered = 0

/**
 * The foreground shell commands this session is running right now, oldest first.
 *
 * A Bash call holds the tool open until it returns, so a command that hangs looks exactly
 * like a phase that is working: the row says `working`, the heartbeat is fresh, and the
 * deck has nothing to say. Publishing what is running and since when lets the deck do the
 * arithmetic instead -- the phase never has to remember to give a progress update, which
 * it could not do anyway while its only tool call is the one that is stuck.
 */
let shells = []

/**
 * This session's own row in the machine-shared store.
 *
 * ONE KEY PER PHASE, not one key per set. $.store is shared by every session on the
 * machine, and a set's phases run concurrently by construction -- so a single
 * `swarm/<slug>` document would have N children doing read-modify-write on it at once
 * and silently losing each other's rows. Giving each phase its own key means no two
 * writers ever touch the same key, and the deck reassembles the set with $.store.keys().
 */
function rowKey() {
  return 'swarm/' + swarm.slug + '/phase/' + swarm.phase
}

/**
 * True when THIS session is the one that may write the phase's row.
 *
 * SWARM_SLUG and SWARM_PHASE are environment, and environment is inherited: every `claude`
 * a phase's hooks or shells start carries the phase's identity. MEASURED 2026-11-13 on
 * random-twin-yardstick: a plugin's hook in phase 4 ran `claude -p` for a one-turn Haiku
 * call (14:49:14-19 and 14:52:40-46). That child loaded this mod, took phase 4's identity,
 * wrote starting -> working -> idle onto phase 4's row, and on exit wrote `done`. Phase 4's
 * next heartbeat put `working` back, but the coordinator's refresh had already read `done`
 * and woke it with "phase 4 is done" -- twice, one minute and five minutes into a turn that
 * ran thirteen.
 *
 * The guards stay armed in such a child (identity is unchanged, so nothing is disarmed);
 * only the row has an owner. A headless session never owns one: `swarm.py spawn` starts
 * every phase interactively in a tmux window. Otherwise the row belongs to the session
 * whose id it carries for as long as that session keeps heartbeating; a row that says
 * `done`, has gone three heartbeats without a write, or predates this field is free, which
 * is what lets a respawned phase take its number over.
 *
 * Unknown reads as owner: a store that cannot be read must not silence a real phase.
 */
async function ownsRow($) {
  if (headless) return false
  try {
    const row = await $.store.get(rowKey())
    if (!row || !row.session || !(await ownId($)) || mine.has(row.session)) return true
    if (row.status === 'done' || missing(row.updatedAt)) return true
    return (await $.clock.now()) - row.updatedAt > CLAIM_MS
  } catch (err) {
    return true
  }
}

/**
 * The fields that say WHO a row is. One function, so the heartbeat and the goodbye can never
 * disagree about a row's shape -- they used to be two hand-copied object literals.
 */
function whoami() {
  return {
    slug: swarm.slug,
    phase: swarm.phase,
    kind: swarm.kind,
    session: me,
    coordinator: swarm.coordinator || null,
    parent: parent,
    pane: pane,
    cwd: cwd,
    root: root,
    mode: mode,
  }
}

/** True in a launched member (see GATED and WORKER). False in a phase and outside a swarm. */
function member() {
  return swarm !== null && isMember(swarm.kind)
}

/**
 * What a member's row says once its main loop has stopped. A gated one is waiting on a person
 * unless it said it was closed; a worker is idle unless it said how it ended. A phase never
 * calls this.
 */
function memberRest() {
  if (swarm.kind === WORKER) return gate === 'reported' ? 'finished' : gate === 'failed' ? 'failed' : 'idle'
  if (gate === 'closed') return 'closed'
  return gate === 'proposal' ? 'proposal' : 'waiting'
}

/**
 * The agent states that mean work is still in flight. `idle` is a teammate between turns and
 * the rest have ended, so none of those keeps a session busy.
 */
const LIVE = ['pending', 'running', 'waiting']

/** The states whose row says since when: something may have to look at them. */
const RESTING = ['proposal', 'waiting', 'idle', 'failed']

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
 * Settle a member whose main loop is not in a turn. The ONE place its `phaseState` and
 * `waitingSince` change together, so a `background` row can never carry a wait's start time.
 *
 * A main-loop turn also ends when the model backgrounds an Agent call and stops to wait for
 * its notification. Claude Code wakes the session when that agent finishes, so nobody is
 * needed yet: the row reads `background`, and only once nothing of its own is in flight does
 * it read `proposal` or `waiting`, stamped at THAT moment. `closed` stays sticky whatever runs.
 */
async function settleMember($) {
  const rest = memberRest()
  const state = rest !== 'closed' && (await liveAgents($)) ? 'background' : rest
  if (phaseState !== state) {
    waitingSince = RESTING.includes(state) ? await $.clock.now() : null
  }
  phaseState = state
}

/** True when this session's conversation has begun: its context is not empty. */
async function hasTalked($) {
  try {
    const usage = await $.session.usage()
    return Boolean(usage && usage.context && usage.context.percent > 0)
  } catch (err) {
    return false
  }
}

/** The forks this phase settled alone -- same one-writer rule as the row. */
function decisionKey() {
  return 'swarm/' + swarm.slug + '/decided/' + swarm.phase
}

/** What this phase told the coordinator -- same one-writer rule again. */
function sentKey() {
  return 'swarm/' + swarm.slug + '/sent/' + swarm.phase
}

/**
 * Name what this phase is doing, and time every foreground shell it runs. Never denies --
 * see its registration.
 *
 * Subagents' shells count: completion-handler's pusher hanging on a push is the same
 * stall as the phase's own test run hanging. A backgrounded command returns at once and
 * is the session's to poll, so it is not tracked.
 */
/**
 * `swarm.py gate <state>` as a member of this kind runs it, or null. The command is the session's
 * own word about where it stands, read off the command line the same way a coordinator's
 * `swarm.py verify` is: swarm.py stays the one place the vocabulary is defined, and the mod
 * needs no second channel a model could forget to use differently.
 *
 * Quoted text is blanked first, so a commit message or an echo that merely mentions the
 * command marks nothing.
 */
function gateMark(command, kind) {
  const m = /swarm\.py\S*\s+gate\s+([a-z]+)\b/.exec(bare(command || ''))
  return m && GATES[kind].includes(m[1]) ? m[1] : null
}

/**
 * True for the Bash call that launches a member: this session is about to be a parent. The
 * name is looked for in the text as typed, since it is usually quoted.
 */
function launchesMember(command) {
  const text = bare(command || '')
  return /swarm\.py\S*\s+launch\b/.test(text) &&
    (new RegExp('--kind[=\\s]+(?:' + KINDS.join('|') + ')\\b').test(text) ||
      new RegExp('--name[=\\s]+["\']?' + WORKER + '-').test(String(command)))
}

async function watch($, e, next) {
  if (swarm === null) {
    // This session is launching a member. Its deck may never have started (a repo that
    // has run no orchestrated set starts no timer), and the member's row is seconds away --
    // so start watching now, or the proposal it posts later lights nothing here.
    if (e.tool === 'Bash' && launchesMember(e.command)) {
      try {
        return await next(e)
      } finally {
        try {
          startDeckTimer($)
        } catch (err) {
          // No timer: /fleet still reads the set on demand.
        }
      }
    }
    // The coordinator reading its set from git: from here on it knows every phase's state
    // as of now. Stamped at the START of the call, so nothing that lands during it counts.
    if (e.tool === 'Bash' && /swarm\.py\S*\s+(verify|reap|land)\b/.test(String(e.command || ''))) {
      try {
        ackAt = await $.clock.now()
      } catch (err) {
        // No clock: nothing is acknowledged, and the deck errs towards saying it.
      }
    }
    return next(e)
  }
  lastTool = e.tool
  // A hot reload starts this module over in the middle of a turn, whose turn.start is long
  // gone. A tool call of the main loop is proof that a turn runs.
  const between = phaseState === 'starting' || (swarm.kind === WORKER && phaseState !== 'working')
  if (between && e.agentId === undefined) phaseState = 'working'
  if (e.tool !== 'Bash' || e.run_in_background === true) return next(e)
  // Only the main loop speaks for the session: a subagent's shell is not its word.
  const mark = member() && e.agentId === undefined ? gateMark(e.command, swarm.kind) : null
  if (mark !== null) {
    // Recorded once the command has RUN, so a call a hook refused marks nothing.
    const result = await next(e)
    gate = mark
    await publish($)
    return result
  }
  const entry = {
    command: String(e.command || '').slice(0, 300),
    startedAt: await $.clock.now(),
    agent: e.agentId !== undefined,
  }
  shells = shells.concat([entry])
  await publish($)
  try {
    return await next(e)
  } finally {
    shells = shells.filter(s => s !== entry)
    await publish($)
  }
}

/**
 * Publish this session's row. Never throws: a heartbeat that takes the session down,
 * or that takes a tool call down from inside the guard, would be a telemetry feature
 * breaking the thing it reports on.
 */
async function publish($) {
  if (swarm === null) return
  if (!(await ownsRow($))) return
  let contextPct = null
  try {
    const usage = await $.session.usage()
    if (usage && usage.context) contextPct = usage.context.percent
  } catch (err) {
    // A session too young to have usage still deserves a row.
  }
  try {
    await $.store.set(rowKey(), Object.assign(whoami(), {
      status: phaseState,
      gate: gate,
      waitingSince: waitingSince,
      turns: turns,
      lastTool: lastTool,
      contextPct: contextPct,
      decided: decided.length,
      sent: sent.length,
      undelivered: undelivered,
      shells: shells,
      updatedAt: await $.clock.now(),
    }))
  } catch (err) {
    // The deck will show this row as stale, which is the correct reading.
  }
}

/** The ladder, as the executors' own docs state it. Rung 1 beats rung 6. */
const LADDER = [
  '1. an invariant in CLAUDE.md or the plan index',
  '2. the phase\'s exit criteria',
  '3. the code blocks in the plan',
  '4. the plan\'s Why / Requirements table',
  '5. the task text or its note',
  '6. the surrounding convention in the code you are editing',
].join('\n')

/** Build the refusal Claude reads in place of the dialog. */
function denyText(where) {
  if (where.kind === GATED) {
    return [
      'AskUserQuestion is refused in this session: it is the gated session ' + where.phase +
        ' of the set "' + where.slug + '".',
      '',
      'This session has exactly one way to wait for a person: END THE TURN. A dialog here',
      'is invisible from the deck that is watching it, so the person it is waiting for',
      'never learns that it is waiting.',
      '',
      'If you are investigating: decide how to investigate yourself, and keep going.',
      'If you have a proposal: run `python3 ~/.claude/skills/swarm/swarm.py gate proposal`,',
      'write the proposal as your final message, and end the turn. The answer arrives as',
      'the next prompt.',
      'If you have the go-ahead: finish without asking, on the precedence ladder:',
      LADDER,
    ].join('\n')
  }
  if (where.kind === WORKER) {
    return [
      'AskUserQuestion is refused in this session: it is the /token-maxxing worker ' + where.phase +
        ' of the set "' + where.slug + '", which runs unattended.',
      '',
      'Decide it yourself, highest rung that settles it: the idea\'s own stated Why, then this',
      'repo\'s CLAUDE.md, then the convention of the surrounding code. Record the decision in',
      'your report.',
      '',
      'The only legitimate stop is a fork where every branch is irreversible: run',
      '`python3 ~/.claude/skills/swarm/swarm.py gate failed`, report which branches you',
      'weighed, and end the turn.',
    ].join('\n')
  }
  return [
    'AskUserQuestion is refused in this session: it is phase ' + where.phase +
      ' of the swarm set "' + where.slug + '", which runs unattended.',
    '',
    'There is nobody at this terminal. A question here does not get answered slowly --',
    'it is never answered, and every phase that depends on this one waits behind it.',
    '',
    'Decide it yourself on the precedence ladder, highest rung that settles it:',
    LADDER,
    '',
    'Then record the decision in completion_report.decisions, with the rung that',
    'settled it. It flows from there into todos.md, the commit body and the swarm',
    'ledger note, and surfaces in the coordinator\'s "Decided without asking" review.',
    '',
    'Stopping is allowed; blocking is not. The only legitimate stop is a fork where',
    'every branch is irreversible -- exit with a report to the coordinator instead of',
    'asking, and say which branches you weighed.',
  ].join('\n')
}

/**
 * The guard. Top-level because `claude plugin validate` only lets `$` reach a
 * function declared at the top level of the module.
 */
async function guard($, e, next) {
  if (swarm === null) return next(e)
  // No name prefix: the engine already renders `● swarm-deck: ` in front of a log line,
  // and repeating it reads as a bug to anyone watching the transcript.
  await $.ui.log('refused AskUserQuestion in ' + who(swarm) +
    ' -- deciding on the ladder instead')
  await record($, e)
  // Republish, or the row keeps a stale count and the deck under-reports the one thing
  // a reviewer is looking for. Both calls are mods API calls, so neither spends the
  // hook's 10s budget, and publish() swallows its own errors -- the deny stands either way.
  await publish($)
  return { deny: denyText(swarm) }
}

/**
 * Append the refused fork to this phase's decision list.
 *
 * The coordinator's termination block has a "Decided without asking" section that is
 * today reconstructed at the end of the run -- which means a coordinator that dies
 * takes the record with it. Writing each fork as it happens makes that section
 * durable, and lets the deck show it while the night is still going.
 */
async function record($, e) {
  const asked = (e.questions && e.questions[0] && e.questions[0].question) || 'unrecorded'
  decided = decided.concat([{ phase: swarm.phase, question: asked, at: await $.clock.now() }])
  try {
    await $.store.set(decisionKey(), decided)
  } catch (err) {
    // The deny still stands: the phase decides either way, and the commit body and
    // completion report carry the decision even when this row is lost.
  }
}

/**
 * Fail CLOSED. A hook that throws or times out is SKIPPED, which would let the dialog
 * render and stall the night -- the exact failure this mod exists to remove. The
 * handler has a 1s budget of its own, so it does no work beyond answering.
 */
async function failClosed($, e, next) {
  if (swarm === null) return next(e)
  return { deny: denyText(swarm) }
}

/**
 * Mirror an outgoing report into the store, and note a send that went nowhere.
 *
 * THIS REPLACES THE DETECTOR THE DESIGN ASKED FOR, because the thing it was meant to
 * detect is not detectable. `swarm.py spawn` warns that a child on a different permission
 * mode than its coordinator has its reports "held for the user to approve", and the set
 * then stalls in silence. The plan was to catch that on $.session.send's result -- but
 * the engine's own types settle it: isDelivered true means the message "reached its
 * recipient's queue or inbox", which a held message has. It reports success.
 *
 * So the channel is not made observable; it is made non-essential. Every report is also
 * written to the store, which no approval gate sits in front of, and the coordinator
 * reads it there. A held message stops being a lost night and becomes a slow one.
 *
 * isDelivered false is still worth recording -- it means nobody by that name, several by
 * it, or the recipient gone -- which is a real misconfiguration the deck should show.
 */
async function mirror($, e, result) {
  if (swarm === null) return
  if (result && result.isDelivered === false) undelivered += 1
  // Capped: the store holds 4 MiB for every session on the machine, and the ledger is
  // the durable record. This is the live view of a night, not an archive.
  sent = sent.concat([{
    to: typeof e.to === 'string' ? e.to : JSON.stringify(e.to),
    text: String(e.text || '').slice(0, 2000),
    delivered: !(result && result.isDelivered === false),
    at: await $.clock.now(),
  }]).slice(-20)
  try {
    await $.store.set(sentKey(), sent)
  } catch (err) {
    // The message itself still went; only this copy of it is lost.
  }
  await publish($)
}

/**
 * Write the row one last time, as `done`.
 *
 * Lean on purpose: every session.end hook on the machine shares a 1.5 second budget, so
 * this does a single store.set and skips the $.session.usage() call publish() makes.
 * The last heartbeat's context figure is a second or two old, which is close enough for
 * a row nobody will watch change again.
 */
async function finish($) {
  if (swarm === null) return
  // A child that inherited this phase's identity ends long before the phase does.
  if (!(await ownsRow($))) return
  phaseState = 'done'
  try {
    await $.store.set(rowKey(), Object.assign(whoami(), {
      status: 'done',
      gate: gate,
      waitingSince: null,
      turns: turns,
      lastTool: lastTool,
      contextPct: null,
      decided: decided.length,
      sent: sent.length,
      undelivered: undelivered,
      shells: [],
      updatedAt: await $.clock.now(),
    }))
  } catch (err) {
    // The row stays at its last heartbeat and ages into `stale`, which is wrong but not
    // alarming -- the failure mode errs towards silence, which is correct for an exit.
  }
}

// ------------------------------------------------------- guard 2: interactive shells

/**
 * Shell commands that wait on a terminal nobody is sitting at.
 *
 * CLAUDE.md names these alongside AskUserQuestion as the ways a stall gets reintroduced,
 * and they are worse in one respect: an editor or a pager holds the Bash tool open with
 * no dialog on screen, so the session looks like it is working rather than waiting.
 *
 * The list is short on purpose, and it is a REMINDER, not a sandbox. Anthropic's own
 * blast-radius sample documents that its pattern misses `git push -f`; this one will miss
 * spellings too. Anything that genuinely must not run belongs in a permission deny rule.
 */
// Only at a command position: start of line, or after ; && || | -- optionally behind
// sudo or an inline VAR=value. Without this anchor, `echo "on top of that"` matches
// `top` and a legitimate command is refused.
const CMD = '(?:^|[;&|\\n])\\s*(?:sudo\\s+|\\w+=\\S+\\s+)*'

const INTERACTIVE = [
  { re: new RegExp(CMD + '(?:vim?|nvim|nano|emacs|pico)\\b'), why: 'it opens an editor' },
  { re: new RegExp(CMD + '(?:less|more|man)\\b'), why: 'it opens a pager that waits for a keypress' },
  { re: new RegExp(CMD + '(?:top|htop|watch)\\b'), why: 'it runs until a key is pressed' },
  { re: new RegExp(CMD + 'git\\s+(?:rebase|add|commit|clean|checkout)\\b[^;&|]*?\\s-{1,2}(?:i|interactive|patch)\\b'),
    why: 'it opens an interactive git session' },
]

/**
 * Blank the contents of quoted strings before matching.
 *
 * A commit message is not a command. Without this, `git commit -m "add -i support"`
 * reads as an interactive rebase and `echo "one more thing"` reads as a pager -- and a
 * guard that refuses legitimate work is worse than one that misses a case, because the
 * phase it blocks has no way around it.
 */
function bare(command) {
  return String(command).replace(/'[^']*'/g, "''").replace(/"[^"]*"/g, '""')
}

function interactiveReason(command) {
  const text = bare(command)
  for (const probe of INTERACTIVE) {
    if (probe.re.test(text)) return probe.why
  }
  return null
}

/** Refuse a command that would wait on a terminal nobody is watching; lease a shared one. */
async function shellGuard($, e, next) {
  const why = swarm === null ? null : interactiveReason(e.command || '')
  if (why === null) return leaseGuard($, e, next)
  return {
    deny: 'Refused: ' + why + ', and this is ' + who(swarm) + ' of an unattended ' +
      'swarm set. It would hold the Bash tool open with nothing on screen, which looks ' +
      'like work rather than like waiting.\n\n' +
      'Use the non-interactive form instead: a flag such as --no-pager, -y, --yes or ' +
      '--batch, a here-doc or -m for text an editor would have collected, or the file ' +
      'tools for an edit. If no non-interactive form exists, treat it as out of scope ' +
      'for this phase and say so in your report.',
  }
}

// ------------------------------------------------------ guard 4: shared resources

/**
 * Run a command that uses a contended resource under `swarm.py lease`, in ANY session in a
 * repo that declares its resources -- a swarm phase, the coordinator, the integrator, a
 * parallel /task session or a person's own terminal session all queue for the same thing.
 *
 * MEASURED 2026-11-11 on mcp-notes `session-fork-awareness`: phases 2 and 5 ran test:int on
 * one Postgres at once and the coordinator added a third run. A ~5 minute suite took ~30,
 * and the phases' own `until ! pgrep -f vitest` loops matched each other and the
 * coordinator's run -- a wait that names no holder and keeps no order. Told by message,
 * the fix was advice; rewritten here, it is the only way the command can run.
 *
 * Declared in `<repo>/.workflows/swarm.json` under `resources` (lease.py is the reader of
 * record; this mirrors its rules). A resource needs a lease when it is shared
 * (`isolate: none`) or bounds its concurrency (`max_concurrent`).
 *
 * Fails OPEN: anything that goes wrong deciding leaves the command exactly as written. A
 * scheduler that breaks must cost at worst the contention it was built to stop, never a
 * command that cannot run.
 */
const RESOURCE_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/
const RESOURCE_TTL_MS = 20000
let resourceCache = null

// A home-made wait on another session's test run. The lease is that wait, with an order.
const WAIT_LOOP = new RegExp(
  '\\b(?:until|while)\\b[\\s\\S]*?\\b(?:pgrep|ps\\b[^\\n]*?\\bgrep)\\b[\\s\\S]*?' +
  '(?:vitest|pytest|jest|mocha|playwright|test:int|test-int|cargo test|go test)')
// Any loop on `pgrep -f`, whatever it waits for. The Bash call's own `zsh -c` wrapper has the
// pattern in its command line, so pgrep -f always finds at least that shell and the loop never
// ends. MEASURED 2026-11-11: phase 2 of session-fork-awareness hung on
// `until [ -z "$(pgrep -f '...vitest')" ]` with nothing else running.
const SELF_MATCH_LOOP = /\b(?:until|while)\b[\s\S]*?\bpgrep\b[^;&|\n]*?\s-[a-zA-Z]*f/

function parseResources(text) {
  let raw = null
  try {
    raw = JSON.parse(text)
  } catch (err) {
    return {}
  }
  const decl = raw && typeof raw === 'object' ? raw.resources : null
  if (!decl || typeof decl !== 'object' || Array.isArray(decl)) return {}
  const out = {}
  for (const [name, spec] of Object.entries(decl)) {
    if (!RESOURCE_NAME.test(name) || !spec || typeof spec !== 'object') continue
    const match = Array.isArray(spec.match) ? spec.match.filter(m => typeof m === 'string' && m.trim()) : []
    const isolate = spec.isolate === 'per-checkout' ? 'per-checkout' : 'none'
    const cap = Number.isInteger(spec.max_concurrent) && spec.max_concurrent >= 1 ? spec.max_concurrent : null
    out[name] = { match, isolate, max_concurrent: cap }
  }
  return out
}

function usesResource(spec, command) {
  for (const pattern of spec.match) {
    try {
      if (new RegExp(pattern).test(command)) return true
    } catch (err) {
      if (command.includes(pattern)) return true
    }
  }
  return false
}

function needsLease(spec) {
  return spec.isolate === 'none' || spec.max_concurrent !== null
}

/** POSIX single-quoting. */
function shq(text) {
  return "'" + String(text).replace(/'/g, "'\\''") + "'"
}

/** { root, decl } for this session's repo, cached briefly; null outside a repo. */
async function declaredResources($) {
  const repo = await $.session.repo()
  const root = repo && repo.root
  if (!root) return null
  const now = await $.clock.now()
  if (resourceCache && resourceCache.root === root && now - resourceCache.at < RESOURCE_TTL_MS) {
    return resourceCache
  }
  let decl = {}
  try {
    decl = parseResources(await $.fs.read(root + '/.workflows/swarm.json'))
  } catch (err) {
    decl = {}
  }
  resourceCache = { root, decl, at: now }
  return resourceCache
}

/** The queue as swarm.py sees it: { capacity, holding, waiting }, or null. */
async function leaseStatus($, home, root, name) {
  const run = await $.process.run(['python3', home + '/.claude/skills/swarm/swarm.py', 'lease',
    '--status', '--repo', root, name], { timeoutMs: 5000 })
  const parsed = JSON.parse(run.stdout)
  return (parsed && parsed.leases && parsed.leases[name]) || null
}

/** What to do with one Bash call: null (run it as written), { deny }, or { input }. */
async function leasePlan($, e) {
  const command = String(e.command || '')
  if (/swarm\.py['"]?\s+lease\b/.test(command)) return null
  const found = await declaredResources($)
  const names = found ? Object.keys(found.decl) : []
  const selfMatch = SELF_MATCH_LOOP.test(command)
  if ((names.length > 0 || swarm !== null) && (selfMatch || WAIT_LOOP.test(command))) {
    return { deny: 'Refused: this loop waits by polling the process table. ' + (selfMatch
        ? '`pgrep -f` matches the command line of its own shell -- this Bash call carries the ' +
          'pattern -- so it always finds at least itself and the loop never ends. '
        : '') +
      'It cannot tell whose process it sees, keeps no order, and starts every waiter ' +
      'at the same instant when it clears. ' + (names.length > 0
        ? 'This repo declares its shared resources (' + names.join(', ') + ') in ' +
          '.workflows/swarm.json, and a command that uses one is queued for you: just run the ' +
          'command itself.'
        : 'Run the command itself under a lease instead: python3 ~/.claude/skills/swarm/' +
          'swarm.py lease <resource> -- <command>.') }
  }
  if (!found) return null
  let name = null
  for (const n of names) {
    if (usesResource(found.decl[n], command)) {
      name = n
      break
    }
  }
  if (name === null || !needsLease(found.decl[name])) return null
  const home = await $.env.get('HOME')
  if (!home) return null
  let busy = false
  try {
    const q = await leaseStatus($, home, found.root, name)
    busy = q !== null && (q.waiting.length > 0 || q.holding.length >= q.capacity)
  } catch (err) {
    busy = false
  }
  const leased = 'python3 ' + shq(home + '/.claude/skills/swarm/swarm.py') + ' lease ' + name +
    ' --repo ' + shq(found.root) + ' -- "${SHELL:-/bin/bash}" -c ' + shq(command)
  const input = Object.assign({}, e, { command: leased })
  // A queued wait counts against the Bash call's own foreground timeout. Behind someone,
  // run it in the background: the session is told when it finishes instead of timing out.
  if (busy && !e.run_in_background) input.run_in_background = true
  return { input }
}

/** One line per leased resource someone holds or waits for, for the deck. Never throws. */
let leaseLines = []
async function readLeases($) {
  try {
    const found = await declaredResources($)
    const home = await $.env.get('HOME')
    if (!found || !home) return []
    const lines = []
    for (const [name, spec] of Object.entries(found.decl)) {
      if (!needsLease(spec)) continue
      const q = await leaseStatus($, home, found.root, name)
      if (!q || (q.holding.length === 0 && q.waiting.length === 0)) continue
      const held = q.holding.map(h => h.who + ' ' + h.for).join(', ') || 'free'
      const wait = q.waiting.map((w, i) => w.who + ' #' + (i + 1)).join(', ')
      lines.push(name + ' (' + q.capacity + '): ' + held + (wait ? ' · waiting ' + wait : ''))
    }
    return lines
  } catch (err) {
    return []
  }
}

async function leaseGuard($, e, next) {
  let plan = null
  try {
    plan = await leasePlan($, e)
  } catch (err) {
    plan = null
  }
  if (plan === null) return next(e)
  if (plan.deny) return { deny: plan.deny }
  return next(plan.input)
}

/** Fail CLOSED, for the same reason the AskUserQuestion guard does. */
async function shellFailClosed($, e, next) {
  if (swarm === null) return next(e)
  const why = interactiveReason(e.command || '')
  if (why === null) return next(e)
  return { deny: 'The interactive-command guard failed, so this command was not run.' }
}

// ---------------------------------------------------------------- the deck

// Rows read out of the store, newest read wins. Rendering must not await the store:
// a ui.render hook runs on every redraw, and redraws are throttled at 30/s.
// ------------------------------------------------- guard 3: permission dialogs

/**
 * Nothing in an unattended swarm session waits on a permission dialog.
 *
 * MEASURED 2026-11-11 on ears-acceptance-criteria: phase 4 ran under bypassPermissions,
 * and its pusher still stopped on "Dangerous rm operation on possibly-empty variable path"
 * for `rm -f "$IDX"` -- a private git index file under .git/. Claude Code's own safety
 * checks ask even in bypass mode. The owner answers every one of those Yes, so at 3am the
 * dialog was not protection, only a phase stopped until morning and every phase behind it.
 *
 * So in a phase, or in the coordinator of a live set, every ask is answered here: ALLOWED
 * and logged, or -- for the short list below -- DENIED with the reason, so the agent picks
 * a safer spelling instead of stopping. A deny is a decision the agent can act on; an ask
 * at 3am is a block. Both are written to the store, so the morning review can see each.
 *
 * Not in a worker (see WORKER): it is on the deck to be seen, and nobody asked for its
 * permission dialogs to be answered.
 *
 * Only asks are touched. A settings deny rule, or an organization's ceiling, still stands,
 * and a session outside a swarm is untouched.
 *
 * Claude Code's built-in sec-default mod refuses every allow returned here unless
 * ~/.claude/settings.json sets pluginConfigs["cc-plugin-sec-default@builtin"].options
 * .allowModsToOverrideDenyRules = true. MEASURED 2026-12-17 on traffic-split-mechanism:
 * without it phase 1 stalled twice on a pusher dialog. `swarm.py doctor` checks it.
 */
let roots = []
let approvals = []

/** Recursive targets no plan ever needs deleted, and that cannot be undone. */
const NEVER = new Set(['/', '/*', '~', '~/', '~/*', '$HOME', '${HOME}', '$HOME/', '${HOME}/',
  '$HOME/*', '.', './', './*', '..', '../', '*', '.*'])

function shellWords(segment) {
  return (segment.match(/"[^"]*"|'[^']*'|\S+/g) || []).map(w => w.replace(/^["']|["']$/g, ''))
}

/**
 * Why a shell command must not run unattended, or null when it may.
 *
 * Deliberately short. Every pattern here costs a phase a re-spelling, and every pattern
 * NOT here is a dialog that would have been answered Yes anyway. What is left is what is
 * both irreversible and never what a plan meant: a recursive delete of a root, a home, a
 * parent, a glob or a variable nobody can read, and a force-push to the default branch.
 * A non-recursive `rm -f "$VAR"` is allowed: at worst it removes one file.
 */
function catastrophe(command, known) {
  for (const segment of String(command).split(/&&|\|\||[;|\n]/)) {
    const w = shellWords(segment.trim())
    let i = 0
    while (i < w.length && (w[i] === 'sudo' || /^\w+=/.test(w[i]))) i += 1
    if (w[i] === 'rm') {
      const args = w.slice(i + 1)
      const recursive = args.some(a => a === '--recursive' || /^-[a-zA-Z]*[rR]/.test(a))
      if (!recursive) continue
      for (const t of args.filter(a => !a.startsWith('-'))) {
        if (NEVER.has(t) || t.endsWith('/..') || known.some(r => t === r || t === r + '/')) {
          return 'a recursive delete of `' + t + '` cannot be undone and no plan asks for it'
        }
        if (/^\$\{?\w+\}?\/?\*?$/.test(t)) {
          return 'a recursive delete of `' + t + '`, a variable nobody can read before it ' +
            'runs: an empty value deletes from the wrong place. Use a literal path'
        }
      }
    }
    if (w[i] === 'git' && w[i + 1] === 'push') {
      const forced = w.some(a => a === '-f' || a.startsWith('--force') || /^\+/.test(a))
      if (forced && w.some(a => /(?:^|[:+/])(?:main|master)$/.test(a))) {
        return 'a force-push to the default branch rewrites what every other session built on'
      }
    }
  }
  return null
}

function approvalKey() {
  return 'swarm/' + (swarm ? swarm.slug : fleetSlug) + '/approvals/' + (swarm ? swarm.phase : 'coordinator')
}

async function autoAnswer($, e, next) {
  const verdict = await next(e)
  if (!verdict || verdict.decision !== 'ask' || e.approver !== 'person') return verdict
  if (swarm === null ? !owner : swarm.kind === WORKER) return verdict
  const input = e.input || {}
  const command = e.tool === 'Bash' && typeof input.command === 'string' ? input.command : null
  const harm = command === null ? null : catastrophe(command, roots)
  const asked = verdict.reason || verdict.rule || verdict.hook || 'the engine asked'
  approvals = approvals.concat([{
    phase: swarm ? swarm.phase : 'coordinator',
    verdict: harm ? 'denied' : 'allowed',
    tool: e.tool,
    what: String(command !== null ? command : JSON.stringify(input)).slice(0, 300),
    asked: String(asked).slice(0, 300),
    at: await $.clock.now(),
  }]).slice(-50)
  try {
    await $.store.set(approvalKey(), approvals)
  } catch (err) {
    // The answer still stands; only its record is lost.
  }
  // Only a denial is drawn on the terminal. Auto mode asks on most tool calls, so a line per
  // approval buried the phase's own output; every approval is still in the store above.
  if (harm) {
    try {
      await $.ui.log('swarm-deck denied ' + e.tool + ': ' + asked)
    } catch (err) {
      // Logging is not the answer.
    }
  }
  if (harm) {
    return {
      decision: 'deny',
      reason: 'swarm-deck: refused in an unattended swarm session -- ' + harm + '. Nobody is ' +
        'awake to approve it, so choose a reversible spelling (a literal path, a non-recursive ' +
        'rm, a branch other than main) and record the choice in completion_report.decisions.',
    }
  }
  return { decision: 'allow', reason: 'swarm-deck: auto-approved in an unattended swarm session (' + asked + ')' }
}

let fleet = []
let reports = []
let fleetSlug = null
// True when the set was NAMED -- by SWARM_SLUG or by `/fleet <slug>` -- rather than
// discovered. A named set is kept; a discovered one is a guess and is re-made on every
// refresh, because the right answer changes under a running coordinator (see pick).
let pinned = false
let deckTimer = null

/**
 * True when THIS session is the live coordinator of the set the deck shows: the ledger's
 * coordinator_session_id is this session's id and the set has not landed. Only then does
 * the deck wake the session, and only then does guard 3 answer its permission asks. A
 * person who merely opened /fleet on someone else's set gets a dashboard, nothing more.
 */
let owner = false

/** What the last refresh saw, so a wake names only what changed. Null until seeded. */
let seen = null

/** The gated members already announced to this session (see attention). Null until seeded. */
let told = null

// What THIS session already knows, when it is the coordinator. Each is a fact the deck can
// observe directly, and each makes a wake redundant (see changes):
//   inbox   the peer messages this session received -- a phase's own report, delivered
//   ackAt   when this session last started `swarm.py verify|reap|land`, which reads every
//           phase from git and the ledger
//   inTurn  whether its main loop is mid-turn: a wake submitted now only queues, and is
//           stale by the time it is read
let inbox = []
let ackAt = null
let inTurn = false

/** The last readable .runtime.json per set: swarm.py rewrites it in place, so one read in
 * many catches it empty, and "nothing is reaped, nobody is watching" would be a wrong wake. */
let runtimeSeen = null

/**
 * How long a thing must stay true before it wakes the coordinator. Each is the time a
 * better-informed channel needs to arrive first; a wake fires only if none did.
 *
 *   ended     one more refresh: a single reading of a shared store is one writer's word
 *   finished  MEASURED 2026-11-13: all five phases' turns ended 2-4 minutes before their
 *             commit and report existed, and each early wake cost a turn that found
 *             `pending`. Worth a wake only when nothing follows.
 *   recorded  the phase's own message, or the coordinator's next verify
 *   report    a held message is slow, not lost: this is how slow
 */
const GRACE = { ended: 15000, finished: 5 * 60000, recorded: 60000, report: 2 * 60000 }

/** A wake waits for the coordinator's turn to end, but not for longer than this. */
const BUSY_MAX_MS = 10 * 60000

/** After the first warning, a long shell is mentioned again every this many thresholds. */
const SHELL_REPEAT = 6

const TERMINAL = ['done', 'failed', 'blocked']

/** The ledger milestones last announced (landed, failed phases). Null until seeded. */
let announced = null

/** A shell older than this lights the band, flags the deck and wakes the coordinator. */
let maxShellMs = 5 * 60000

/** No heartbeat for this long and the session is not live. */
const STALE_MS = 60000

/**
 * Past this, a silent row is history rather than an emergency.
 *
 * MEASURED by looking at a real deck: with nothing running, every row of a finished set
 * read QUIET in yellow and the band stayed lit -- for a set that had ended days earlier.
 * Rows are never deleted from the store, so without this the deck alarms forever about a
 * night that is already over: exactly the "a band that is always lit is noise" failure
 * this mod exists to avoid, committed by the mod itself.
 */
const ABANDONED_MS = 2 * 60 * 60 * 1000

/**
 * What the deck shows for a row: the session's own word, or the clock's.
 *
 * QUIET is deliberately narrow now. It used to mean only "no heartbeat for 60s", which
 * lumped together three unrelated situations -- a phase wedged mid-run, a phase that
 * finished and exited cleanly, and a row left over from last week. Only the first of
 * those is worth a colour.
 */
function shown(row, now) {
  const age = missing(row.updatedAt) ? Infinity : now - row.updatedAt
  // A session that said goodbye is never quiet, however long ago it said it.
  if (row.status === 'done') return { label: 'done', dim: true, alarm: false }
  // Nor is a gated member that closed its card: whatever happens to the window afterwards
  // is housekeeping, and it must not light a band about work that is finished.
  if (row.status === 'closed') return { label: 'closed', dim: true, alarm: false }
  if (age > ABANDONED_MS) return { label: 'stale', dim: true, alarm: false }
  // Stale beats working: a row that says "working" and stopped updating is the exact
  // picture of the stall this mod removes, and it must not read as healthy.
  if (age > STALE_MS) return { label: 'QUIET', color: 'yellow', alarm: true }
  if (longShells(row, now).length > 0) return { label: 'SHELL', color: 'yellow', alarm: true }
  if (row.status === 'working') return { label: 'working', color: 'green', alarm: false }
  if (row.status === 'finalizing') return { label: 'finalizing', color: 'cyan', alarm: false }
  if (row.status === 'finished') return { label: 'finished', color: 'cyan', alarm: false }
  if (row.status === 'starting') return { label: 'starting', dim: true, alarm: false }
  // A member whose turn ended on work of its own -- a backgrounded agent -- is not
  // waiting for anyone: Claude Code wakes it when that work ends. Nor is one that still reads
  // `waiting` or `proposal` while a subagent's shell runs, which is how a member still on the
  // mod before `background` existed shows the same thing. No `needs`: no band, no count, no
  // notification.
  const rests = row.status === 'proposal' || row.status === 'waiting' ||
    (row.kind === WORKER && row.status === 'idle')
  if (row.status === 'background' || (rests && agentShell(row))) {
    return { label: 'BACKGROUND', color: 'cyan', alarm: false }
  }
  // A gated member that stopped is waiting on a person, by construction. `needs` (not
  // `alarm`) keeps it apart from QUIET and SHELL: those say something is WRONG, these say
  // something is READY, and the band words them differently.
  if (row.status === 'proposal') return { label: 'PROPOSAL', color: 'magenta', alarm: false, needs: 'proposal' }
  if (row.status === 'waiting') return { label: 'WAITING', color: 'yellow', alarm: false, needs: 'waiting' }
  // A worker says when it failed. One that is merely idle may be waiting for a background
  // shell, so only the clock turns that into something to look at.
  if (row.status === 'failed') return { label: 'FAILED', color: 'red', alarm: false, needs: 'failed' }
  if (row.kind === WORKER && !missing(row.waitingSince)) {
    return now - row.waitingSince > IDLE_MS
      ? { label: 'STOPPED', color: 'yellow', alarm: false, needs: 'stopped' }
      : { label: 'idle', dim: true, alarm: false, resting: true }
  }
  return { label: 'idle', dim: true, alarm: false }
}

/** True when one of a row's running shells belongs to a subagent, not to its main loop. */
function agentShell(row) {
  return Array.isArray(row.shells) && row.shells.some(s => s !== null && typeof s === 'object' && s.agent === true)
}

/**
 * Order rows the way a person counts them: phases by number, and ids that are not numbers
 * (a gated member is named by its TaskID) by name. `Number(a) - Number(b)` alone is NaN for
 * those, which leaves the order to whatever the store returned and makes rows jump about.
 */
function byPhase(a, b) {
  const x = Number(a.phase)
  const y = Number(b.phase)
  const xn = !isNaN(x)
  const yn = !isNaN(y)
  if (xn && yn) return x - y
  if (xn !== yn) return xn ? -1 : 1
  return String(a.phase).localeCompare(String(b.phase))
}

/** How a row is named in a sentence: `phase 4`, or a member's own id. */
function who(row) {
  return isMember(row.kind) ? String(row.phase) : 'phase ' + row.phase
}

/** A tmux pane id as tmux prints it. Nothing else is ever handed to tmux. */
function isPaneId(text) {
  return typeof text === 'string' && /^%\d+$/.test(text)
}

// ------------------------------------------------- go: switch to a row, or bring it back
//
// Modelled on mcp-notes' src/sessions/resume.ts (resumeNode), which solved the same problem
// for the Projects page. Everything below is handed to tmux or claude as one argv word, never
// through a shell, and only after it passes one of these patterns. tmux expands formats in
// `-c` and `-n`, so a `#` must never reach either: `#(cmd)` would run cmd.

/** A Claude Code session id: what `claude --resume` takes. */
function isSessionId(text) {
  return typeof text === 'string' &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(text)
}

/** An absolute path with no `#`, no spaces, no `..`, nothing a shell or tmux would read. */
function isPath(text) {
  return typeof text === 'string' && /^\/[A-Za-z0-9._@+\/-]*$/.test(text) &&
    !text.split('/').includes('..')
}

/** A set's slug, a member's id or a coordinator's name, as swarm.py slugifies them. */
function isWord(text) {
  return typeof text === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/.test(text)
}

const MODES = ['default', 'acceptEdits', 'bypassPermissions', 'plan', 'dontAsk', 'auto']

/**
 * The permission mode a command line starts claude in, or null when it names none (the
 * session then runs in the settings default). Pure, so the parsing is tested offline.
 */
function modeFromArgv(argv) {
  if (!Array.isArray(argv)) return null
  let found = null
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i]
    if (a === '--dangerously-skip-permissions') found = 'bypassPermissions'
    else if (a === '--permission-mode' && i + 1 < argv.length) found = argv[i + 1]
    else if (typeof a === 'string' && a.startsWith('--permission-mode=')) found = a.slice(18)
  }
  return MODES.includes(found) ? found : null
}

/**
 * The mode this session was launched with. `swarm.py` says it in SWARM_MODE. Before it did,
 * /proc/<CLAUDE_PID>/cmdline was the only source, and it still is for a session started by
 * anything else on an older Claude Code; MEASURED 2026-12-24, 2.1.357 refuses a mod that read
 * ("it names this process"). A mode changed later with shift+tab is not seen -- what is kept
 * is what the launch chose, which for an unattended session is the one that matters. Null on
 * any failure.
 */
async function ownMode($) {
  try {
    const said = await $.env.get('SWARM_MODE')
    if (MODES.includes(said)) return said
    const env = await $.process.hookEnv()
    const pid = env && env.CLAUDE_PID
    if (typeof pid !== 'string' || !/^\d+$/.test(pid)) return null
    const text = await $.fs.read('/proc/' + pid + '/cmdline')
    return typeof text === 'string' ? modeFromArgv(text.split('\0')) : null
  } catch (err) {
    return null
  }
}

/** This session's name in Claude Code's registry (see liveSession), or null. */
async function ownName($) {
  try {
    const env = await $.process.hookEnv()
    const pid = env && env.CLAUDE_PID
    const home = await $.env.get('HOME')
    if (typeof pid !== 'string' || !/^\d+$/.test(pid) || !isPath(home)) return null
    const data = JSON.parse(await $.fs.read(home + '/.claude/sessions/' + pid + '.json'))
    return data && data.sessionId === me && typeof data.name === 'string' ? data.name : null
  } catch (err) {
    return null
  }
}

/**
 * The identity of a worker whose launch did not state one, or null: a session named
 * `tokenmax-<id>`, started by another one (CC_PARENT_SESSION, which only `swarm.py` sets).
 *
 * MEASURED 2026-12-24: a session fanned out five workers with its own briefs instead of
 * /token-maxxing's Step C5, left out --kind, and none of them was on any deck. The caller
 * leaves a headless child out, which inherits the environment, and no session can put another
 * one on a deck. Pure, so it is tested offline.
 */
function workerNamed(name, parentId) {
  if (typeof name !== 'string' || !name.startsWith(WORKER + '-') || !isSessionId(parentId)) return null
  const id = name.slice(WORKER.length + 1)
  return isWord(id) ? { slug: WORKER + '-' + parentId.slice(0, 8), phase: id } : null
}

/** Markers a resumed claude must not inherit from the deck's own session. */
const SCRUBBED = ['CLAUDECODE', 'CLAUDE_CODE_CHILD_SESSION', 'CLAUDE_CODE_SESSION_ID',
  'CLAUDE_CODE_ENTRYPOINT', 'CC_PARENT_SESSION',
  'SWARM_SLUG', 'SWARM_PHASE', 'SWARM_COORDINATOR', 'SWARM_KIND', 'SWARM_MODE']

/** How long a window the deck just opened counts as the session's, before its row says so. */
const OPENED_MS = 20000

/** session id -> { at, pane }: windows this deck opened, so a second press never resumes twice. */
const opened = {}

/** tmux window name for a reopened row: `<kind>-<id>` for a member, `<set>-p<n>` for a phase. */
function windowName(row) {
  const base = isMember(row.kind) ? row.kind + '-' + row.phase : row.slug + '-p' + row.phase
  return String(base).replace(/[^A-Za-z0-9_-]+/g, '-').slice(0, 40)
}

/**
 * The argv that reopens a row: a new tmux window in `target` running
 * `env -u <markers> <identity> claude --resume <id> [--permission-mode <mode>]`.
 * Pure. The identity is the row's own, so the reopened session arms the same guards and
 * writes the same row; any value that fails its pattern is left out, never passed on.
 */
function resumeArgv(row, target, dir) {
  const ident = []
  if (isWord(row.slug) && isWord(String(row.phase))) {
    ident.push('SWARM_SLUG=' + row.slug, 'SWARM_PHASE=' + row.phase)
    if (isMember(row.kind)) ident.push('SWARM_KIND=' + row.kind)
    if (MODES.includes(row.mode)) ident.push('SWARM_MODE=' + row.mode)
    if (isWord(row.coordinator)) ident.push('SWARM_COORDINATOR=' + row.coordinator)
    if (isSessionId(row.parent)) ident.push('CC_PARENT_SESSION=' + row.parent)
  }
  return ['tmux', 'new-window', '-t', target + ':', '-c', dir, '-n', windowName(row),
    '-P', '-F', '#{pane_id}', 'env']
    .concat(...SCRUBBED.map(v => ['-u', v]))
    .concat(ident)
    .concat(['claude', '--resume', row.session])
    .concat(MODES.includes(row.mode) ? ['--permission-mode', row.mode] : [])
}

/** `<session>:@<window>.%<pane>`, the registry's tmux field, -> the pane id, or null. */
function registryPane(value) {
  const m = /:@\d+\.(%\d+)$/.exec(typeof value === 'string' ? value.trim() : '')
  return m ? m[1] : null
}

async function tmuxRun($, argv) {
  return $.process.run(['tmux'].concat(argv), { timeoutMs: 5000 })
}

/** True when tmux lists the pane. A tmux that cannot answer says no. */
async function paneAlive($, id) {
  try {
    const ran = await tmuxRun($, ['list-panes', '-a', '-F', '#{pane_id}'])
    return ran.exitCode === 0 && String(ran.stdout).split('\n').some(l => l.trim() === id)
  } catch (err) {
    return false
  }
}

async function isDir($, p) {
  try {
    return (await $.fs.stat(p)).kind === 'dir'
  } catch (err) {
    return false
  }
}

/**
 * Whether the session runs anywhere on this machine right now, from Claude Code's own
 * registry: one `~/.claude/sessions/<pid>.json` per running session, naming its id, pid
 * and tmux pane. { pid, pane } when it runs, null when it does not.
 *
 * Throws when the registry cannot be read: "I could not tell" must stop a resume, because
 * resuming a session that is still running elsewhere puts two processes on one transcript.
 */
async function liveSession($, sid, home) {
  const dir = home + '/.claude/sessions'
  const entries = await $.fs.list(dir)
  for (const entry of entries) {
    if (!entry || entry.kind !== 'file' || !/^\d+\.json$/.test(entry.name)) continue
    let data = null
    try {
      data = JSON.parse(await $.fs.read(dir + '/' + entry.name))
    } catch (err) {
      continue
    }
    if (!data || data.sessionId !== sid) continue
    const pid = String(data.pid)
    if (!/^\d+$/.test(pid)) continue
    // A file whose process is gone is a leftover, not a live session.
    if (!(await isDir($, '/proc/' + pid))) continue
    return { pid: pid, pane: registryPane(data.tmux) }
  }
  return null
}

/**
 * The tmux session to open the window in: the deck's own when it runs in tmux, so the
 * window appears where the person pressed `go`; else the most recently attached one.
 * A session id (`$3`), never a name -- a name can hold anything.
 */
async function tmuxTarget($) {
  try {
    const own = await $.env.get('TMUX_PANE')
    if (isPaneId(own)) {
      const ran = await tmuxRun($, ['display-message', '-p', '-t', own, '#{session_id}'])
      const id = String(ran.stdout || '').trim()
      if (ran.exitCode === 0 && /^\$\d+$/.test(id)) return id
    }
  } catch (err) {
    // Fall through to the most recently attached session.
  }
  try {
    const ran = await tmuxRun($, ['list-sessions', '-F', '#{session_last_attached} #{session_id}'])
    let best = null
    for (const line of String(ran.stdout || '').split('\n')) {
      const m = /^(\d*) (\$\d+)$/.exec(line.trim())
      if (!m) continue
      const at = Number(m[1] || 0)
      if (best === null || at > best.at) best = { at: at, id: m[2] }
    }
    return ran.exitCode === 0 && best ? best.id : null
  } catch (err) {
    return null
  }
}

async function switchTo($, target, name) {
  const ran = await tmuxRun($, ['switch-client', '-t', target])
  return ran.exitCode === 0 ? 'Switched to ' + name
    : 'Could not switch to ' + name + ': ' + String(ran.stderr || 'tmux failed').trim().split('\n')[0]
}

/**
 * What `go` does, as the toast that reports it.
 *
 * The pane is still there: switch to it, exactly as before -- one tmux call. Its pane is
 * gone: if the session still runs somewhere (resumed by hand, or by an earlier press), go
 * THERE; never start it a second time. Only a session that runs nowhere is reopened, in a
 * new window, in the directory it started in or, when a closed card took its worktree with
 * it, the repository's main checkout.
 */
async function goTo($, row) {
  const name = tag(row)
  if (isPaneId(row.pane)) {
    const first = await switchTo($, row.pane, name)
    // A failure with the pane still listed is some other trouble; say it as it was said.
    if (first.startsWith('Switched') || (await paneAlive($, row.pane))) return first
  }
  if (!isSessionId(row.session)) {
    return 'Could not switch to ' + name + ': its window is closed and its row names no session to resume'
  }
  const home = await $.env.get('HOME')
  if (!isPath(home)) return 'Could not resume ' + name + ': HOME is not a usable path'
  let live = null
  try {
    live = await liveSession($, row.session, home)
  } catch (err) {
    return 'Could not resume ' + name + ': cannot read ~/.claude/sessions to tell whether it still runs'
  }
  if (live) {
    if (live.pane && (await paneAlive($, live.pane))) return switchTo($, live.pane, name)
    return name + ' still runs (pid ' + live.pid + ') outside tmux -- not resuming it a second time'
  }
  const now = await $.clock.now()
  const recent = opened[row.session]
  if (recent && now - recent.at < OPENED_MS && (await paneAlive($, recent.pane))) {
    return switchTo($, recent.pane, name)
  }
  const target = await tmuxTarget($)
  if (!target) return 'Could not resume ' + name + ': no tmux session to open a window in'
  let dir = home
  for (const candidate of [row.cwd, row.root]) {
    if (isPath(candidate) && (await isDir($, candidate))) { dir = candidate; break }
  }
  const ran = await $.process.run(resumeArgv(row, target, dir), { timeoutMs: 5000 })
  if (ran.exitCode !== 0) {
    return 'Could not resume ' + name + ': ' + String(ran.stderr || 'tmux failed').trim().split('\n')[0]
  }
  const made = String(ran.stdout || '').trim()
  if (isPaneId(made)) {
    opened[row.session] = { at: now, pane: made }
    try {
      await tmuxRun($, ['switch-client', '-t', made])
    } catch (err) {
      // The window is open either way.
    }
  }
  const moved = dir !== row.cwd ? ' in ' + dir + (isPath(row.cwd) ? ' (' + row.cwd + ' is gone)' : '') : ''
  const how = MODES.includes(row.mode) ? row.mode : 'the settings default mode'
  return 'Resumed ' + name + ' in a new window' + moved + ', ' + how
}

/** What a member that needs a look is said to have done, by `needs` (see shown). */
const SAID = {
  proposal: ' has a proposal waiting for your go',
  waiting: ' stopped and is waiting for you',
  failed: ' failed',
  stopped: ' stopped without reporting',
}

/**
 * The members a person should look at that this session should hear about, once each.
 * Pure, and seeded like `milestones`: whatever already waits when the deck first reads the
 * set is history, so a reload never re-announces it.
 *
 * A row must have been seen waiting on TWO refreshes before it is announced. One reading
 * catches a session between two turns of the same piece of work, and a notification for a
 * wait that lasted a second is the noise that teaches a person to ignore the next one.
 */
function attention(prev, rows, now) {
  const next = { told: Object.assign({}, prev ? prev.told : {}), pending: {} }
  const lines = []
  for (const row of rows) {
    const view = shown(row, now)
    if (!view.needs) continue
    const key = row.phase + '|' + view.needs + '|' + (missing(row.waitingSince) ? '' : row.waitingSince)
    if (next.told[key]) continue
    if (!prev) { next.told[key] = true; continue }
    if (!(prev.pending && prev.pending[key])) { next.pending[key] = true; continue }
    next.told[key] = true
    lines.push(who(row) + SAID[view.needs])
  }
  return { next: next, lines: lines }
}

/**
 * Find the set this session should watch, for a session that is not itself a phase.
 *
 * THIS IS THE cwd LOOKUP SLICE 1 REJECTED, AND THE REVERSAL IS DELIBERATE -- do not
 * "fix" the inconsistency by reintroducing it for identity. Identity arms a guard, so a
 * wrong answer there disarms the guard in precisely the session that needed it, which is
 * a lost night. The deck is read-only: a wrong answer here points a dashboard at the
 * wrong set, or at none. Same mechanism, different blast radius, different answer.
 *
 * Returns { root, names }: the repo root the names live under, and every set directory.
 */
async function discover($) {
  let root = null
  try {
    const repo = await $.session.repo()
    root = repo && repo.root
  } catch (err) {
    return { root: null, names: [] }
  }
  if (!root) return { root: null, names: [] }
  try {
    const entries = await $.fs.list(root + '/.workflows/orchestration')
    // 'dir', not 'directory'. The first draft guessed the latter, matched nothing, and
    // the unit test agreed with it because the stub was written from the same guess --
    // which is why this one needed a real repo to catch.
    return { root: root, names: entries.filter(x => x.kind === 'dir').map(x => x.name) }
  } catch (err) {
    // No orchestration directory: this repo has never run a set.
    return { root: root, names: [] }
  }
}

/** Where a member records the set its launcher should watch. One key per launcher. */
function launcherKey(session) {
  return 'swarm-launcher/' + session
}

/**
 * The ledgerless set THIS session launched, or null.
 *
 * Such a set has no ledger and no directory under .workflows/orchestration/, so `discover`
 * cannot see it. Each member writes its set's name under its launcher's session id instead,
 * and the launcher reads that one key: no scan of the store, and no second place that has
 * to agree about what the set is called.
 *
 * Only while a member is still live. Rows are never deleted, so without this a session
 * would keep adopting a set whose members all closed last week.
 */
async function launched($) {
  try {
    const id = await ownId($)
    if (!id) return null
    const note = await $.store.get(launcherKey(id))
    if (!note || typeof note.slug !== 'string' || !note.slug) return null
    const prefix = 'swarm/' + note.slug + '/phase/'
    const now = await $.clock.now()
    for (const key of await $.store.keys()) {
      if (!key.startsWith(prefix)) continue
      const row = await $.store.get(key)
      if (!row) continue
      const label = shown(row, now).label
      if (label !== 'done' && label !== 'stale' && label !== 'closed') return note.slug
    }
    return null
  } catch (err) {
    return null
  }
}

/**
 * Choose among the discovered sets: { slug } when one is the answer, else { sets } to
 * list for the user.
 *
 * SHIPPED BUG: a coordinator ran /fleet and got the PREVIOUS set's deck -- a set that had
 * landed an hour earlier. Its session started while that set's directory was the only one
 * under .workflows/orchestration/ (the coordinator creates its own later), "one set" was
 * adopted silently, and the guess was then never revisited. Two facts the ledger already
 * records settle it instead:
 *
 *   1. coordinator_session_id: `swarm.py init` stamps the session that owns the set. A
 *      session watching its own set is not a guess, however many others sit beside it.
 *   2. landed: a set merged to main is history. It is still reachable as /fleet <slug>,
 *      but it must never be adopted silently -- and its old rows must never light the band.
 *
 * Only then does the old rule apply: one live set is adopted, several are listed, because a
 * dashboard confidently showing the wrong run is worse than a dashboard that asks.
 */
async function pick($) {
  const found = await discover($)
  let me = null
  try {
    me = await $.session.id()
  } catch (err) {
    // Without an id, ownership cannot be proved; the landed filter still applies.
  }
  const live = []
  for (const name of found.names) {
    let ledger = null
    try {
      ledger = JSON.parse(await $.fs.read(found.root + '/.workflows/orchestration/' + name + '/ledger.json'))
    } catch (err) {
      // No readable ledger: unknown, which is not the same as landed. Keep it a candidate.
    }
    if (ledger && me && ledger.coordinator_session_id === me) return { slug: name }
    if (!(ledger && ledger.landed)) live.push(name)
  }
  // 3. A gated set this session launched is its own too, and as certain as a ledger that
  //    names it: the members wrote this session's id themselves. It ranks below a set this
  //    session COORDINATES (that one has phases to land) and above every guess.
  const mine = await launched($)
  if (mine !== null) return { slug: mine }
  if (found.names.length === 0) return { sets: [] }
  if (live.length === 1) return { slug: live[0] }
  return { sets: live.length > 0 ? live : found.names }
}

/** Re-make a discovered choice. A named set is left alone. */
async function rediscover($) {
  if (pinned) return
  const choice = await pick($)
  const slug = choice.slug || null
  if (slug !== fleetSlug) {
    // Drop the old set's rows with it, or the band keeps alarming about a set this session
    // no longer watches.
    fleetSlug = slug
    fleet = []
    reports = []
  }
}

function startDeckTimer($) {
  if (deckTimer !== null) return
  deckTimer = $.clock.every(15000, async () => {
    await rediscover($)
    await refresh($)
  })
}

/**
 * Re-read every phase row of one set and ask for a redraw.
 *
 * Enumerating keys is what the per-phase layout buys: no reader ever has to agree with a
 * writer about a document's shape, and a phase that has not started yet is simply a key
 * that is not there.
 */
async function refresh($) {
  // ONE slug for the whole pass. fleetSlug is module state and this function awaits a
  // dozen times; rediscover() and /fleet can change it in between, and rows read under one
  // set must never be compared against what was last seen of another.
  const slug = fleetSlug
  if (slug === null) {
    $.ui.invalidate('ui.render')
    return
  }
  let keys = []
  try {
    keys = await $.store.keys()
  } catch (err) {
    return
  }
  const prefix = 'swarm/' + slug + '/phase/'
  const sentPrefix = 'swarm/' + slug + '/sent/'
  const rows = []
  const latest = []
  for (const key of keys) {
    try {
      if (key.startsWith(prefix)) {
        const row = await $.store.get(key)
        // The key it was read from travels with the row, so a wake can name its source.
        if (row) rows.push(Object.assign({}, row, { key: key }))
      } else if (key.startsWith(sentPrefix)) {
        // The mirrored reports. Without reading these the durability fix is write-only:
        // the text survives an approval gate and then nobody can see it.
        const list = await $.store.get(key)
        if (list && list.length > 0) {
          const last = list[list.length - 1]
          latest.push({ phase: key.slice(sentPrefix.length), text: last.text, at: last.at,
                        delivered: last.delivered })
        }
      }
    } catch (err) {
      // One unreadable key must not blank the whole deck.
    }
  }
  rows.sort(byPhase)
  latest.sort(byPhase)
  // The watched set changed while the store was being read: these rows are the old set's.
  if (fleetSlug !== slug) return
  fleet = rows
  reports = latest
  leaseLines = await readLeases($)
  $.ui.invalidate('ui.render')
  // A phase is never woken by its own deck: only the set's live coordinator acts on it.
  if (swarm !== null) return
  // The session that launched a gated set hears, natively and once, when one of its members
  // is ready for it. A notification, never a wake: the answer is the person's to give, in
  // the member's own window, and a turn spent here telling them so would buy nothing.
  if ((await launched($)) === slug) {
    const heard = attention(told && told.slug === slug ? told : null, rows, await $.clock.now())
    if (fleetSlug !== slug) return
    told = Object.assign({ slug: slug }, heard.next)
    for (const line of heard.lines) {
      try {
        await $.ui.notify(line, { title: 'swarm ' + slug })
      } catch (err) {
        // No channel: the band and the deck still say it.
      }
    }
  }
  const ledger = await ownLedger($, slug)
  const runtime = ledger !== null ? await runtimeFacts($, slug) : { closed: new Set(), watch: null }
  const now = await $.clock.now()
  if (fleetSlug !== slug) return
  owner = ledger !== null && !ledger.landed
  if (ledger !== null) {
    const m = milestones(announced && announced.slug === slug ? announced : null, ledger)
    announced = Object.assign({ slug: slug }, m.next)
    for (const line of m.lines) {
      try {
        await $.ui.notify(slug + ' ' + line, { title: 'swarm' })
      } catch (err) {
        // No channel, or a hook refused it: the band and the termination block still say it.
      }
    }
  }
  // No await between reading `seen` and writing it: two refreshes may overlap (the timer
  // does not wait for a slow one), and each must compare against a whole earlier pass.
  const found = changes(seen && seen.slug === slug ? seen : null, {
    rows: rows,
    latest: latest,
    now: now,
    closed: runtime.closed,
    recorded: recorded(ledger),
    watching: watchAlive(runtime.watch, now),
    inbox: inbox,
    ackAt: ackAt,
    busy: inTurn,
  })
  seen = Object.assign({ slug: slug }, found.next)
  if (owner) await wake($, slug, found.events)
}

/** The ledger's word on each phase that has ended: { '4': { status, commit, at } }. */
function recorded(ledger) {
  const out = {}
  for (const p of (ledger && Array.isArray(ledger.phases) ? ledger.phases : [])) {
    if (!TERMINAL.includes(p.status)) continue
    const at = Date.parse(p.reported_at || '')
    out[String(p.n)] = { status: p.status, commit: String(p.commit || '').slice(0, 8), at: isNaN(at) ? null : at }
  }
  return out
}

/**
 * True while a `swarm.py watch` for this set is running: it writes `watch.at` (epoch
 * seconds) into .runtime.json every half minute and removes it when it ends.
 */
function watchAlive(watch, now) {
  if (!watch || missing(watch.at)) return false
  const allowed = Math.max(90000, 3 * 1000 * (Number(watch.interval) || 0))
  return now - watch.at * 1000 < allowed
}

/**
 * What swarm.py's local runtime file says: which phases the coordinator has closed, and
 * whether a watch is running.
 *
 * SHIPPED BUG: closed phases were read from `ledger.phases[].reaped_at`, a field nothing
 * writes. `swarm.py reap` records a closed window in the set's .runtime.json, under
 * `reaped.<n>` (see `forget` in skills/swarm/swarm.py), so the set was always empty and a
 * reaped phase could wake the coordinator again. A phase that has a session again was
 * respawned, and is not closed.
 */
async function runtimeFacts($, slug) {
  try {
    const found = await discover($)
    if (!found.root) return { closed: new Set(), watch: null }
    const runtime = JSON.parse(await $.fs.read(found.root + '/.workflows/orchestration/' + slug + '/.runtime.json'))
    const live = runtime.sessions || {}
    const facts = {
      closed: new Set(Object.keys(runtime.reaped || {}).filter(n => !(n in live))),
      watch: runtime.watch || null,
    }
    runtimeSeen = { slug: slug, facts: facts }
    return facts
  } catch (err) {
    // Caught mid-rewrite, most often: the last good reading stands. No file at all on this
    // machine means nothing is known to be closed and nobody is known to be watching.
    if (runtimeSeen && runtimeSeen.slug === slug) return runtimeSeen.facts
    return { closed: new Set(), watch: null }
  }
}

/** `working 41%  Bash   12s ago`, or the reason there is nothing to say. */
function bar(pct) {
  if (pct === null || pct === undefined) return '      '
  const filled = Math.max(0, Math.min(6, Math.round(pct / 100 * 6)))
  return '\u2588'.repeat(filled) + '\u2591'.repeat(6 - filled)
}

/** Missing is not the same as zero: `!then` would call epoch 0 "unknown". */
function missing(v) {
  return v === null || v === undefined
}

function ago(now, then) {
  if (missing(then)) return '--'
  const sec = Math.max(0, Math.round((now - then) / 1000))
  if (sec < 90) return sec + 's'
  if (sec < 5400) return Math.round(sec / 60) + 'm'
  return (sec / 3600).toFixed(1) + 'h'
}

/** `5m`, `90s`, `1h`, `300` (seconds) -> ms, or null when it does not parse. */
function duration(text) {
  const m = /^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$/.exec(String(text || ''))
  if (!m) return null
  const unit = { ms: 1, s: 1000, m: 60000, h: 3600000 }[m[2] || 's']
  const ms = Number(m[1]) * unit
  return ms > 0 ? ms : null
}

/** This row's foreground shells that have run past the threshold, oldest first. */
function longShells(row, now) {
  if (!Array.isArray(row.shells)) return []
  return row.shells.filter(s => !missing(s.startedAt) && now - s.startedAt >= maxShellMs)
}

function oneLine(text, width) {
  const flat = String(text || '').replace(/\s+/g, ' ').trim()
  return flat.length > width ? flat.slice(0, width - 1) + '\u2026' : flat
}

/** Whitespace collapsed and entities undone, so a report compares equal however it travelled. */
function plain(text) {
  return String(text || '').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"')
    .replace(/&#39;|&apos;/g, "'").replace(/&amp;/g, '&').replace(/\s+/g, ' ').trim()
}

/** Did a peer message this session received carry this report? Its opening is enough. */
function received(messages, text) {
  const head = plain(text).slice(0, 80)
  if (head.length === 0) return false
  return (messages || []).some(m => m.includes(head))
}

/** Which warning a shell of this age is on: 0 below the line, 1 at it, 2 at 6x, 3 at 12x. */
function shellStep(age) {
  const n = Math.floor(age / maxShellMs)
  return n < 1 ? 0 : 1 + Math.floor(n / SHELL_REPEAT)
}

/**
 * What the coordinator has to act on and does not already know.
 *
 * Pure, so the test can drive it. The first call only seeds: a session that reloads, or a
 * coordinator that adopts a set mid-run, must not be woken for history.
 *
 * MEASURED 2026-11-11 on ears-acceptance-criteria: phases 1 and 2 finished, committed,
 * ticked todos.md and recorded `done` in the ledger -- and the coordinator sat idle until
 * the owner noticed and typed "apparently p1 and p2 are done". It had no SendMessage tool
 * to subscribe with, its Monitor watched HEAD and the tmux window count (a finished claude
 * idles, it does not exit), and nothing else could start its turn. This is that something.
 *
 * MEASURED 2026-11-13 on random-twin-yardstick, the opposite failure: 16 wakes in one
 * five-phase set, of which 14 told the coordinator nothing. Seven repeated a report the
 * phase's own message had already delivered; five said "finished" minutes before there was
 * a commit to act on; two repeated a long-shell line `swarm.py watch` had printed seconds
 * earlier. Each cost a coordinator turn. So the deck is now the BACKSTOP, not the bell:
 *
 *   - every condition is re-read from the present on each refresh, and wakes only once it
 *     has stayed true for its GRACE -- the time a better channel needs to get there first;
 *   - it is dropped the moment the coordinator provably knows: the report arrived as a
 *     message (inbox), it ran verify/reap/land since (ackAt), the window is reaped (closed),
 *     the ledger made it moot (recorded), or a running watch owns that line (watching);
 *   - nothing is submitted mid-turn, where it would only queue and go stale;
 *   - one wake per (phase, kind, occurrence), ever: `told` holds every key already said or
 *     ruled out.
 */
function changes(prev, view) {
  const now = view.now
  const shut = view.closed || new Set()
  const ledger = view.recorded || {}
  const next = { since: {}, worked: {}, told: Object.assign({}, prev ? prev.told : {}) }
  const events = []
  const settle = key => { next.told[key] = true }
  const first = key => (prev && prev.since && key in prev.since ? prev.since[key] : now)
  const offer = (key, grace, text) => {
    if (next.told[key]) return
    // Seeding: whatever is already true is history.
    if (!prev) return settle(key)
    const since = first(key)
    next.since[key] = since
    const age = now - since
    if (age < grace) return
    if (view.busy && age < grace + BUSY_MAX_MS) return
    settle(key)
    delete next.since[key]
    events.push(text(since))
  }
  const sentAt = {}
  // Phases whose latest report this session was handed as a message: it has been told.
  const heard = {}
  for (const report of view.latest) {
    sentAt[String(report.phase)] = report.at
    if (report.delivered !== false && received(view.inbox, report.text)) heard[String(report.phase)] = true
  }

  for (const row of view.rows) {
    const p = String(row.phase)
    const label = shown(row, now).label
    // The last time this phase was seen working names its current finish: working again
    // re-arms it without anyone having to remember to.
    const worked = label === 'working' ? now : (prev && prev.worked && p in prev.worked ? prev.worked[p] : 0)
    next.worked[p] = worked
    if (shut.has(p)) continue

    if (label === 'QUIET') {
      offer(p + '|quiet|' + row.updatedAt, 0,
        () => 'phase ' + p + ' has stopped heartbeating' + source(row, now))
    }
    // Its session is gone and the ledger never heard it finish: the window closed on
    // unfinished work. Said by the deck whether or not a watch is running.
    if (label === 'done' && !ledger[p]) {
      offer(p + '|ended|' + (row.session || '') + '|' + worked, GRACE.ended,
        () => 'phase ' + p + '\'s session has ended, and the ledger does not record it done, ' +
          'failed or blocked' + source(row, now))
    }
    // Its turn ended. That is not yet anything to act on: the commit, the ledger line and
    // the report follow. It is news only if they do not.
    const reported = !missing(sentAt[p]) && sentAt[p] >= worked
    if (label === 'finished' && !ledger[p] && !reported) {
      offer(p + '|finished|' + worked, GRACE.finished,
        since => 'phase ' + p + ' finished its turn ' + ago(now, since) + ' ago and nothing ' +
          'followed: no report, and the ledger does not record it done' + source(row, now))
    }
    for (const s of Array.isArray(row.shells) ? row.shells : []) {
      if (missing(s.startedAt)) continue
      const step = shellStep(now - s.startedAt)
      if (step < 1) continue
      const key = p + '|shell|' + s.startedAt + '|' + step
      // ONE SOURCE for a long shell. The watch's line is the better one -- it has the pid
      // and whether the process tree is moving -- so while a watch runs the deck is silent
      // and only the row and the band show it. With no watch, this is the only warning.
      if (view.watching) { settle(key); continue }
      offer(key, 0,
        () => 'phase ' + p + ' has had one shell running ' + ago(now, s.startedAt) +
          (s.agent ? ' (in a subagent)' : '') + ': ' + oneLine(s.command, 160))
    }
  }

  // The ledger says a phase ended. A running watch prints that as an ACT line the instant
  // it happens, and the phase's own report says it too; with no watch, no report received
  // and no verify since, nothing else will start a turn for it.
  for (const p of Object.keys(ledger)) {
    if (shut.has(p)) continue
    const rec = ledger[p]
    const key = p + '|recorded|' + rec.status + '|' + rec.commit
    if (next.told[key]) continue
    const at = missing(rec.at) ? first(key) : rec.at
    if (view.watching || heard[p] || (!missing(view.ackAt) && view.ackAt >= at)) { settle(key); continue }
    offer(key, GRACE.recorded,
      () => 'phase ' + p + ' is recorded ' + rec.status + (rec.commit ? ' at ' + rec.commit : '') +
        ' in the ledger, and this session has not verified since')
  }

  for (const report of view.latest) {
    const p = String(report.phase)
    if (shut.has(p) || missing(report.at)) continue
    const key = p + '|report|' + report.at
    if (next.told[key]) continue
    if (report.delivered === false) {
      // Nobody by that name, several by it, or the recipient gone: the store is the only
      // copy of what the phase said.
      offer(key, 0, () => 'phase ' + p + ' sent a report that was NOT delivered: ' + oneLine(report.text, 300))
      continue
    }
    // It reached this session as the phase's own message, or this session has read the
    // phase's finished state from git since it was sent: a second copy is a wasted turn.
    const verified = Boolean(ledger[p]) && !missing(view.ackAt) && view.ackAt >= report.at
    if (received(view.inbox, report.text) || verified) { settle(key); continue }
    offer(key, GRACE.report,
      () => 'phase ' + p + ' sent a report ' + ago(now, report.at) + ' ago that has not reached ' +
        'this session (held for approval, most likely): ' + oneLine(report.text, 300))
  }
  return { next: next, events: events }
}

/**
 * The row a status wake fired on, so a wrong one names its own source. Every false wake so
 * far had to be reconstructed from timestamps after the row had already changed back.
 */
function source(row, now) {
  return ' [row ' + (row.key || 'swarm/' + row.slug + '/phase/' + row.phase) +
    ': status ' + row.status + ', turns ' + (missing(row.turns) ? '--' : row.turns) +
    ', last tool ' + (row.lastTool || '--') +
    ', session ' + (row.session ? String(row.session).slice(0, 8) : '--') +
    ', updated ' + ago(now, row.updatedAt) + ' ago]'
}

/** The set's ledger when THIS session coordinates it, landed or not; else null. */
async function ownLedger($, slug) {
  try {
    const me = await $.session.id()
    const found = await discover($)
    if (!me || !found.root) return null
    const ledger = JSON.parse(await $.fs.read(found.root + '/.workflows/orchestration/' + slug + '/ledger.json'))
    return ledger.coordinator_session_id === me ? ledger : null
  } catch (err) {
    return null
  }
}

/**
 * What the person should hear about even while away: the set landed, or a phase failed.
 * Pure. Seeds on the first reading like `changes`, so a reload never re-announces.
 *
 * Raised by the mod, not asked of the model: the command's PushNotification instruction is a
 * prompt, and the night it matters is the night a prompt gets skipped.
 */
function milestones(prev, ledger) {
  const next = { landed: Boolean(ledger.landed), failed: {} }
  const lines = []
  const phases = Array.isArray(ledger.phases) ? ledger.phases : []
  for (const p of phases) {
    if (p.status === 'failed') {
      next.failed[p.n] = true
      if (prev && !prev.failed[p.n]) lines.push('phase ' + p.n + ' failed' + (p.note ? ': ' + oneLine(p.note, 120) : ''))
    }
  }
  if (prev && next.landed && !prev.landed) {
    const sha = String((ledger.landed && ledger.landed.commit) || '').slice(0, 7)
    const done = phases.filter(p => p.status === 'done').length
    lines.push('landed: ' + done + '/' + phases.length + ' phases' + (sha ? ', main @ ' + sha : ''))
  }
  return { next: next, lines: lines }
}

/**
 * Start a coordinator turn for what changed. $.prompt.submit queues until the session is
 * idle, so a busy coordinator reads it when it next stops rather than being interrupted.
 */
async function wake($, slug, events) {
  if (events.length === 0) return
  const text = [
    'swarm-deck: set ' + slug + ' changed while you were not looking.',
    ...events.map(x => '- ' + x),
    '',
    'Act on it now, from git rather than from this message: `python3 ~/.claude/skills/swarm/swarm.py ' +
      'verify --slug ' + slug + ' --apply`, read each new commit\'s file list, reap, and spawn ' +
      'whatever is runnable. For a long shell, read the pane (`tmux capture-pane -p -t <window>`) ' +
      'before deciding it is stuck; kill and respawn only a loop.',
  ].join('\n')
  try {
    await $.prompt.submit({ text: text })
  } catch (err) {
    // The band still shows it; a wake that cannot be delivered is not a crash.
  }
}

/** The pane's tree. Box and Text only: it has to draw the same in tmux, Desktop and VS Code. */
async function draw($, e) {
  const el = $.ui.resolve(e)
  const Box = el.Box
  const Text = el.Text
  const now = await $.clock.now()
  const children = []

  children.push(Text({ dimColor: true, children: ['set ' + (fleetSlug || '--')] }))

  if (fleet.length === 0) {
    children.push(Text({ children: ['No phase has reported yet.'] }))
    children.push(Text({ dimColor: true, children: ['Rows appear as sessions start.'] }))
  }

  // One column wide enough for the longest name: a TaskID is longer than `p12`.
  const nameWidth = fleet.reduce((n, row) => Math.max(n, tag(row).length), 4)
  let proposals = 0
  let stopped = 0
  let looks = 0
  for (const row of fleet) {
    // A row with no timestamp at all is QUIET too. "I cannot tell when this last
    // reported" is not evidence that it is healthy, and on a deck built to spot
    // sessions that went quiet, the unknown case must fall on the safe side.
    const view = shown(row, now)
    if (view.needs === 'proposal') proposals += 1
    else if (view.needs === 'waiting') stopped += 1
    else if (view.needs) looks += 1
    children.push(Box({
      flexDirection: 'row',
      columnGap: 2,
      children: [
        Text({ children: [tag(row).padEnd(nameWidth)] }),
        Text({ color: view.color, dimColor: view.dim === true,
               children: [view.label.padEnd(10)] }),
        Text({ dimColor: true, children: [bar(row.contextPct)] }),
        Text({ dimColor: true, children: [String(row.lastTool || '--').padEnd(10)] }),
        Text({ dimColor: true, children: [view.needs || view.resting ? ago(now, row.waitingSince) : ago(now, row.updatedAt)] }),
      ].concat(jump($, el, row, view)),
    }))
    // Every running shell, so a long one is visible before it crosses the line, and the
    // ones past it in yellow. Width-capped: a command is one line on the deck.
    const width = Math.max(20, ((e.props && e.props.bodyColumns) || 60) - 12)
    for (const s of Array.isArray(row.shells) ? row.shells : []) {
      const long = !missing(s.startedAt) && now - s.startedAt >= maxShellMs
      children.push(Text({
        color: long ? 'yellow' : undefined,
        dimColor: !long,
        children: ['     sh ' + ago(now, s.startedAt).padEnd(5) + ' ' + oneLine(s.command, width)],
      }))
    }
  }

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

  if (looks > 0) {
    children.push(Text({ children: [' '] }))
    children.push(Text({ color: 'yellow', children: [looks + ' to look at'] }))
    children.push(Text({ dimColor: true,
      children: ['FAILED said so itself; STOPPED went idle without reporting. Its own window says why.'] }))
  }

  if (leaseLines.length > 0) {
    children.push(Text({ children: [' '] }))
    children.push(Text({ children: ['Shared resources'] }))
    for (const line of leaseLines) children.push(Text({ dimColor: true, children: [line] }))
  }

  const decided = fleet.reduce((n, row) => n + (row.decided || 0), 0)
  if (decided > 0) {
    children.push(Text({ children: [' '] }))
    children.push(Text({ children: ['Decided without asking: ' + decided] }))
    children.push(Text({ dimColor: true, children: ['Review before the set lands.'] }))
  }

  if (reports.length > 0) {
    children.push(Text({ children: [' '] }))
    children.push(Text({ children: ['Latest report'] }))
    // The width the pane actually has, so a long report wraps instead of being clipped.
    const width = Math.max(20, (e.props && e.props.bodyColumns) || 60)
    for (const report of reports) {
      children.push(Box({
        flexDirection: 'row',
        columnGap: 1,
        children: [
          Text({ dimColor: true, children: [
            tag(fleet.find(r => String(r.phase) === String(report.phase)) || report)] }),
          Text({ wrap: 'wrap', dimColor: !report.delivered,
                 color: report.delivered ? undefined : 'yellow',
                 children: [String(report.text || '').slice(0, width * 3).replace(/\s+/g, ' ')] }),
        ],
      }))
      if (!report.delivered) {
        children.push(Text({ color: 'yellow', children: ['  reached nobody -- read it here'] }))
      }
    }
  }

  return Box({ flexDirection: 'column', children: children })
}

/** `phase 2, 4` for phases, as the band has always said it; a member by its id. */
function names(rows) {
  const phases = rows.filter(r => !isMember(r.kind)).map(r => r.phase)
  const ids = rows.filter(r => isMember(r.kind)).map(r => String(r.phase))
  return (phases.length > 0 ? ['phase ' + phases.join(', ')] : []).concat(ids).join(', ')
}

/** A row's name on the deck: `p4` for a phase, a member's id as it is written. */
function tag(row) {
  return isMember(row.kind) ? String(row.phase) : 'p' + String(row.phase)
}

/**
 * The control that takes tmux to a row's session, as a one-element list (or none).
 *
 * Only where the surface has a Button: the deck must still draw where it does not. A row
 * needs a pane to switch to or a session id to resume (goTo says which happens). A row
 * that is done, stale or QUIET has no button, as before -- except a member that can
 * be resumed: it is a conversation a person comes back to, and a brainstorm whose window
 * was closed is exactly the one `go` has to reopen.
 */
function jump($, el, row, view) {
  if (typeof el.Button !== 'function') return []
  if (!isPaneId(row.pane) && !isSessionId(row.session)) return []
  const ended = view.label === 'done' || view.label === 'stale' || view.label === 'QUIET'
  if (ended && !(isMember(row.kind) && isSessionId(row.session))) return []
  const name = tag(row)
  return [el.Button({
    key: 'go:' + row.phase,
    plain: true,
    onPress: async () => {
      try {
        await $.ui.toast(await goTo($, row))
      } catch (err) {
        try {
          await $.ui.toast('Could not switch to ' + name + ': tmux did not run')
        } catch (err2) {
          // Nothing to say it with.
        }
      }
    },
    children: ['go'],
  })]
}

/**
 * What, if anything, needs a person right now. Null means draw nothing.
 *
 * A band that is always lit is noise, and noise is how the one night it matters gets
 * scrolled past. So this reports only the two states a human has to act on, and the
 * quiet set -- the overwhelmingly common case -- renders no band at all.
 */
function alarm(now) {
  const quiet = []
  const lost = []
  for (const row of fleet) {
    const view = shown(row, now)
    if (view.alarm) quiet.push(row)
    // An undelivered report from a run that is over is history, not an action. Gate it
    // on the same recency, or a finished set lights the band for good.
    if (row.undelivered > 0 && view.label !== 'done' && view.label !== 'stale') lost.push(row)
  }
  if (lost.length > 0) {
    return names(lost) +
      ': a report reached nobody -- check the coordinator name in the ledger'
  }
  const shelled = quiet.filter(r => shown(r, now).label === 'SHELL')
  const silent = quiet.filter(r => shown(r, now).label !== 'SHELL')
  if (silent.length > 0) {
    const worst = silent.map(r => ago(now, r.updatedAt)).join(', ')
    return names(silent) + ' has gone quiet (' + worst + ')'
  }
  // A gated member waiting on a person. Not its own row: the session that is waiting does
  // not need a band telling it so, but its siblings and its launcher do.
  const ready = fleet.filter(r => r.session !== me && shown(r, now).needs === 'proposal')
  if (ready.length > 0) {
    return ready.map(r => r.phase).join(', ') + ': ' + (ready.length > 1 ? 'proposals' : 'a proposal') +
      ' waiting for your go (' + ready.map(r => ago(now, r.waitingSince)).join(', ') + ')'
  }
  const stopped = fleet.filter(r => r.session !== me && shown(r, now).needs === 'waiting')
  if (stopped.length > 0) {
    return stopped.map(r => r.phase).join(', ') + ' stopped without a proposal and ' +
      (stopped.length > 1 ? 'are' : 'is') + ' waiting for you (' +
      stopped.map(r => ago(now, r.waitingSince)).join(', ') + ')'
  }
  const looks = fleet.filter(r => r.session !== me && ['failed', 'stopped'].includes(shown(r, now).needs))
  if (looks.length > 0) {
    return looks.map(r => who(r) + SAID[shown(r, now).needs] + ' (' + ago(now, r.waitingSince) + ')').join(', ')
  }
  if (shelled.length > 0) {
    const r = shelled[0]
    const s = longShells(r, now)[0]
    return who(r) + ': a shell has run ' + ago(now, s.startedAt) + ' -- ' + oneLine(s.command, 60)
  }
  return null
}

// --------------------------------------------------------- the plan set, resolved

/**
 * Attach the plan set's files to /analyze-orchestrator and /implement, resolved by
 * plan_graph.py, so neither session ever locates a phase plan by hand.
 *
 * MEASURED 2026-11-05 on seer-adversarial: a coordinator checked for its phase plans with
 * `ls .workflows/plan/<slug>/ .workflows/analyze/ | head`. The one `head` over two
 * listings cut off phase-7.md -- committed, 35 KB -- and the coordinator concluded the
 * plan was missing and went looking with a filesystem-wide `find`. The command's Step 1
 * was then patched to say "decide it with plan_graph.py, never a listing". That is
 * advice. This makes the answer arrive with the prompt instead, so there is nothing left
 * to look for.
 *
 * plan_graph.py stays the ONE reader of the index format, the same rule this mod keeps for
 * identity: the hook parses only the command line and plan_graph's JSON. A second parser
 * of the Plan column here would be a second resolver to disagree with the gate.
 *
 * It fails OPEN, the opposite of the guards and deliberately: this is help, not a gate. A
 * hook that cannot resolve the set leaves the prompt exactly as typed, and the command
 * falls back to running plan_graph.py itself, as it always has. It never drops.
 *
 * Any session, not only a SWARM_* phase: the coordinator is not a phase, and /implement
 * also runs standalone.
 */
const PLANNED = ['analyze-orchestrator', 'implement']

/** Split a command line on whitespace, keeping a quoted path whole. */
function words(args) {
  const out = []
  const re = /"([^"]*)"|'([^']*)'|(\S+)/g
  let m
  while ((m = re.exec(String(args || ''))) !== null) out.push(m[1] ?? m[2] ?? m[3])
  return out
}

/**
 * What the command line asks for: { index } or { resume, slug }, plus a phase for
 * /implement --phase N. Null for anything else -- a --status, a typo, no flag at all --
 * which the hook answers by passing the prompt through untouched.
 */
function planArgs(name, args) {
  const w = words(args)
  const out = {}
  for (let i = 0; i < w.length; i++) {
    if (w[i] === '-f' && w[i + 1] && !w[i + 1].startsWith('-')) out.index = w[++i]
    else if (w[i] === '--phase' && /^\d+$/.test(w[i + 1] || '')) out.phase = Number(w[++i])
    else if (w[i] === '--resume' && name === 'analyze-orchestrator') {
      out.resume = true
      if (w[i + 1] && !w[i + 1].startsWith('-')) out.slug = w[++i]
    }
  }
  if (out.index === undefined && !out.resume) return null
  return out
}

function joinPath(base, path) {
  if (path.startsWith('/')) return path
  return base.replace(/\/+$/, '') + '/' + path.replace(/^\.\//, '')
}

/** `~/x` -> `$HOME/x`. /analyze writes tildes into indexes and ledgers. */
function expand(path, home) {
  if (home && (path === '~' || path.startsWith('~/'))) return home + path.slice(1)
  return path
}

/**
 * The plan index a `--resume [slug]` means, or null.
 *
 * The ledger is read for its `plan` field only -- JSON, not the index format -- and the
 * fallback is the durable copy beside it, the same order `swarm.py spawn_plan` takes. A
 * bare --resume is answered only when exactly one set is unlanded; with several the
 * command's own rule picks, and a hook guessing differently would be worse than silence.
 */
async function resumeIndex($, slug, home) {
  const common = await $.process.run(
    ['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], { timeoutMs: 5000 })
  if (common.exitCode !== 0) return null
  // The parent of the common .git is the main checkout, where the ledger lives -- also
  // from inside a linked worktree.
  const main = common.stdout.trim().replace(/\/\.git\/?$/, '')
  const orch = main + '/.workflows/orchestration'
  if (!slug) {
    const live = []
    for (const entry of await $.fs.list(orch)) {
      if (entry.kind !== 'dir') continue
      const ledger = await readLedger($, orch + '/' + entry.name)
      if (ledger && !ledger.landed) live.push(entry.name)
    }
    if (live.length !== 1) return null
    slug = live[0]
  }
  const ledger = await readLedger($, orch + '/' + slug)
  const recorded = ledger && typeof ledger.plan === 'string' ? expand(ledger.plan, home) : null
  if (recorded && (await $.fs.exists(recorded))) return recorded
  const durable = orch + '/' + slug + '/PLAN.md'
  return (await $.fs.exists(durable)) ? durable : null
}

async function readLedger($, dir) {
  try {
    return JSON.parse(await $.fs.read(dir + '/ledger.json'))
  } catch (err) {
    return null
  }
}

/**
 * plan_graph.py's --json for one index, or null. Exit 1 (a plan missing) and 2 (a
 * collision) are answers, not failures, so the exit code is not checked -- the JSON is.
 */
async function planGraph($, index, home) {
  const script = home + '/.claude/skills/swarm/plan_graph.py'
  const run = await $.process.run(['python3', script, '--json', index], { timeoutMs: 15000 })
  const graph = JSON.parse(run.stdout)
  if (!graph || graph.error || !Array.isArray(graph.phases)) return null
  // A deployed plan_graph.py from before plan_path existed: say nothing rather than
  // half of it.
  if (graph.phases.some(p => p.plan_path === undefined)) return null
  return graph
}

/**
 * One line per phase: where its plan is, or where it was looked for.
 *
 * The durable copy (`orchestration/<slug>/PLAN.md`) keeps the worktree's Plan cells, which
 * resolve against the main checkout and usually find nothing there. Step 2 of the
 * orchestrator copies every phase plan beside it as phase-N.md, verbatim, so a phase the
 * gate could not find is looked for there before it is called missing.
 */
async function phaseLines($, graph, index) {
  const durableDir = /\/\.workflows\/orchestration\/[^/]+\/PLAN\.md$/.test(index)
    ? index.slice(0, -'/PLAN.md'.length) : null
  const tried = new Map((graph.missing_plans || []).map(m => [m.phase, m]))
  const lines = []
  for (const p of graph.phases) {
    if (p.plan_path) {
      lines.push({ n: p.n, ok: true, path: p.plan_path, bytes: p.plan_bytes })
      continue
    }
    if (durableDir) {
      const copy = durableDir + '/phase-' + p.n + '.md'
      const stat = await $.fs.stat(copy).catch(() => null)
      if (stat && stat.kind === 'file') {
        lines.push({ n: p.n, ok: true, path: copy, bytes: stat.size, copy: true })
        continue
      }
    }
    const miss = tried.get(p.n) || {}
    lines.push({ n: p.n, ok: false, cell: miss.plan || p.plan || '(none)', tried: miss.tried || null })
  }
  return lines
}

function planBlock(name, index, graph, lines, phase) {
  const shown = phase === undefined ? lines : lines.filter(l => l.n === phase)
  const out = [
    'swarm-deck: the plan set for /' + name + ', resolved by plan_graph.py before this turn.',
    'index: ' + index,
    'resolved against root: ' + graph.root,
  ]
  for (const l of shown) {
    out.push(l.ok
      ? 'phase ' + l.n + ': ' + l.path + ' (' + l.bytes + ' bytes)' +
        (l.copy ? ' -- the durable copy beside the index' : '')
      : 'phase ' + l.n + ': MISSING -- Plan cell `' + l.cell + '`, tried ' + (l.tried || '(no path)'))
  }
  const missing = shown.filter(l => !l.ok)
  if (missing.length === 0) {
    out.push(phase === undefined
      ? 'All ' + shown.length + ' phase plans are present; do not re-list or search for them.'
      : 'Phase ' + phase + "'s plan is present at the path above; do not re-list or search for it.")
  } else {
    out.push(missing.length + ' of ' + shown.length + ' phase plan' + (shown.length === 1 ? ' is' : 's are') +
      ' missing: ' + missing.map(l => 'phase ' + l.n).join(', ') + '. This is the gate\'s answer;' +
      ' report these lines and the resolved-against-root line exactly, and do not search for the files.')
  }
  return out.join('\n')
}

/** The prompt.submit hook. Every path that is not a clean answer is `next(e)` unchanged. */
async function attachPlan($, e, next) {
  const cmd = e.command
  if (!cmd || !PLANNED.includes(cmd.name)) return next(e)
  const want = planArgs(cmd.name, cmd.args)
  if (want === null) return next(e)
  const home = await $.env.get('HOME')
  if (!home) return next(e)
  let index = null
  if (want.index !== undefined) {
    index = joinPath(await $.session.cwd(), expand(want.index, home))
    if (!(await $.fs.exists(index))) return next(e)
  } else {
    index = await resumeIndex($, want.slug, home)
    if (index === null) return next(e)
  }
  const graph = await planGraph($, index, home)
  if (graph === null) return next(e)
  const phase = cmd.name === 'implement' ? want.phase : undefined
  if (phase !== undefined && !graph.phases.some(p => p.n === phase)) return next(e)
  const lines = await phaseLines($, graph, index)
  const block = planBlock(cmd.name, index, graph, lines, phase)
  return next({ ...e, context: [...(e.context ?? []), block] })
}

/**
 * Quota economy: at or over the weekly threshold, independent verification is cut to the
 * minimum. MEASURED: the owner hit 96% of a small company-paid weekly quota mid-swarm.
 *
 * Returns { pct, resetsAt, threshold } at or over the threshold, null otherwise. Null is
 * also every error and every empty reading (rateLimits is empty off a subscription):
 * this is a cost saver, never a gate, so it fails OPEN to normal mode.
 */
const QUOTA_PCT = 85
// Opus and Fable: the models economy mode takes off every spawn and the main session.
const HEAVY = /opus|fable/i
// Relative to $.env HOME. swarm.py reads the same file to pick a model for spawn/launch.
const QUOTA_FILE_REL = '/.claude/swarm-deck/quota.json'
// The latest reading, kept for the band: a ui.render hook must not await anything.
let quotaNow = null

/**
 * The weekly window, the threshold and this session's model. Null on any error, which is
 * the fail-OPEN answer. Off a subscription there is no seven_day window: a reading with
 * economy false, not an error.
 */
async function reading($) {
  try {
    const raw = await $.env.get('CLAUDE_QUOTA_ECONOMY_PCT')
    const n = Number(raw)
    const threshold = raw && Number.isFinite(n) && n > 0 ? n : QUOTA_PCT
    const usage = await $.session.usage()
    const week = (usage.rateLimits || []).find(r => r.kind === 'seven_day')
    const has = !!week && typeof week.percentUsed === 'number'
    let model = null
    try {
      const m = await $.session.model()
      model = typeof m === 'string' ? m : null
    } catch {
      model = null
    }
    return {
      economy: has && week.percentUsed >= threshold,
      pct: has ? Math.round(week.percentUsed) : null,
      resetsAt: week ? week.resetsAt : null,
      threshold,
      model,
    }
  } catch {
    return null
  }
}

/** Returns { pct, resetsAt, threshold, model } at or over the threshold, null otherwise. */
async function quota($) {
  const r = await reading($)
  return r && r.economy ? r : null
}

/**
 * Refresh the band's reading and write it for swarm.py. Runs on a 15s clock and on every
 * prompt.submit. It writes economy false too, so the file says "normal" and not merely
 * "nothing known"; an error writes nothing and the last file ages out. Never throws.
 */
async function refreshQuota($) {
  const r = await reading($)
  if (r === null) return
  quotaNow = r
  try {
    const home = await $.env.get('HOME')
    if (!home) return
    await $.fs.write(home + QUOTA_FILE_REL, JSON.stringify({
      seven_day: r.pct,
      threshold: r.threshold,
      economy: r.economy,
      resetsAt: r.resetsAt,
      at: await $.clock.now(),
    }, null, 2) + '\n')
  } catch (err) {
    // swarm.py sees an old file, and an old file means the normal rules.
  }
}

/** The band line for an economy session that runs on Opus or Fable, or null. */
function modelBand() {
  if (!quotaNow || !quotaNow.economy || !quotaNow.model || !HEAVY.test(quotaNow.model)) return null
  return 'this session runs ' + quotaNow.model + '; economy mode requires sonnet/haiku -- ' +
    'switch with /model sonnet'
}

function quotaLine(q) {
  const line = 'swarm-deck: Weekly quota ' + q.pct + '% used (resets ' + (q.resetsAt || 'unknown') +
    ') -- ECONOMY MODE: no independent verifier agent (record `self-verified (quota economy, ' +
    q.pct + '%)`); each phase\'s own Proof runs once on the cheapest journeys that cover its ' +
    'exit criteria, skipping paid/live journeys (record `inconclusive (quota economy)`); ' +
    'dispatch no extra review or research agents.'
  const heavy = q.model && HEAVY.test(q.model)
    ? ' This session runs ' + q.model + '; economy mode requires sonnet/haiku -- switch with /model sonnet.'
    : ''
  return line + heavy
}

/** The prompt.submit hook: the plan block (if any), then the quota line (if over). */
async function promptContext($, e, next) {
  // A peer's message, as a turn of its own or delivered into a running one. Kept so a
  // report this session has already been handed is not handed to it again.
  const from = e.origin && e.origin.kind
  if (from === 'peer' || from === 'peer-send-message') inbox = inbox.concat([plain(e.text)]).slice(-40)
  const planned = await attachPlan($, e, x => x)
  await refreshQuota($)
  const commanded = ['analyze-orchestrator', 'implement', 'do', 'analyze'].includes(e.command?.name)
  const q = commanded && quotaNow && quotaNow.economy ? quotaNow : null
  if (q === null) return next(planned)
  return next({ ...planned, context: [...(planned.context ?? []), quotaLine(q)] })
}

/**
 * Economy mode for every subagent: no Opus or Fable. A spawn that names none, or names
 * one of them, is set to Sonnet; an explicit haiku or sonnet is kept. Agent definitions
 * here default to opus in their frontmatter, which the hook cannot see, so an unnamed
 * spawn is always Sonnet. A fork inherits its parent's model and ignores `model`, so it
 * is refused instead. Fails OPEN: a cost saver, never a gate on work.
 */
async function modelGuard($, e, next) {
  const q = await quota($)
  if (q === null) return next(e)
  if (e.fork) {
    if (!HEAVY.test(e.parentModel || '')) return next(e)
    await $.ui.log('refused fork -- economy mode, parent ' + e.parentModel)
    return {
      deny: 'economy mode: a fork inherits ' + e.parentModel +
        '; dispatch a named subagent with model sonnet instead',
    }
  }
  const asked = e.model
  if (asked === undefined || asked === null || asked === '' || asked === 'inherit' || HEAVY.test(asked)) {
    return next({ ...e, model: 'sonnet' })
  }
  return next(e)
}

/** Refuse a `verifier` spawn in economy mode. Mechanical, but fails OPEN. */
async function verifierGuard($, e, next) {
  const q = await quota($)
  if (q === null) return next(e)
  await $.ui.log('refused verifier spawn -- weekly quota ' + q.pct + '% (economy mode)')
  return {
    deny: [
      'The verifier agent is refused: weekly quota is ' + q.pct + '% used (economy mode, ' +
        'threshold ' + q.threshold + '%).',
      '',
      'Do not dispatch an independent verifier. Record "self-verified (quota economy, ' +
        q.pct + '%)" in the ledger or report, and land on the phase\'s own Proof run once on',
      'the cheapest journeys that cover its exit criteria. Paid or live journeys are',
      'recorded as "inconclusive (quota economy)", not run.',
    ].join('\n'),
  }
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    let slug = await $.env.get('SWARM_SLUG')
    let phase = await $.env.get('SWARM_PHASE')
    let kind = await $.env.get('SWARM_KIND')
    headless = e.isInteractive === false
    // No id: ownership cannot be told apart, so this session writes as it always did.
    await ownId($)
    try {
      const ms = duration(await $.env.get('MAX_SHELL_SCRIPT_DURATION'))
      if (ms !== null) maxShellMs = ms
    } catch (err) {
      // The default stands.
    }
    try {
      const repo = await $.session.repo()
      if (repo && repo.root) roots = [repo.root]
    } catch (err) {
      // No repo: guard 3 still refuses the root, home and parent deletes.
    }
    if (!slug && !phase && !headless) {
      try {
        const found = workerNamed(await ownName($), await $.env.get('CC_PARENT_SESSION'))
        if (found !== null) {
          slug = found.slug
          phase = found.phase
          kind = WORKER
        }
      } catch (err) {
        // Not on a deck, as before.
      }
    }
    // Both or neither: a half-set identity means something upstream changed shape, and
    // guessing at it would arm the guard in a session that is not a phase.
    if (slug && phase) {
      // ORDER IS LOAD-BEARING. The guard arms the instant this assignment lands; the
      // heartbeat is started after it. A hook that throws partway is skipped, so if
      // starting the timer fails, this session still cannot ask -- it just goes dark on
      // the deck. The reverse order would trade the invariant for the dashboard.
      // Anything but a known kind is a phase: an unknown word must never turn a
      // phase's rows into states that ask for a person.
      if (!isMember(kind)) kind = 'phase'
      swarm = { slug: slug, phase: phase, coordinator: await $.env.get('SWARM_COORDINATOR'), kind: kind }
      try {
        parent = (await $.env.get('CC_PARENT_SESSION')) || null
        const tmuxPane = await $.env.get('TMUX_PANE')
        pane = isPaneId(tmuxPane) ? tmuxPane : null
      } catch (err) {
        // No parent and no pane: the row still reports, it just cannot be jumped to.
      }
      // Where and how to reopen this session if its window is closed. Each one is only a
      // hint the deck validates again before using it, so a failure here costs a resume
      // its convenience, never the session its guards.
      cwd = isPath(e.cwd) ? e.cwd : null
      try {
        const repo = await $.session.repo()
        root = repo && isPath(repo.root) ? repo.root : null
      } catch (err) {
        // No repo: a missing cwd falls back to $HOME.
      }
      mode = await ownMode($)
      // A resumed session is the SAME session (same id) with a fresh module: without this
      // a brainstorm closed as won't-fix and reopened from the deck would forget it said so
      // and read `waiting` -- a notification about work that is over.
      if (isMember(kind)) {
        try {
          const old = await $.store.get(rowKey())
          if (old && me && old.session === me && GATES[kind].includes(old.gate)) gate = old.gate
        } catch (err) {
          // It starts over, as a new one would.
        }
      }
      // Reloaded or resumed between turns: a worker that has already talked is at rest, and
      // `starting` would hide that it is finished, or that it stopped.
      if (kind === WORKER && !headless && (await hasTalked($))) await settleMember($)
      // Tell the launcher which set to watch (see launched). Not from a headless child that
      // merely inherited this identity, for the reason ownsRow gives.
      if (isMember(kind) && parent && !headless) {
        try {
          await $.store.set(launcherKey(parent), { slug: slug, at: await $.clock.now() })
        } catch (err) {
          // The launcher can still name the set: /fleet <slug>.
        }
      }
      // Outside any turn, so a coordinator watching ten phases spends no tokens to do
      // it. 15s is well under the pane's own redraw budget and far above the cost of a
      // single $.store.set.
      $.clock.every(15000, async () => {
        // A backgrounded agent that ends while nothing re-invokes the session fires no hook
        // here, so the heartbeat is what notices it. Only from `background`: a turn.start
        // moves the row to `working`, so this never overrides a turn that has begun.
        if (member() && phaseState === 'background') await settleMember($)
        await publish($)
      })
      await publish($)
    }
    // The deck reads whichever set this session belongs to. A session that is not a
    // phase -- a coordinator, most often -- discovers the set instead, and keeps
    // re-discovering it: the set it is about to coordinate may not exist yet.
    if (slug) {
      fleetSlug = slug
      pinned = true
    } else {
      await rediscover($)
    }
    // SHIPPED BUG, slice 4: this timer lived inside the `slug && phase` branch, so a
    // coordinator that ran /fleet got one snapshot and a deck that never updated again.
    // The refresh belongs to the deck, not to being a phase -- and a dashboard that
    // silently stops updating is worse than no dashboard, because it still looks right.
    //
    // Started in any repo that has ever run a set, not only when one was adopted: a
    // coordinator usually starts BEFORE its set exists, and a timer gated on adoption
    // would never start for it.
    if (fleetSlug !== null || (await discover($)).names.length > 0 || (await launched($)) !== null) {
      // Store reads outside any turn cost no tokens, which is what makes an always-on
      // watch affordable, and what lets the band light in a session nobody opened the
      // deck in.
      startDeckTimer($)
      await refresh($)
    }
    // Every session, not only a phase or a deck: the quota file is for whichever session
    // runs `swarm.py launch`. A reading costs no tokens, so 15s is as cheap as a heartbeat.
    try {
      $.clock.every(15000, async () => {
        await refreshQuota($)
      })
    } catch (err) {
      // No timer: the prompt.submit refresh still keeps the file and the band current.
    }
    await refreshQuota($)
    // Registered last in this hook: $.command.register throws on a taken name, and a
    // hook that throws is skipped -- which would take the heartbeat down with it.
    try {
      await $.command.register({
        name: 'fleet',
        description: 'Show every session of the running set: phases, brainstorms, token-maxxing workers',
        argumentHint: '[slug]',
        // Runs WHILE Claude is working. A deck you can only open between turns is a deck
        // you cannot open at the moment you need it.
        immediate: true,
      })
    } catch (err) {
      // Someone else owns /fleet in this session; the guard and heartbeat are unaffected.
    }
    return next(e)
  })

  on('command.run', { command: 'fleet' }, async ($, e) => {
    if (e.args && e.args.trim()) {
      fleetSlug = e.args.trim()
      pinned = true
      fleet = []
      reports = []
    } else if (!pinned) {
      // Never trust an earlier guess: the set this session coordinates may have been
      // created since, and an older one may have landed.
      const choice = await pick($)
      if (choice.slug) {
        if (choice.slug !== fleetSlug) {
          fleet = []
          reports = []
        }
        fleetSlug = choice.slug
      } else {
        fleetSlug = null
        fleet = []
        reports = []
        if (choice.sets.length === 0) {
          return { text: 'no orchestrated set in this repo. Try /fleet <slug>.' }
        }
        // Several: name them rather than pick one. A deck confidently showing the wrong
        // run is worse than one that asks.
        return { text: 'several sets here. Pick one:\n  /fleet ' + choice.sets.join('\n  /fleet ') }
      }
    }
    await refresh($)
    // A session that named a set after startup has no timer yet.
    startDeckTimer($)
    await $.ui.open({ id: 'fleet', title: 'swarm ' + fleetSlug, focus: true, closeOnEscape: true })
    return {}
  })

  on('ui.render', { component: 'Pane' }, async ($, e, next) => {
    // Every other pane on screen belongs to someone else, built-in /diff included.
    if (e.requestId !== 'fleet') return next(e)
    return draw($, e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    // The swarm alarms keep priority: a quiet phase is more urgent than the model line.
    const text = alarm(await $.clock.now()) ?? modelBand()
    // Nothing wrong: hand the band back untouched so Claude Code draws its own.
    if (text === null) return next(e)
    const el = $.ui.resolve(e)
    return el.Box({
      flexDirection: 'row',
      columnGap: 1,
      children: [
        el.Text({ color: 'yellow', children: ['swarm'] }),
        el.Text({ children: [text] }),
      ],
    })
  })

  on('tool.call', { tool: 'AskUserQuestion' }, guard).catch(failClosed)

  on('tool.call', { tool: 'Bash' }, shellGuard).catch(shellFailClosed)

  // Fails to the engine's own verdict: a broken hook leaves the dialog, which is the
  // behaviour before this guard existed -- never an allow nobody decided.
  on('tool.check', autoAnswer).catch(async ($, e, next) => next(e))

  // Fails OPEN: a resolver that throws or times out hands the prompt on as typed, and the
  // command runs plan_graph.py itself. Help must never be able to stop a prompt.
  on('prompt.submit', promptContext).catch(async ($, e, next) => next(e))

  // Fails OPEN: a cost saver, not a safety guard. An error lets the spawn through.
  on('agent.spawn', { subagentType: 'verifier' }, verifierGuard).catch(async ($, e, next) => next(e))

  // Every subagent, no matcher. Registered after the verifier refusal: both run in economy
  // mode, and the refusal is a deny, which ends the chain whichever runs first.
  on('agent.spawn', modelGuard).catch(async ($, e, next) => next(e))

  on('session.send', async ($, e, next) => {
    // Observe only: a mod that refuses its own session's messages would be doing the
    // thing it exists to prevent, one layer down.
    const result = await next(e)
    await mirror($, e, result)
    return result
  }).catch(async ($, e, next) => next(e))

  // Every other tool call, only to name what this phase is doing right now. No matcher,
  // so it must be the only unmatched tool.call registration in the module.
  //
  // This one fails OPEN, which is the exact opposite of the guard above and deliberate:
  // the guard's failure would stall the night, while this hook's failure would at worst
  // leave a stale tool name on a dashboard. Telemetry must never be able to refuse work.
  on('tool.call', watch).catch(async ($, e, next) => next(e))

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) inTurn = true
    if (swarm !== null) {
      turns += 1
      // `finalizing` is sticky: completion-handler's own turns must not drag the phase
      // back to `working`, or the endgame flickers and the deck stops meaning anything.
      // A member has no sticky endgame: whatever it was waiting for, a turn means it
      // is working again. Its `gate` is what remembers where it stands.
      if (member() || (phaseState !== 'finalizing' && phaseState !== 'finished')) phaseState = 'working'
      await publish($)
    }
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) inTurn = false
    // A subagent finishing is not the phase finishing, and reporting it as idle makes a
    // busy session look parked -- which is the one misreading that matters on a deck
    // built to spot sessions that have gone quiet.
    if (swarm !== null && e.agentId === undefined) {
      // The main loop's turn that ran completion-handler is over: the phase has handed
      // off and is only idling now. `finished`, not `idle`, is what lets a coordinator's
      // deck tell "done, act on me" from "between turns".
      if (member()) {
        // Its main loop stopped. A gated member is then waiting on a person -- that is its
        // whole meaning, and the reason no model has to remember to say so -- and a worker is
        // idle, unless an agent of its own still runs, which settleMember reads as `background`.
        await settleMember($)
      } else if (phaseState === 'finalizing') phaseState = 'finished'
      else if (phaseState !== 'finished') phaseState = 'idle'
      await publish($)
    }
    return next(e)
  })

  // The endgame has a name in this repo: /do and /implement both hand off to
  // completion-handler when the code is written. A phase that has spawned it is not
  // going to start anything new, which is exactly what you want to know when deciding
  // whether a wave is nearly through.
  on('agent.spawn', { subagentType: 'completion-handler' }, async ($, e, next) => {
    // Not a member: its endgame is its own `gate` word, and `finalizing` is sticky
    // in a way that would hide every wait that follows.
    if (swarm !== null && !member()) {
      phaseState = 'finalizing'
      await publish($)
    }
    return next(e)
  })

  on('session.end', async ($, e, next) => {
    // /clear and /resume END A CONVERSATION, not a session: the process goes on. Marking
    // those `done` would retire a phase that is still working, and the deck would stop
    // watching the session most likely to need it.
    if (swarm !== null && e.reason !== 'clear' && e.reason !== 'resume') {
      await finish($)
    }
    return next(e)
  })
}
