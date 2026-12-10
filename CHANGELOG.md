# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **swarm-deck `go` reopens a closed session**: when a deck row's tmux pane is gone, `go` opens
  a new window and runs `claude --resume <session id>` there (in its directory, else the main
  checkout, with its `SWARM_*` identity and its launch permission mode), then switches to it.
  It never resumes a session Claude Code's registry says still runs -- it goes to that pane, or
  refuses outside tmux. Rows now publish `cwd`, `root` and `mode`; a resumed gated member keeps
  its gate. A closed or finished brainstorm row keeps its `go` button

## [4.3.0] - 2026-11-12

One owner per rule. An audit of the swarm workflow found the same rule copied into two to six
files and drifting apart, and one real bug from it: a plan set without a coordinator could be
landed twice, the first time without its verifier. Each rule now lives in the file that owns it
and every other copy is a pointer. The audit itself is now a skill, so it can be run again.

### Added
- **`audit-and-resolve-swarm-workflows` skill**: three parallel reviewers (execution, planning,
  swarm + swarm-deck) report conflicting rules, drifted copies, stale references and duplicated
  passages. The session re-checks each bug and conflict itself, reports it with a recommended
  winner, fixes it to one owner per rule, proves the fix (selftests, sync, drift check), and
  records what it kept on purpose in `known-intentional.md` so the next audit does not flag it
- **`swarm.py` isolated-mode integration state**: a phase committed on its own
  `phase-<N>-<slug>` branch derives as finished but not integrated (`integrated: false` in
  `verify` output). `runnable_now` holds its dependents and `land check` refuses until the
  integrator merges it. Selftests cover both
- **`swarm.py land cleanup`** removes each merged per-phase worktree and `phase-<N>-<slug>`
  branch, keeps any not yet on the base (`kept_unmerged_phase_branches`), and refuses when the
  cwd is inside one of them
- **CLAUDE.md**: the one-owner map (commit safety in `pusher`, landing and its verifier gate in
  `completion-handler` step 5a, coordinator rules in `analyze-orchestrator`)

### Changed
- **Landing**: `completion-handler` step 5a is the only place a set without a coordinator is
  landed, with the verifier gate inside it, for `/do` and `/implement` alike. `/implement` no
  longer lands the branch itself
- **`pusher`** owns every commit-safety rule; its procedure no longer ends in a bare
  `git commit`, and it never prompts for credentials. The copies in `/implement`, `/do`,
  `completion-handler`, the orchestrator and the swarm skill are now pointers
- **Conflicts settled**: `engineering-principles` #1 deletes only dead code, and live code follows
  deletion-lands-last; an unowned requirement is assigned a phase before it may be parked; the
  orchestrator stops on an unownable criterion; docs-only waves are verified; the swarm skill's
  landing gate accepts quota economy mode; isolation, not the shared worktree, is the default
- **README**: phase sessions report by writing the ledger and the coordinator's `swarm.py watch`
  detects it; `SendMessage` is optional and only makes the report arrive sooner
- **`docs/session-swarm.md`**: the "Borrowed, and worth borrowing next" section states the two
  borrowing rules (adopt only what we need and don't have; resolve every conflict it brings) and
  gives each of seven candidate methods the reason it was not adopted

### Fixed
- **A set landed twice**: `completion-handler` merged without the verifier and `/implement` then
  tried to land the same branch again
- **`swarm.py verify`** keeps a coordinator's `failed` mark instead of deriving it away from git,
  which had un-stalled a failed phase's dependents on the next round
- **`swarm.py verify` / `reap`** no longer call a phase committed on its own branch `pending`,
  which would have respawned it
- **Drift and stale text**: `/do`'s report carries `proof:` and its `completion_report` matches
  `/implement`'s; todos entries are read as list items; TaskIDs are `P0`-`P4`; the nonexistent
  `--orchestrate` flag is gone; mesh rule counts, the swarm-deck README's status and dormant claim,
  the design doc's deny text and step numbering are corrected

## [4.2.0] - 2026-11-12

EARS acceptance criteria for `/analyze` plan sets, borrowed from Kiro's requirements-first specs.
Each requirement now carries numbered criteria, every criterion must be owned by a phase and traced
by a Proof journey, and the verifier reports one verdict per criterion.

The swarm also stops depending on messages: the coordinator detects a finished phase from the
ledger and git state, shared test services are queued through FIFO leases, and a weekly quota
economy mode moves work off Opus and cuts independent verification.

### Added
- **EARS acceptance criteria**: `/analyze` writes an `### Acceptance Criteria` table under the
  Requirements table, one row per criterion `R{n}.{m}` in one of six EARS patterns (ubiquitous,
  event, state, unwanted, optional, complex). Step 6 maps each criterion to a phase, Step 7 hands
  each `phase-planner` its `criteria:`, and every Proof journey traces criteria by id. An index
  with no criteria table is legacy and runs as before. Explained in `docs/ears/README.md`
- **`skills/swarm/ears_trace.py`**: checks the trace rule (every criterion has an owning phase
  and at least one tracing journey). Exit 0 clean or legacy, 1 unreadable, 2 gaps; `--json`;
  `--fill` prints the index's Journeys column. `plan-reconciler` rules 6–7 run it, and `/analyze`
  Step 9 runs it for N = 1 too
- **`swarm.py watch`**: one line per phase whose ledger or git status moved, per window closed on
  unfinished work, and per shell past `MAX_SHELL_SCRIPT_DURATION` (default 5m), labelled
  progressing / waiting on DB / idle-hung. Armed under `Monitor`, so the coordinator acts on each
  finished phase without a message. Adds CONTENTION and QUEUE lines for leases
- **Resource leases** (`lease.py`, `swarm.py lease RES -- CMD`): a FIFO queue per repo and
  resource under the common git dir, with capacity from `max_concurrent`, `--status`, `--front`
  and `--wait-max`. The holder's flock is inherited by the command, so it is released however the
  work ends. Declared in `.workflows/swarm.json` `resources` {match, isolate, max_concurrent,
  probe}. Worktrees isolate files, not the Postgres a suite talks to: measured on mcp-notes, a
  ~5 minute integration suite took ~30 when three sessions ran it at once
- **`swarm.py doctor`** (`/analyze-orchestrator` Step 2): checks the swarm-deck mod is configured,
  no deny list hides SendMessage, Monitor, PushNotification or the notes tools, and the Claude Code
  shell snapshot is quiet. Also reports `isolate: none` and undeclared fixed services
- **Notifications**: the orchestrator sends one push notification when a set lands or stops, the
  swarm-deck coordinator raises `$.ui.notify` once each for landed and failed, and `/implement`
  sends one for landed / landing failed / drifted / undecidable (never for swarm-tracked phases)
- **Quota economy mode** (swarm-deck): at or over the weekly threshold
  (`CLAUDE_QUOTA_ECONOMY_PCT`, default 85) the mod attaches an ECONOMY MODE line and refuses
  `verifier` spawns; proof runs once on the cheapest journeys. Every subagent defaults to Sonnet
  unless it names haiku or sonnet, a fork of an Opus parent is refused, and an Opus main session is
  flagged. The reading is written to `~/.claude/swarm-deck/quota.json`, and `swarm.py spawn` and
  `launch` default to `--model sonnet` from it; an explicit Opus or Fable needs `--force-model`
- **swarm-deck plan-set context**: a `prompt.submit` hook for `/analyze-orchestrator` and
  `/implement` resolves `-f <index>` or `--resume [slug]`, runs `plan_graph.py --json`, and
  attaches each phase plan's absolute path and size, or the path tried for a missing one.
  `plan_graph.py --json` gains `plan`, `plan_path`, `plan_bytes` and `tried`
- **Docs**: `docs/session-swarm.md` ("Sessions, not subagents": spawn routes, track record,
  costs, comparison with agent teams, Gas Town and claude-squad), and a README section
  "Borrowed from Kiro: EARS acceptance criteria"

### Changed
- **`verifier`** takes `plan_index` and returns `criteria: [{id, verdict, journeys, evidence}]`,
  with a per-phase fallback for legacy indexes. `/analyze-orchestrator` and `/implement` act on
  failed criteria
- **`phase-planner`** traces each Proof journey to criterion ids; **`plan-reconciler`** decides an
  owned-but-untraced criterion by editing the owning plan, assigns an unowned one a phase, and puts
  only an unownable criterion in Open Questions
- **Swarm detection never depends on a message.** The ledger write is a phase's report; phases
  never ask the user to relay it, and each finished phase is verified and reaped on its own, not at
  the end of its wave. swarm-deck rows go `finished`, the live coordinator's deck wakes it with
  `$.prompt.submit`, and `tool.check` answers permission asks in swarm sessions (allow and log;
  deny with a reason for irreversible commands)
- **swarm-deck Bash guard**: in a repo that declares resources, a matching command is rewritten
  to run under its lease (backgrounded when the queue is busy), and process-table and `pgrep -f`
  wait loops are refused. Fails open
- **Verification credentials** come from the repo's `.env` / `.env.local`, never the shell. A
  personal key exported in a profile had been billing the owner for company work; a failing repo
  key now blocks the run instead of falling back
- **Shared test databases** are named as a fourth isolation hazard in the swarm skill, the
  orchestrator's provisioning list, `/implement`'s red-run check and the integrator's suite hazards
- **README**: "Nothing asks you; a few things stop" replaces the contradictory "refuses to launch"
  wording and lists the three stops; the pipeline description now says a one-phase plan launches
  `/implement` directly and every executor lands its own set

### Fixed
- **`/analyze-orchestrator`** decides "phase plan missing" with `plan_graph.py` or `test -f`,
  never a listing: a truncated `ls | head` had hidden a committed `phase-7.md`
- **`swarm.py verify --apply`** no longer resets a live phase to pending
- **swarm-deck** announces one wake per phase finish (it was up to three) and none after a phase
  is reaped; the terminal shows only denials, while every approval is still logged under
  `swarm/<slug>/approvals/<phase>`
- **`swarm.py lease`**: options parse on either side of the resource (`--capacity` was being
  executed as the command), an empty or dash-led command exits 2, and a command that cannot start
  exits 127 with its ticket released
- **`swarm.py land`** finds drizzle-kit migrations: the out folder is read from
  `drizzle.config.*` (default `drizzle`), and drizzle's `meta/` journal and snapshots are not
  counted as migrations
- **Docs**: the dead Kiro link now points at
  https://kiro.dev/docs/specs/feature-specs/requirements-first/

## [4.1.0] - 2026-11-04

Verification and planning principles, adapted from Lauren Tan's pstack (`cursor/plugins/pstack`).
Unit tests alone no longer count as done. A plan says how the real app proves each claim,
and an agent that did not write the code checks it.

This release also makes the swarm's no-ask rule enforced in code through a Claude Code mod,
and moves `/analyze` output off the repo root.

### Added
- **`create-verification-skill` skill**: generates a repo-local `verify-<app>` skill (one script with `up`, `doctor`, drive commands, `down`, numbered evidence outside the repo) plus a feature map, then proves every recipe before handing it over. Built from pstack's generator and the bugs we hit building `verify-notesd`
- **`verifier` agent** (Sonnet). It drives the repo's verification skill against landed work
  with fresh context, never edits code, and returns `verified | failed | inconclusive` per phase,
  with an evidence file for each claim and repro commands for each failure
- **`engineering-principles` skill**: ten principles (subtract before you add, laziness, build
  the lever, boundary discipline, illegal states unrepresentable, root causes / attack the
  premise, prove it works, verifiable units, behavior-not-implementation tests, encode lessons
  in structure). It is hidden from the skill list and read only by planners, once per plan,
  so implementers pay nothing
- **swarm-deck mod** (loaded through `CLAUDE_CODE_PLUGIN_DIRS`, not `sync.sh`): Iron rule 4 is
  now enforced in code, not just in the prompt. Inside a swarm, a phase session's `AskUserQuestion` is refused
  (the hook fails closed) and the precedence ladder comes back as the tool result. Interactive shell commands
  (editors, pagers) are refused too. Each phase writes its own heartbeat row into `$.store` every 15 seconds
  without spending a turn, and records every refused fork as it happens. `/fleet` opens a live deck while
  Claude is working. Every report is copied to `swarm/<slug>/sent/<n>`, so a message held for approval slows
  the set down instead of stalling it. The mod does nothing outside a swarm. The design is in `docs/`
- **swarm-deck status vocabulary**: sessions report `starting`, `working`, `finalizing`, `idle`
  or `done`. `QUIET` now means a silence nobody has explained in the last two hours, so older rows read
  `stale` and a session that ended cleanly never reads quiet
- **`tools/termshot.py`**: turns a tmux pane into a PNG, or a series of captures into a GIF, so the
  swarm-deck screenshots in the README can be made again
- **`swarm.py spawn`** passes `CC_PARENT_SESSION` to every spawned session, so mcp-notes can record
  which session is the parent instead of guessing it from a reused name

### Changed
- **`phase-planner`**: `Manual check` is replaced by **Proof** (harness, feature-map entries,
  journeys with pass conditions, a neighbor check). The new **Principles applied** section records
  the decision each principle changed. Bug fixes must reproduce first, and user-facing changes
  must update the feature map
- **`plan-generator`**: briefs carry `principles` and `validation.proof`
- **`create-verification-skill`**, from its first real run (`verify-agentic`, agentic_golang):
  external calls are classified by harm, not price, and an LLM app verifies on the real LLM by
  default under a per-run budget with targeted journeys (a stub is `--offline`, never proof);
  new rules for egress control (blanked URLs still hit hardcoded fallbacks), set-but-empty env,
  per-run build stamping for compiled apps, per-run caches, read-only state drives, zsh-safe
  recipes and executable bits under `core.fileMode=false`; feature files are written from driven
  journeys, not predicted ones
- **`verifier`** respects a harness budget (Proof + one neighbor) and never cites a stub-mode run;
  **`phase-planner`** Proof sections state their paid-drive cost
- **`/implement`** runs the Proof journeys and reports evidence per claim. Solo landings dispatch
  `verifier` first: `failed` blocks the landing after one fix-and-retry
- **`/do`** runs Proof itself and labels the result `self-verified`, with no extra agent, to keep
  small tasks cheap
- **`/analyze-orchestrator` and `swarm`**: step 6b sends one `verifier` per wave. A failed phase
  is marked failed and its dependents stall. Landing requires every phase to be `verified`, or
  `inconclusive` with a stated reason
- **`create-verification-skill`** split for token cost: `SKILL.md` is now the short form (213
  lines, 14 KB, down from 748 lines and 64 KB) with a sibling table and a "copy a sibling first"
  step; the detail and the case behind every rule moved verbatim into seven topic files under
  `references/` (harnesses, browser, auth-and-seed, stand-ins, no-server-shapes, process-and-env,
  proving-and-report), each read only when the repo has that shape
- **`create-verification-skill`**, from its tenth run (`verify-fast-order`: a stateless Go +
  Vite LLM app): a runtime with no preload counts its paid calls at a loopback proxy that
  terminates TLS with a per-run CA only the app trusts (`HTTPS_PROXY` + `SSL_CERT_FILE`), saving
  each request for a `calls` drive; the fault switch gets `hang` beside `drop`, and a circuit
  breaker's leftover state goes into the expected end states; validator inputs that would be billed
  are sent under `fault drop`; the app's own dev config is read like a harness default (its Vite
  proxy pointed at production) and the shell scripts around a harness are read branch by branch
  (one could `docker compose down` the owner's stack), as is what a passing harness asserts; cwd
  dotenv loaders need an empty working directory; Go builds are stamped by `-buildvcs` and checked
  through `/proc/PID/exe`; docker-proxy ports read as held; the clipboard claim is now "measure it",
  because Chromium 145 refuses unpermitted writes, the path that found the run's worst bug
- **`create-verification-skill`**, from its ninth run (`verify-hospital-inspection-forms`: a
  public Neon + Blob Next app with no paid call): copy a sibling's stand-in when the vendor SDK
  versions match; an app with nothing paid still gets fault injection, as a stand-in switch that
  drops connections (and the SDK's retry policy decides the expected end state: a Blob upload on a
  dead link spun ~17 minutes); the HTTP drive decodes Blob client tokens; a binary that is the
  product (an Excel export) gets its own drive reading it with the app's own library; Next's route
  announcer is an `alert`, and dev-only page errors go on a short list checked against the
  production bundle; the seed is built from the app's own definitions while the repo's seeder is
  still wrapped (it failed on base); public write validators get inputs the browser cannot send
  (a substring host check and a `Date.parse` rollover were that run's findings)
- **`create-verification-skill`**, from its eighth run (`verify-nvim-config`: a Neovim + tmux
  dotfiles repo, no server or port): find where the owner really runs the app and offer `up
  --live` on a copy of that installed state plus a read-only drift report; a config repo's surface
  is the tool started with it, in per-run XDG dirs inside a run-owned tmux server; a network
  namespace (`unshare -n`) is the fence when the run needs no network, and the run's identity for
  `down` when its daemons escape the process group; the dependency cache is built from the owner's
  lock and pinned to it (package managers skip lock entries silently), and a fresh resolve that
  differs is a finding; a hard-linked cache keeps read-only files and a manifest, and installed
  tools' absolute paths are rewritten (both leaks were caught by that manifest); installers run
  under `timeout` with no stdin; TUIs are driven by tmux keys and bracketed paste and read over
  their RPC; every transform-on-write hook gets input it must reject (the run's worst bug: a
  formatter's error text written over a Lua file); the run never blocks on a question
- **`create-verification-skill`**, from its seventh run (`verify-agentic-docs`: a Hugo static
  site with no database, auth or paid call): sibling skills are listed as a table by shape, and a
  run skips the sections its app does not have; a static site's production build is a drive of its
  own (CI's command, the repo's checks, a link check), next to an optional `sync` edit loop on a
  snapshot; site generators that write into their source directory are snapshotted, with the
  paths they rewrite excluded from the re-sync and the tree hash; a wrapped harness that reports
  everything missing gets its own default mode instead of a shortcut input; public pinned CDN
  assets go through a cache in the browser fence, and `--offline` refuses them (an unguarded CDN
  call had disabled every handler on the home page, the second worst-bug-by-`--offline` in a
  row); a log's done line is not success and `sync` reads only the log it caused; a grep with no
  match inside `$(...)` gets `|| true`; the fence passes only the run's own origin, and WebSockets
  and service workers are named as its gaps; a temporary-edit isolation probe must be one that
  renders; known base failures are recorded as counts; scripts get `+x` before the first commit;
  a state directory is checked for collisions with a sibling's
- **`create-verification-skill`**, from its sixth run (`verify-jmtarot`: Next.js on a TCP
  Postgres with JWT sessions, z.ai readings and a group chat, a repo that forbids Playwright): a
  repo harness's defaults are classified like external calls (its own CDP driver defaulted to
  production and to the owner's signed-in profile), and a browser without request routing is
  fenced with a dead proxy, proved in a throwaway tab rather than by an in-page fetch the CSP also
  refuses; `--offline` is the run's fault injection and gets one journey (it found the worst bug);
  an app's dev-only mint route is used rather than an encoder, and stale JWT claims get a
  `session` re-mint; `until` polls a value, and every wait is keyed on the row the action created;
  a redacted `vercel env pull` file is read placeholder-aware with `VERCEL` never passed; a sticky
  transient compile failure gets a bounded restart; follow-on spend is budgeted; React StrictMode
  is ruled out before a dev-server UI failure is called a bug; `~/.cache` is diffed in the
  isolation proof; findings state their run count, a vendor SDK is reproduced in isolation before
  it is blamed, and a fix is driven on base and fix with the input that forces a race's branch
- **`create-verification-skill`**, from its fifth run (`verify-expense-tracking`: Next.js on Neon
  and Vercel Blob, z.ai parsing every pasted expense): a Blob stand-in serves the browser over
  HTTPS + HTTP/2, because `upload()` streams its body when given `onUploadProgress` and Chromium
  streams only over h2 (and `verify-run-insights` gained the same listener before it needed it);
  the clipboard advice is corrected (headless Chromium writes it with no grant, so the "copied"
  path is what runs); a `loading.tsx` makes `notFound()` answer 200; seeds dated relative to today
  and never in the future; an unpinned owner port defaults to the framework's; `VAR=` fails an
  optional URL schema; harness tools can live in a pinned tool dir outside the repo; log failed
  request URLs; reproduce a sibling-skill finding before reporting it
- **`create-verification-skill`**, from its fourth run (`verify-daily-words`: Next.js on a TCP
  Postgres with database sessions, an LLM product, web push): a harmful sink is turned into a
  loopback fake receiver (an HTTPS push service trusted through `NODE_EXTRA_CA_CERTS`, payloads
  decrypted) so its success path is proven, and the Node preload guards `node:http(s)` as well as
  `fetch`; database sessions are minted as rows, one seeded user per layout gate; a repo
  Playwright suite is wrapped with a generated config instead of an edit; an owner's pinned dev
  port coexists with verify runs by rule; the run is addressed by the host `next dev` reports;
  `down` waits for the whole process group; state drives get a bare-value mode; the counter sees
  fetches, so SDK retries double a failed call; new wait-signal traps, one-shot seed state, clock
  windows, and a re-proof of anything changed after the full pass
- **`verifier`**: a no-behaviour phase (a doc sweep) still checks its docs' claims against the
  running app; a plan's "every check script passes" never licenses a script the skill calls
  harmful; a check failing identically on `base` is reported apart
- **`create-verification-skill`**, from its third run (`verify-run-insights`: Next.js on Neon and
  Vercel Blob, an LLM coach): object-store SDKs get a stand-in that honours their API-URL override
  and enforces the browser's signed client-token options, with the vendor host kept for a fake
  store and every other store refused; the paid budget is counted where calls leave the process,
  not per drive command, and seeding refuses calls until `up` arms it; the Playwright driver is
  fenced like the server; a sink the guard cannot see is argued structurally empty; seed through
  the app when it derives state, mind recency windows in crons, wait on the app's own signals;
  the repo's formatter, linter and dead-code scanner cover the new files; a requested bug fix is
  proven with the new skill
- **Small-set rule: the separate `verifier` is skipped on small, reversible, cleanly self-proven
  sets.** A set of at most 2 phases, none `HARD`, with no migration or data rewrite, and every
  phase's own Proof `verified` in one pass, lands on its implementers' evidence. Reports and the
  ledger record it as `self-verified (small-set rule)`. Measured 2026-11-03 on mcp-notes: small
  sets cost about $5/phase before the verifier and about $9/phase with it
- **`/analyze` files its output under `.workflows/`, never the repo root**: the analyzer doc goes to
  `.workflows/analyze/<session-id>_code_analyzer.md` and the plan index to
  `.workflows/plan/<SLUG>_PLAN.md`, next to the phase plans. `swarm.py` and the executors still
  find indexes from older sets at the root or in `docs/plans/`
- **`create-verification-skill`**, from its eleventh run (`verify-lunch-delivery`): a network
  namespace with exits (a Unix-socket bridge for the database, the counting proxy, the host URL) for a
  hardcoded port that another process holds; email as a fake receiver (STARTTLS for Go's `PlainAuth`);
  unsigned cookie sessions get a `--cookie` forgery drive; screenshots with `animations: 'disabled'`;
  one seeded user per journey that uses one up; unit suites count as harnesses; the report says
  whether the push runs CI
- **Swarm ledger timestamps** are in WIB (UTC+7) instead of UTC
- **`finish-cv-test`** does its cold read with `cvtest.py coldread` (a headless `claude -p` run at the
  repo root) instead of a subagent, because a subagent picked up the workspace CLAUDE.md and
  refused to score
- **`CLAUDE.md`** now holds only the rules (21.7 KB down to 8.1 KB). The incident write-ups behind them
  moved unchanged to `docs/architecture-notes.md`
- **README** covers only the pipeline and has a clickable table of contents. The standalone tools moved
  to `docs/other-tools.md`, and a "Borrowed from pstack" section was added

### Fixed
- **swarm-deck**: a coordinator's deck kept refreshing only inside phase sessions, so it froze after
  the first snapshot. It now refreshes in every session. Finding a set to display (read-only) is a
  separate lookup from the identity that turns the guards on
- **`/fleet`** shows the set this session coordinates and skips sets that already landed. Before,
  it could pick up a set that landed an hour earlier, and with exactly one set it said "several sets
  here"

## [4.0.0] - 2026-10-27

The release that makes an unattended run actually finish. Everything below serves one
shape: a plan set that plans itself, runs its phases concurrently, lands on `main`, and
is still correct in the morning — with the failures that shape produced, each measured on
a real run rather than imagined.

### Breaking Changes
- **A plan set now reaches `main` on its own.** `/analyze-orchestrator` Step 5 merges the
  set, applies and *verifies* the production migrations, pushes, and deletes the worktree
  and branch — where it previously stopped and reported, leaving every phase committed to
  a branch nobody had merged
  - The old shape was a dead night wearing a success report: a thirty-second decision left
    for the morning, at the end of a run where it is least visible
  - `swarm.py land` is four steps (`check`, `merge`, `push`, `cleanup`) rather than one,
    because the two that need judgement — resolving a conflict, deciding a migration is
    safe — sit *between* them, and a helper that guessed at either would be guessing about
    production
  - **Migrations apply before the push**, since production deploys from `main` and code
    arriving ahead of its schema is a runtime error. A migration that will not apply stops
    the landing with `main` untouched and the branch intact
  - `cleanup` refuses unless `git merge-base --is-ancestor` proves the branch is already in
    the base, so a stop anywhere earlier leaves the branch standing by construction rather
    than by remembering to

- **`/do` escalates a HARD task with no plan instead of printing a command and stopping.**
  It runs `/analyze` itself, which plans and — launching execution being its default — runs
  it
  - `--no-escalate` restores the old print-and-stop
  - The refusal previously lived inside `plan-generator`, costing two opus calls after the
    haiku locator already knew the task was HARD with no plan

- **`/implement` and `/do` land the last phase themselves** rather than printing a
  `git merge` for a human. When the phase just finished was the plan set's last and no
  swarm coordinator owns it, Step 5a merges into `main` in a throwaway worktree, pushes,
  then deletes the plan's worktree and branch
  - This closes the gap a single-phase plan set otherwise falls into: one commit still has
    to reach `main`, and for `N=1` there is no orchestrator coming to do it

- **The write-set gate refuses instead of advising.** `/analyze-orchestrator` Step 3b now
  hard-stops on exit `1` (the analysis never ran) and exit `2` (a real concurrent
  collision), each naming the class-specific remedy from the ISOLATE/ORDER/BLOCK table
  - A swarm that previously proceeded over a collision now stops. `--no-gate` is the escape
    hatch, spelled to match the existing convention at `skills/task/DESIGN.md:159`
  - A coordinator reaching for `--no-gate` must say what it checked instead, because the
    flag "was written to be typed by a human who is, by construction, asleep"
  - The refusal is a **stop, not a block** — it reports and ends, and never prompts

- **Commands are unattended end to end: they decide, and never ask.** `/do`, `/implement`
  and `/analyze-orchestrator` each carry an **Autonomy** section and a precedence ladder —
  stated invariant → exit criteria → the plan's code blocks → the index's Why/Requirements
  → task text → surrounding convention
  - Stopping is allowed; blocking is not. The only stop is an undecidable fork where every
    branch is irreversible, and it exits with a report rather than a prompt
  - Decisions are recorded, not merely made: `completion_report.decisions` flows into
    `todos.md`, the commit body, and the swarm ledger's `--note`
  - MEASURED on `nina-character-tuning`: a phase-2 session held an `AskUserQuestion` for
    **eight hours** over a fork that was rung 1 of that ladder. Phases 3 and 4 both depended
    on it, so a six-phase set built nothing overnight — and the coordinator sat idle beside
    it reporting "a genuine serial stretch, not idle time I can fill", which was true of the
    DAG and false of the reason

### Added
- **The write-set gate** (`skills/swarm/plan_graph.py`) — reads each phase plan's `## Files`
  table and reports every file two phases write, split by whether their waves are
  concurrent or sequential, classified ISOLATE / ORDER / BLOCK
  - `plan_graph.py` is read-only: it spawns nothing and writes nothing
  - MEASURED on `journal-versioning`: six files written by more than one phase and **exactly
    one of them concurrently**. Serializing that wave would have turned four waves into six;
    isolating it cost nothing, because the three phases' edit anchors in the shared file were
    29 lines apart at their closest — well outside git's 3-line merge context
  - What the gate cannot buy is width: parallelism is a property of the plan's DAG, not of
    the worktree model

- **Per-phase isolation and the wave `integrator`.** Each phase can take its own worktree cut
  from an integration branch that already carries every landed predecessor, and the
  `integrator` agent merges a wave in dependency order, regenerates derived artifacts rather
  than merging them, runs the full suite, and only then moves the integration branch
  - The guarantee moved from "we all share a tree" to "the tree we are each cut from is
    complete"
  - A red integration stops the wave loop, so a one-phase regression never becomes a
    six-phase bisect

- **Per-repo artifact classes and test commands** (`.workflows/swarm.json`). The generated,
  binary and regenerated-text lists and the integrator's suite are resolved from the repo —
  config, then `.gitattributes`, then a project-agnostic suffix baseline — instead of being
  baked in
  - These are global tools; pointed at another repo the hardcoded values ran suites that did
    not exist and misclassified that repo's real generated artifacts
  - `integrator.md` derives its suite from the repo (package.json scripts → Makefile →
    pytest → cargo → go test) rather than naming one

- **`swarm.py land`, `reap`, and the `CLAIM` protocol.** `reap` captures a finished phase's
  whole scrollback to `logs/phase-N.log` and closes its window, refusing on its own to touch
  a phase still working or a `done` whose commit is not on the branch
  - `CLAIM` is the fifth mesh message kind and the only one whose value is entirely in its
    ordering: a session landing a set it did not cut announces to the ledger's coordinator
    *before* merging. MEASURED: a peer merged first and reported after; the other ordering
    puts two merges of one set on `main`
  - Migration-numbering check at the merge, because two branches cut from different bases can
    each produce a `0004` — not a file conflict, and silently skipped by a migrator that only
    applies entries newer than the last applied row

- **New skills**: `/commit` (lists what the session changed, flags dead code and debug
  leftovers, runs the tests that touch the changed modules, then commits with a message that
  says why); `spawn-new-cv-test` and `finish-cv-test` (sealed computer-vision practice runs
  under an interview clock); `prune-vercel-deployments`; `fetch-gdocs-content`;
  `edit-pdf-text` (rewrites PDF text in the content stream, leaving scans, stamps and
  signatures byte-identical); `analyze-and-fix-slow-tmux-pane-creation`

- **`token-maxxing` parallel fan-out** (N sessions as concurrent tmux windows) and
  `--sweep-stale` for the session docs

- **`/analyze` files its artifacts under `docs/` in a repo that has one**, and hands a
  single-phase plan set straight to `/implement -f <PLAN> --phase 1` rather than routing it
  through an orchestrator that has no DAG to schedule

### Changed
- **`plan_graph.py` and `agents/integrator.md` are no longer hardcoded to one project.** The
  seer values survive as a worked example in `SKILL.md` — a case of the mechanism, not a
  built-in default
- `/analyze-orchestrator` gained a fourth iron rule — nobody in the swarm waits for a human,
  least of all the coordinator — and the between-wave protocol every phase after the first
  inherits: commit explicit paths, fetch and rebase before reporting, re-run the touched
  tests *after* catching up, and treat a peer's failure report as unverified until reproduced
- The ledger is split by lifetime: `ledger.json` is committed (phases, status, landed commit,
  TaskIDs), `.runtime.json` is local and gitignored (tmux ids, session names). Committing tmux
  ids would conflict on every write and mean nothing on another laptop
- Every `pyright` rule that costs nothing is on, and the rest cleared

### Fixed
- **The write-set gate analysed nothing inside a git worktree, and said so reassuringly.**
  `plan_graph.py`'s root walk tested for a `.git` **directory**, but in a linked worktree
  `.git` is a **file** holding a `gitdir:` pointer — so the walk ran to `/` and fell back to
  `dirname(dirname(index))`, wrong for both index layouts `/analyze` emits
  - Every plan set `/analyze` produces lives in a worktree, so the gate reported `0 files` for
    every phase on every set, then printed **"no file is written by two phases."**
  - `find_root()` replaces the walk: `git rev-parse --show-toplevel` run from the index's
    directory, then an `os.path.exists` walk, then the index's own directory and its first
    three ancestors — returning the first candidate that actually resolves one of the
    phase-plan paths the index names
  - **The all-clear is now conditional**, which is the half the root fix does not cover: the
    exact old sentence prints only when every phase plan was read, and otherwise
    `INCOMPLETE: no collision among the K of N phases whose plan could be read.` plus
    `resolved against root: <path>`. The exit code was always correct; it was the verdict text
    that lied, and the two disagreed with the human-readable half winning
  - A 25-case stdlib regression harness ships at `skills/swarm/tests/test_plan_graph.py`, the
    worktree case included — the case that was never covered. It fails 33 assertions against
    the old module
  - Corroborated independently on a 4-phase set in an unrelated repo, where the fixed gate
    reproduced a symlink-workaround result byte for byte

- **A path classified two ways took the lower-numbered phase's verdict, not the severer one.**
  A `generated` or `binary` path that a lower-numbered phase declared `modify` was reported
  ISOLATE instead of ORDER/BLOCK — the verdict decided by phase numbering. `most_severe()`
  now applies BLOCK > ORDER > ISOLATE, because a wrong ISOLATE on a database is the one error
  whose cost is unrecoverable rows

- **`/analyze-orchestrator` instructed a flag that does not exist.** Three sites told the
  coordinator to spawn with `swarm.py spawn --isolate`; `swarm.py` defines no such argument,
  so argparse hard-errors and the wave never spawns. Because the failure is at coordinator
  level it stalls the whole set — and it lands precisely on the ISOLATE remedy, the case the
  gate exists to catch. Rewritten to the `git worktree add` + `spawn --cwd` form
  - Verified the flag was never implemented and removed: `git log --all -S'isolate'` over
    `swarm.py` is empty across the whole history

- **A deploy target on a 9p mount lost every command, silently.** `~/.claude/commands` was a
  symlink to a second, stale clone on the Windows drive, reached over WSL's 9p. Commands were
  the only artifact type behind 9p and the only ones that intermittently failed to load, with
  sessions reporting `Unknown command: /analyze-orchestrator` while every skill still worked
  - 9p `readdir` is 50–100x slower than ext4 and can stall outright, and a discovery scan that
    times out yields an **empty registry rather than an error** — so the symptom is a command
    that does not exist, not one that failed to read
  - `sync.sh` now refuses to deploy into a symlinked `commands/`, `agents/` or `skills/`, and
    warns when one sits on a non-local filesystem

- **Staging by explicit path does not scope a commit, because the INDEX is shared too**
  (`pusher`, `completion-handler`, `/implement`, `/do`, `/analyze-orchestrator`, `skills/swarm`)
  - The 2026-10-06 fix below made every phase stage a `paths` allowlist instead of `git add .`.
    That is necessary and still not sufficient: in a shared worktree the index is shared as well
    as the working tree, so the race is **between your `add` and your `commit`**, not inside
    either. A peer stages into the same index, and whichever session reaches `git commit` next
    takes all of it
  - `git commit -- <explicit paths>` is now the required form everywhere. A pathspec-limited
    commit reads the working tree for exactly those paths and ignores the rest of the index
  - **A pathspec commit only sees TRACKED files**, so a file the phase just created would be
    silently dropped and the window reopens for it. Documented shape for new files:
    `git add -- <newfile>` then `git commit -m "<msg>" -- <every path, new and old>` — the
    pathspec on the *commit* is what bounds the result
  - `pusher` additionally re-reads `git show --stat --format="" HEAD` after committing and
    reports the file list when it does not equal `paths`. It must **not** amend, reset or rewrite
    to correct it
  - `/analyze-orchestrator` gains the two consequences that bite a coordinator: a commit's file
    list no longer identifies whose work it is, only that the work landed *somewhere*; and a
    phase must never be told its work vanished until the whole branch has been searched for the
    file. Telling a phase to re-run its plan when its work is already on the branch turns a
    cosmetic mis-attribution into a real conflict
  - **Mis-attribution is not repaired by rewriting.** Every file is committed and on the branch;
    only the message lies, and a plan set merges as one branch where the subject line is
    cosmetic. Rewriting a pushed commit in a worktree five sessions are pushing to is strictly
    worse. Record it and move on
  - MEASURED 2026-10-08 on `gotrade-fee-rebuild`, reported independently by two phases from
    opposite sides of the same collision. Phase 2 staged exactly its 13 files by name, used no
    bare-path verb, and `86ae23f` went out under phase 4's message carrying **17 files, none of
    them `sim/`**. Phase 3 staged its three paths, confirmed `git diff --cached` showed exactly
    those three, then ran `git commit -m` with no pathspec — and `836d1a5` went out under phase
    3's message carrying **phase 4's entire bracket path**. Both sessions verified correctly;
    both were still wrong, because what they verified had changed by the time they committed.
    Phase 4 meanwhile believed its work destroyed and was re-implementing it when the coordinator
    found it already on the branch

- **A tree-wide `git reset --hard` could destroy every peer's uncommitted work, and nothing
  forbade it** (`completion-handler`, `pusher`, `/implement`, `/do`, `/analyze-orchestrator`,
  `skills/swarm`)
  - The existing protections were all phrased **per-path** — "never discard a path *outside your
    allowlist*". The most destructive git commands take no path at all, so none of them was
    covered. `git reset --hard` does not read as "a path outside my allowlist" because it names
    no path; it reverts every tracked file of every session sharing the worktree
  - This is strictly worse than the contamination it was reached for. A contaminated commit is
    recoverable — the work is in history under the wrong name. Unstaged changes killed by
    `--hard` leave **no object at all**: no reflog entry, no dangling blob, nothing for
    `fsck --lost-found`. It is the one failure in this area with no recovery path
  - All six surfaces now ban the tree-wide forms outright while a peer shares the worktree:
    `git reset --hard`, `git clean -fd`, `git checkout .`, `git restore .`, bare `git stash`,
    and `git checkout <branch>` — each stated with its per-path replacement beside it
  - **The safe form of the instinct is named everywhere the ban appears**: `git reset --soft
    HEAD~1` unmakes your own commit and touches nothing in the working tree, which is exactly
    what the reach for `--hard` is usually trying to do. `--mixed` (the default) is tree-safe
    too; `--hard` is the only one that writes to the tree
  - `completion-handler` gets the ban twice — in its allowlist section and in its Rules — because
    it is the agent that actually held the shell. It is also now told to keep `paths` no wider
    than the phase's Owns, since an over-wide allowlist is how a peer's file comes within reach
  - `/analyze-orchestrator` gained the recovery procedure: on hearing of a reset, **preserve
    before repairing** — `git reflog` names every orphaned commit, and they are gc-able, so tag
    each one (`git tag -f rescue/reset-casualty-<sha> <sha>`) *first*, then diff against the
    branch and tell the owning phase what to recover. A coordinator never restores a peer's files
    itself; the phase owns them and knows which version it wanted
  - MEASURED 2026-10-08 on `gotrade-fee-rebuild`: phase 1's commit swept in phase 3's
    `benchmark.py` and `test_paper_benchmark.py` under phase 1's message. Phase 1 caught it —
    the allowlist guard working as designed, and neither bad commit ever reached the branch — and
    its `completion-handler` ran `git reset --hard origin/<branch>` to undo it. That destroyed
    phase 4's twelve files of finished, verified, uncommitted work and cost phase 3 ~86 lines of
    tests. One session's correct detection, executed with a tree-wide tool, took out two
    uninvolved peers. The 2026-10-06 fix below closed the contamination; this one closes the
    cleanup

- **A plan-set phase could commit its siblings' half-written files** (`pusher`,
  `completion-handler`, `/implement`, `/do`, `/analyze-orchestrator`, `skills/swarm`)
  - `pusher` step 5 said *"Execute `git add .` to stage all changes"*. Every phase of a plan set
    runs **concurrently in one shared worktree** — by design, since phase N+1 must build against
    phase N's code — so at the moment any phase commits, its siblings' partly-written files are
    routinely dirty in the same tree. `git add .` cannot tell them apart
  - The result would be a phase pushing an uncompilable half-module under its own name,
    committing a peer's work before that peer finished it, and reporting a verified "suite green"
    about a tree that never exists again. The peer's next commit then shows those files as
    already-committed, so the loss is silent at both ends
  - `pusher` now stages an explicit `paths` allowlist (`git add -- <paths>`) and refuses
    `git add .`, `git add -A` and `git commit -a`. Its change analysis is scoped too — an
    unscoped `git diff HEAD` in a shared worktree writes a commit message describing someone
    else's work. It reports any dirty path it deliberately left out, by name
  - `completion-handler` now builds that allowlist from `completion_report.modified_files` plus
    the bookkeeping files it and `readme-updater` wrote, and passes it. The list already existed
    and was being discarded one step short of the thing that needed it
  - `pusher` is forbidden from `git stash`/`restore`/`checkout --`/`clean` on paths outside the
    allowlist. Sweeping a peer's file into a commit is recoverable; discarding it is not
  - `/analyze-orchestrator` and `skills/swarm` gained the other half: a coordinator reads each
    phase commit's file list against the plan index's **File ownership** table before believing
    the report. `verify` proves a commit is an ancestor of the branch, which is true of a
    contaminated commit as well — so it cannot catch this on its own
  - MEASURED 2026-10-06 on `build-promotion-path`: phases 1, 2 and 3 ran at once in one worktree.
    Phase 1 committed with phase 3's `lab/prereg.py`, `commands/lab.py` and tests dirty beside it;
    phase 3 committed with phase 2's `research.py` mid-edit. Nothing was contaminated — both
    sessions independently chose explicit path allowlists. A guarantee that depends on two agents
    each guessing right is not a guarantee, which is what this change fixes

- **`swarm.py` bugs found by real orchestration runs**, each one measured rather than reviewed
  - `reap` never closed a window, and `find` answered for the wrong set: a matching bug made
    `find --plan` fall back to the plan file's **basename**, and since every set has a
    `phase-N.md` and ledgers are scanned in sorted order, the alphabetically-first set won every
    lookup — naming a real slug, a real phase and a real coordinator that no longer existed
  - `spawn` resolves the plan index instead of trusting the ledger's recorded path, which is not
    guaranteed to survive a move or a different machine
  - `find --plan` follows `/implement`'s adopted `{TaskID}.md` copy back to its phase
  - `spawn` refuses a second launch of a name that already has a window, caps native thread pools
    in every child, and propagates the repo's folder trust to the worktree — a session spawned
    into an untrusted path stops to ask before it boots, so it never becomes a peer and the
    coordinator waits on it forever
  - `verify` never downgrades a `done` phase on absent evidence: "not on the branch" and "not
    fetched here" look identical to git, and confusing them re-runs shipped work
  - The ledger's `~` worktree path is expanded, and local `main` is un-staled after a push
  - A launched session keeps its launch name, since `reap` can never close a window whose session
    renamed itself out from under the ledger

- `prune-vercel-deployments` treats a mid-batch race as retryable rather than fatal, and clears
  orphaned branch aliases before pruning
- `token-maxxing` drops manual menu selection for auto-merge to `main`, flips the session doc's
  Merge status after the merge actually lands, and caps the README achievement cell at 120 chars
- `update-ats-cv` is checked properly instead of being exempted

### Known gaps
- `swarm.py cmd_track` re-includes `.workflows/orchestration/` but not `.workflows/swarm.json`,
  so in a repo that gitignores `.workflows/` broadly the new per-repo config works locally and
  does not travel. The manual `!.workflows/swarm.json` remedy is documented in `SKILL.md`
- The write-set gate is blind to an **index-base** collision, which is not a collision over a
  path: committing through a private `GIT_INDEX_FILE` moves HEAD while a shared index still
  points at the old tree, so that index reads as a revert of exactly that commit's contents
  until refreshed. Observed twice in two sessions on unrelated file sets — deterministic, not a
  race. Path-ownership analysis cannot see it; `git read-tree HEAD` after a private-index commit
  is the mitigation
- The clean verdict still prints a bare sentence rather than stating its coverage the way the
  `INCOMPLETE:` forms do. The string is quoted byte-for-byte in three places, so moving it is a
  coordinated change

## [3.0.0] - 2026-09-04

### Breaking Changes
- **`/analyze` orchestrates by default**: a plan set now launches its own orchestrator session at the end of every run, instead of printing a command and waiting to be told
  - `--orchestrate` is gone as an opt-in; `--no-orchestrate` is the only opt-out — plan, print the command, stop
  - `--permission-mode` now defaults to `bypassPermissions` rather than requiring an explicit value. `acceptEdits`/`auto`/`manual` still narrow it, and `/analyze` never passes a mode broader than the session it runs in
  - `/analyze-orchestrator` likewise defaults its phase spawns to `bypassPermissions` when nothing is passed to it
  - The trade-off is deliberate and documented: the isolation is the worktree and branch `/analyze` cuts, so an unattended run's blast radius is a feature branch, not the working tree
  - One refusal was removed as now impossible ("no `--permission-mode` given"); two remain — a non-empty **Open Questions** section (N parallel sessions would each answer it differently) and a missing phase plan file

- **`/do` executes an adopted plan instead of summarizing it**: a task carrying a plan file no longer passes through `plan-generator`
  - The brief schema has nowhere to put code, so a phase plan's complete code blocks were compressed into a 2–3 sentence approach before the main context — the thing that writes the code — ever saw them, silently discarding `plan-reconciler`'s cross-phase work
  - `do.md` Step 1b forks on the plan file: present takes the adopted path (`context-loader` and `plan-generator` both skipped), absent keeps the brief pipeline unchanged. `/implement` Step 4 has always worked this way; `/do` now agrees with its sibling
  - `plan-generator` **refuses** a task that has a plan rather than adopting it, so the lossy route cannot return through a later edit to the fork

### Added
- **Swarm orchestration — a whole plan set at once** (`/analyze-orchestrator`, `skills/swarm/`)
  - Reads the plan index's **Depends on** column as a DAG and opens one session per phase for every phase in a wave, via tmux + `claude -n`, then collects their reports. It writes no plans — the same invariant `/implement` and `/do` hold
  - `swarm.py`: wave scheduling, `spawn`/`launch`, a JSON session ledger, git-based phase verification, and `.gitignore`-aware artifact tracking
  - The ledger is **split by lifetime**, which is what makes cross-machine resume work: `ledger.json` is committed (phases, `depends_on`, status, landed commit, TaskIDs), `.runtime.json` is local and gitignored (tmux ids, session names) — committing tmux ids would conflict on every write and mean nothing on another laptop. `swarm.py track` re-includes that one path without disturbing the deliberate `.workflows/plan/` ignore
  - `swarm.py verify` re-derives status from the branch and `todos.md` instead of trusting the ledger, and **never downgrades a `done` phase on absent evidence** — "not on the branch" and "not fetched here" are indistinguishable to local git, and confusing them re-runs shipped work
  - Folder trust propagates from the already-trusted repo, never invented fresh; a child on a mismatched permission mode holds its report for approval and stalls the swarm silently, so the mismatch is detected at hand-off
  - An unattended run deliberately stops at the merge: phases landing on the branch overnight are the value, while merging the set is a thirty-second morning decision not worth doing unsupervised

- **Sub-issues, so a plan set's phases are addressable cards** (`skills/task`, `skills/create-task`)
  - `create --parent REF`, `subissue P C` (`--remove`), `finish REF --child-of P --commit SHA`, and a `resolve REF` that answers *whose phase am I and which phase* — parent with its plan block, children, position, `blockedBy`, `ownsPullRequest`
  - The rule the code enforces: **the parent owns the worktree, the branch and the pull request; a phase owns a commit**, because a phase branched off `origin/main` would be planning against code that has not landed. The PR requirement is swapped, never dropped — `verify_phase` refuses a card that is not a sub-issue of the parent it names
  - GitHub only; GitLab has no sub-issues below Premium
  - A parent completing with phases still live reports `openChildren` rather than cascading — a merge is not evidence that a phase nobody completed was built

- **Requirement IDs, and phases mapped onto them** (`/analyze`)
  - Step 0 splits the raw prompt into `R1..Rn`; Step 6 maps every phase onto the `R`s it serves; the plan index carries a **Requirements** table and a **Satisfies** column, plus a **Card** column for `create-task` to fill
  - This is what lets `create-task` shape a board from a plan set without re-deriving the decomposition — a table lookup, the same way the Interface Contract made reconciliation mechanical
  - `phase-planner` treats `satisfies` as an input, a plan-file header **and a boundary**: a step serving an `R` outside its list is a Handoff, not scope. `plan-reconciler` gains two conflict classes — unowned requirement and requirement creep

- **Every session names its own window** (`skills/task/session.py`)
  - A session renames itself after the card it claims the moment it claims it, over its own messaging socket — the rename cannot fail and does not block the task. Every long-running command does the same
  - `rename` renames the **tmux window** as well: renaming the session alone reaches the terminal tab title, which tmux covers with its status line, so under tmux the rename was invisible. `rename-window` also switches automatic-rename off, so the name sticks
  - A window holding two task sessions reads `task-15+17`; one shared with an ordinary session keeps the plain `task-20`. Adds `--no-tmux` and offline selftests for the naming rule

- **Every session ends with the next session's command** (`agents/completion-handler.md`)
  - `completion-handler` derives `next_command` / `next_label` and returns a hand-off block — it is the shared tail of both pipelines and the only step that has read the plan index. Empty for a standalone task, the merge line on the last phase, never a guessed TaskID
  - The command sits alone on its line throughout: a trailing `# comment` after a slash command is read as arguments, not as a comment, so a commented command is not a pasteable one

### Changed
- **`/analyze` phase cap raised from 6 to 20**, for decompositions that a six-phase ceiling was quietly truncating
- **`/implement`** reads the new **Satisfies** and **Card** columns into each task entry, and refuses a `--phase N` that is already complete — now that `--phase 1` is handed out to be pasted
- **The `depends_on` check moved from `plan-generator` up into `task-locator`**, which is already reading every `todos.md`, so a blocked task is refused after one haiku call instead of two opus ones
- **Every terminating branch of `/implement` says what to run next**, failures included: blocked names the blocking phase, drifted carries the drift note into a pasteable `/analyze`
- **README and CLAUDE.md** document the swarm architecture, the plan-set-on-a-board rules, and a worked end-to-end example

### Fixed
- **Cross-session messaging no longer trusts a stale peer name** (`swarm`, `/do`, `/implement`, `/analyze-orchestrator`): session names are mutable and reused, so a name read from a days-old committed ledger can deliver a phase's DONE report to an unrelated session that has since adopted it — measured, with a message reaching a session doing entirely different work. `swarm.py` now records `coordinator_session_id` alongside the name, and every site that addresses a peer re-reads `ListAgents` immediately before sending and reports to the user rather than sending to a stranger when the name is gone
- **`task`: Completed means closed** — a completed card now closes its own issue instead of leaving it to a merged PR's `Closes #N`, which silently assumed every completed card had one. Two paths don't: a phase card (the keyword sits on the *parent's* PR) and `finish --allow-unmerged`, both of which stranded cards Done-on-board but open-on-GitHub. Because GitHub counts *closed* sub-issues, an open phase held the parent's own progress bar at `0 of 2` with both phases green; it now reads `2 of 2`
- **`/do`'s main-context isolation restated precisely** rather than weakened: never `todos.md`, `package_readme.md` or `analysis_report.md`; exactly one plan file, the adopted one, and no other `.workflows` file
- **`/analyze`'s orchestrator hand-off is offered for every N**, correcting a gating error that offered it only when N > 1 with two independent phases. Parallelism decides whether a swarm beats `/implement`; it does not decide whether a set should run unattended — a strictly sequential set gains the most, and even N=1 gains a session that starts immediately

## [2.0.0] - 2026-08-28

### Breaking Changes
- **Implementation planning is consolidated under `/analyze`**: previously both `/analyze` and `/implement` could write plans, producing plans of two provenances with no way to tell which was authoritative
  - `/analyze` is now the only plan author. Every run produces a complete plan set: `<session-id>_code_analyzer.md`, `<SLUG>_PLAN.md`, and `.workflows/plan/<slug>/phase-{N}.md`, in a worktree it cuts
  - `/implement -f <SLUG>_PLAN.md` executes only. Handed an analysis document it refuses and names `/analyze`
  - `/do <TaskID>` adopts an existing plan file, builds a routing brief from the task text for EASY/NORMAL without one, and **refuses a HARD task with no plan file**
  - Plans are adopted, never regenerated — otherwise reconciliation is silently discarded

### Added
- **Skills: a third artifact type**: `skills/<name>/SKILL.md` directories, auto-discovered by Claude Code from their `description` trigger and deployed by `sync.sh` alongside commands and agents
  - Each skill is a directory so it can ship supporting assets (templates, Python helpers, fonts) beside its `SKILL.md`

- **New Skills**:
  - `task`: drives task cards on GitHub Projects (personal repos) or GitLab Issues (work repos) — claims the card on fetch, designs and plans autonomously, and runs unattended end to end. On GitHub it works in a fresh worktree off `origin/main`, opens a linked PR, gates on the repo's CI, resolves conflicts against parallel sessions, and merges itself. Handles the reopen loop when a card comes back with a bug report.
  - `create-task`: a front door for the board, capturing a card without derailing the current work — `gh issue create` alone misses the project board
  - `sync-todos-into-gitlab-board`: mirrors `.workflows/todos.md` onto a GitLab issue board, one issue per live task in the column its stage names, repairing non-canonical TaskIDs first
  - `confluence-writer`: publishes correctly-formatted documents to Confluence Server/DC and Cloud
  - `confluence-reader`: reads login-walled Confluence pages as text plus inline images
  - `issue-ticket-reader`: reads Jira tickets — description, comments, links, subtasks, and every attachment downloaded locally
  - `update-ats-cv`: rebuilds an ATS resume PDF from a YAML content model with millimetre-level layout control and a guaranteed page count
  - `reap-orphaned-blobs`: garbage-collects unreferenced Vercel Blob objects for Run Insights

- **`/dbg` Command**: batch Go debugging with Delve
  - Vendored helper scripts `cmd/dlv/dlv_core.sh`, `dlv_test.sh`, `dlv_trace.sh`
  - Postmortem on Delve setup and DWARFv5 compatibility

- **`/token-maxxing` and `/token-maxxing-update-docs` Commands**: deliberately high-token work sessions with an achievement-first session doc and index

- **Roadmap Mode for `/analyze`**: decomposes work into phases and dispatches every `phase-planner` in a single message so they plan concurrently
  - Each planner declares an **Interface Contract** (deletes / renames / creates / requires) so conflicts can be reconciled mechanically
  - A single `plan-reconciler` then edits the plan files in place to remove cross-phase conflicts

- **Real Agent Files**: the five in-spec `/do` subagents were promoted to `agents/*.md` — `task-locator`, `context-loader`, `plan-generator`, `completion-handler`, `readme-updater` — joined by `phase-planner` and `plan-reconciler`

- **CLAUDE.md**: repository guidance covering the three artifact types, the `.workflows/` contract, and the subagent pipeline invariants

- **remove_non_commands.sh**: cleanup script that strips clutter from `~/.claude/commands`

- **`/up-version` step 8a**: the changelog link reference definition check, the step that silently gets missed

### Changed
- **`/implement` reuses the shared `/do` agents** for the completion workflow instead of carrying its own copies

- **GitLab boards treat Completed as closed**: moving a card to Completed closes the issue, so the team stops seeing it

- **README**: rewritten around the three artifact types, with user-facing indexes for Commands, Agents, and Skills

### Fixed
- **remove-non-commands**: eliminated shadow `.subagents/` and `.workflows/` files and added safety guards
- **`task`**: a merge now closes the card instead of the session fighting GitHub over its state
- **`sync-todos-into-gitlab-board`**: enforces one TaskID to one card, adds an `audit` subcommand, treats `todos.md` as primary across both sections, and guards against a large blast radius
- **`update-ats-cv`**: autofit no longer inflates gaps, and negative gaps are rejected

## [1.1.0] - 2026-02-25

### Added
- **Subagent-based Architecture for /do and /implement**: Complete redesign with context isolation
  - Task Locator, Context Loader, Plan Generator, and Completion Handler subagents
  - Improved task execution with dedicated context management
  - Better error handling and task tracking

- **New Commands**:
  - `/postmortem`: Session problem documentation with TaskID integration
  - `/reorganize-todos`: Task organization with automatic completed tasks management
  - `/analyze-package`: Package analysis command
  - `/analyze`: Code archaeology and analysis command
  - `/update-readme`: Automated README updates
  - `/update-todos`: Task list management command

- **Difficulty Classification System**: Automatic HARD task branch management
  - P1/P2/P3 priority system with difficulty indicators
  - Automatic branch creation for complex tasks

- **TaskID System**: Comprehensive task tracking with unique identifiers
  - Enforced uniqueness and 4-section structure
  - Completed tasks separation and archive management

- **Pusher Agent**: Specialized git commit and push operations

- **Sync Script**: Repository synchronization utility with portability fixes

### Changed
- **Repository Reorganization**: Improved directory structure
  - Moved plan files to dedicated plan directory
  - Moved push.md to agents/pusher.md
  - Added .workflows/todos.md for workflow tracking

- **Enhanced Documentation**:
  - Comprehensive README updates with 487 new lines
  - Detailed command documentation for all new commands
  - Interactive clarification guidance for confusion handling

### Fixed
- **sync.sh**: Fixed dirname command syntax for portability across shell implementations

### Removed
- **install.sh**: Replaced with sync.sh for improved workflow

## [1.0.0] - 2025-09-14

### Added
- **Installation script (install.sh)**: Automated setup script for easy installation with symlink management
  - Creates symlink from `~/.claude/commands` to repository directory
  - Handles backup of existing commands directory with timestamp
  - Validates Claude CLI installation and provides setup guidance
  - Lists available commands after successful installation
  - Includes comprehensive error handling and user feedback

- **Comprehensive README.md**: Complete project documentation and usage guide
  - Detailed installation instructions with both automated and manual options
  - Complete command descriptions with usage examples and use cases
  - Project benefits and feature highlights
  - Contributing guidelines and development workflow
  - Professional formatting with clear sections and visual elements

- **Custom Claude Commands**: Two powerful workflow automation commands
  - `/push`: Intelligent git workflow automation with AI-powered commit messages
  - `/up-version`: Automated semantic versioning and changelog maintenance

### Technical Details
- Total additions: 186 lines of code across 2 new files
- Repository structure established for command management
- Symlink-based installation system for seamless updates
- Keep a Changelog format compliance for version tracking

### Project Milestone
This represents the initial release of the Claude Commands Collection, providing a complete foundation for custom Claude Code command management with professional documentation and automated installation.

[4.3.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v4.3.0
[4.2.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v4.2.0
[4.1.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v4.1.0
[4.0.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v4.0.0
[3.0.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v3.0.0
[2.0.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v2.0.0
[1.1.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v1.1.0
[1.0.0]: https://github.com/miftahulmahfuzh/claude-commands/releases/tag/v1.0.0
