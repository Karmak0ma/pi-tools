# Herdr execution backend for subagents-vflo

## Goal

When the parent pi session runs inside a [Herdr](https://herdr) workspace, spawned
subagents should open as real pi sessions in new Herdr panes instead of the
extension's RPC-runner + inspector flow. Result delivery, lifecycle semantics,
and cleanup stay equivalent across both backends. The explicit lifecycle and
final-output rules below also prevent a turn-level abort from being treated as
a task failure outside Herdr.

## Why a backend abstraction

`runChild()` in `src/runner.ts` already implements one complete execution model:
spawn headless pi in RPC mode, drive it over stdin/stdout, resolve on first
settled turn, close stdin, parse exit. A Herdr subagent is a *different*
execution model (interactive TUI in a pane, session JSONL as the observation
surface, no process handle) but the *same* contract:

```ts
interface SubagentBackend {
  spawn(spec: SubagentSpec): Promise<SubagentHandle>
}
```

`SubagentHandle` is the exact seam the existing code consumes:

```ts
interface SubagentHandle {
  result: Promise<ChildRunResult>       // resolves once per request, terminal semantics
  resume?: (spec: SubagentSpec) => Promise<SubagentHandle> // optional live conversation capability
  control?: SubagentProcessControl      // sendMessage / abort; undefined for refused spawns
  process?: ChildProcess                // RPC backend only; Herdr children have no process handle
}
```

`index.ts` keeps its orchestration; it calls `backend.spawn(spec)` and consumes
the handle. The old `onProcessReady`/`onProcessExit` callbacks are replaced by
handle attachment plus post-result cleanup. Backends are chosen once per
runtime by `createBackend()` using `selectBackendKind()`.

## Continuing a completed request

The task manager owns request IDs, the latest-successful-ID rule and the
one-active-request conversation lock. The Herdr backend owns live pane identity.
A completed handle retains a `resume` capability bound only to the original
pane ID, agent name and private session directory; no old task callbacks,
watchers or timers stay active between requests.

On `subagent_continue`, the manager supplies fresh request callbacks and signal
through that capability rather than calling `spawn` unconditionally:

1. Query the original pane. Only confirmed `gone` permits a new pane. That
   replacement forks the last frozen successful history into its own writable
   session, with the same resolved agent configuration as before.
2. For an open pane, query its original named agent. Its returned `pane_id`
   must still match, and Pi's lifecycle hook must report `idle`/`done`.
   Busy, blocked, unknown or replaced children and transport failures return
   an error without creating or closing a pane. If the hook reports a session
   path outside the watched directory (for example after `/resume`), refuse
   rather than watch the wrong conversation.
3. Capture current byte offsets for the session directory **before** typing
   the new prompt. The new monitor starts from these offsets. Existing messages,
   including manual activity since completion, remain in the live child's
   context but cannot settle the new request or inflate its usage.
4. Submit the normal prompt to the same agent. Create a fresh per-request
   monitor and result promise, retaining the same `resume` capability for
   the next completed ID. No Pi process or session file is forked on reuse.

A rejected reuse prompt does not run new-pane startup cleanup: the existing
pane may contain user work. Once accepted, the ordinary monitor rules still
apply. A parent pause of a *running* request leaves the pane open and idle
(see "Pause is the default stop" below); a kill (explicit, escalated, or
session shutdown) stops the child and all its descendant subagents (see
"Kill terminates the pane tree" below) and closes their panes. Normal
completion leaves an already-completed pane open. Fallback settlement also closes a child whose
idle state could not be confirmed. A later continuation can then restore the saved successful
history in a replacement.
Herdr does not offer an atomic reservation against human terminal input, so
the user must not submit manual work while the parent submits a follow-up.
The default RPC backend has no live capability and continues through a private
history fork as before. Blocking and async calls share all these rules.

## How the parent observes a Herdr child

There is **no RPC channel** — the child is an interactive TUI in a pane. Herdr's
own `idle`/`done` status alone is not authoritative for delegated-task
completion (it is a UI-seen state, not task semantics); it is used only to
confirm that a run which already wrote a `stop` turn has settled (see step 2). The Herdr agents view can still show
accurate per-pane symbols when the managed lifecycle integration is loaded:

- The child argv keeps `--no-extensions` so unrelated parent extensions do not
  leak into an isolated child session.
- The Herdr backend resolves
  `PI_CODING_AGENT_DIR/extensions/herdr-agent-state.ts` (including Pi's
  `~/...` expansion), or the default `~/.pi/agent/extensions/herdr-agent-state.ts`,
  and adds that one file with `-e` when it is a regular file. Relative override
  paths are resolved against the child cwd, matching the Pi process in the new
  pane. A configured symlink to the same file is detected by canonical path and
  is not loaded twice.
- The integration reports Pi lifecycle events to Herdr's `pane.report_agent`
  endpoint. Herdr then uses lifecycle-hook authority for `working`, `idle`, and
  `blocked` symbols instead of screen-text fallback. If the optional file is
  absent, the child still starts and Herdr falls back to its screen detection;
  that fallback may misclassify a working Pi TUI as idle.

The authoritative observation surface for task completion remains the child's
**session JSONL**, which pi appends to on every `message_end`:

1. Parent passes its project-specific `ctx.sessionManager.getSessionDir()` to
   the backend. The backend creates a fresh child directory (`mkdtemp
   <parent-session-dir>/pi-subagent-*`) and passes it to the child via
   `--session-dir`. Session files land there either flat or below Pi's
   working-directory-derived folders. The watcher scans those ordinary folders
   recursively but prunes nested `pi-subagent-*` roots, which belong to
   descendants and are separate result channels. This keeps each watcher
   isolated while placing persistent child history below the same Pi session
   storage tree as the parent.
   In-memory or unavailable parent session directories fall back to
   `/tmp/pi-subagent-*`. Child histories are intentionally retained for
   inspection; cleanup is manual rather than automatic.
2. A `SessionWatcher` (fs.watch on the dir + read-from-offset with torn-line
   buffering) parses assistant messages:
   - `stopReason: "toolUse"` → turn continues (working)
   - `stopReason: "stop"` + non-empty text → **task completed** → result text =
     the text from this final normal stop message. Text from earlier turns is
     not concatenated into the result. The completion is first only
     *pending*: an extension may return `continue: true` from `turn_end`
     (claude-tool-repair does this after it stops a leaked text tool call), so
     the same run makes another model request after the `stop` entry.
     Completing at once gave the parent an unfinished answer. The task
     completes when a later pane poll sees Herdr `idle`/`done` (the lifecycle
     hook reports idle only on Pi's `agent_settled`). A later assistant
     message or parent prompt cancels the pending state; a later `stop`
     arms it again with the new text. If no idle/done status ever arrives and
     no `custom_message`/user/`context_edit` entry follows the `stop`, a
     fallback timer (120s) completes the task, so a lost hook report cannot
     hang the parent. Such an entry disarms only that timer, because the
     model may think for minutes before its next entry. When the fallback
     settles the task, the backend also closes the pane (see step 4).
   - `stopReason: "aborted"` → turn interrupted: the task enters the
     non-terminal `interrupted` lifecycle; pane/session/watchers stay alive for
     manual steering and the parent request remains pending.
   - `stopReason: "error"` → child turn enters `waiting` and FAILURE becomes
     pending, with the same rules as a pending completion. Pi retries
     transient provider errors inside the same run: it writes a
     `context_edit` entry (hiding the failed attempt from the model), waits
     with backoff, and asks the model again, with no `agent_settled` in
     between. So the task fails only on Herdr `idle`/`done` (retries spent);
     a later assistant message cancels the pending failure. Fallback timer:
     120s (`errorSettleGraceMs`).
3. Pane death (via `herdr pane get` polling — JSON `pane_not_found` error) is
   a task-level terminal event, not another turn interruption:
   - last was `stop`/completed → completed (the session watcher wins the exit race)
   - last was `aborted` → `closed` (interrupted, then pane closed)
   - last was `error` → `failed`
   - nothing/mid-turn → `closed` ("pane closed before completing")
   - explicit parent-requested abort (`control.abort()`) → `closed`, never
     success; the monitor detaches without closing the already-started pane.
     Parent tool-signal cancellation follows the same rule.
4. Fallback settle closes the pane. When a fallback timer (step 2) settles
   the task, Herdr never confirmed that the child is idle, so the child may
   still be running. The backend settles with the pending outcome first,
   then runs `herdr pane close` (best effort). Closing the pane sends SIGHUP;
   pi then kills the bash processes it tracks, stops any retry, and exits.
   Only processes that a command deliberately detached (`setsid`, `nohup`,
   daemons) survive. The session JSONL stays on disk.
   Why: an earlier 30s error grace failed a task while pi's retry was still
   running. The parent started a replacement child, and the unwatched first
   child kept editing the same files for hours. Losing the pane view is a
   much smaller cost than two children changing the same work tree.
5. Startup failures are caught synchronously: `pane split` /
   `agent start` / the readiness gate (see "Initial-prompt readiness") /
   initial `agent prompt` reject → spawn rejects → task error. A startup
   command failure may leave a pane behind → parent closes it (`herdr pane close`),
   best effort.
6. After the initial prompt is accepted, the monitor waits for Herdr to report
   `working` or `blocked`. If neither that state nor an assistant session
   message appears within the startup-activity deadline (30s by default),
   the task fails with a specific startup-timeout message; no corrective key
   is sent. The failed startup closes the pane best effort so a child that
   never began is not left running after the parent gives up. The timeout
   applies after the CLI calls return; each Herdr command's own timeout remains
   the authority while that command is in flight.

This keeps Herdr's status as a *hint* (never a completion signal) and the
JSONL plus the monitor's explicit lifecycle as the source of truth. A
turn-generation guard rejects a delayed pane observation from an older turn
when new guidance has already started a newer one.

## Turn lifecycle vs task lifecycle

- **Turn** = one assistant pass; observed per assistant message in JSONL.
- **Conversation** = the child session, which can outlive several completed requests.
- **Task** = one delegated request, potentially containing several turns. Its explicit lifecycle is
  `starting | running | waiting | interrupted | completed | failed | closed`.
  Only `completed`, `failed`, and `closed` are terminal.

An interrupted (`stopReason: "aborted"`) turn changes only the current-turn
state. The child stays alive; the user can type into the same pane; a later
normal turn changes the task back to `running` and can still complete it. The
parent receives no result while the task is `interrupted`. Manual intervention
never disables automatic completion — the final result is selected from the
later normal `stop` message, not from the interrupted assistant text.

The existing `TaskStatus` values remain the inspector/UI compatibility layer:
an alive interrupted task is still displayed as `running` so steering remains
available. The lifecycle field carries the finer distinction used by result
classification.

## Process control mapping

| Parent API        | Default backend              | Herdr backend                          |
| ----------------- | ---------------------------- | -------------------------------------- |
| `sendMessage`     | RPC `prompt` over stdin      | `herdr agent prompt <name> <text>`     |
| `abort("pause")`  | RPC `abort`; kill on timeout | `pane send-keys <pane> esc`; wait for idle; kill on timeout |
| `abort("kill")`   | SIGTERM → SIGKILL            | Close the pane tree and verify (`pane-tree.ts`) |
| killAll           | SIGTERM → SIGKILL            | `abort("kill")` of running children; idle panes stay |
| handle `close`    | (nothing outlives the run)   | Close an idle (completed/paused) pane tree on request |

## Verifying against reality

- `docs/smoke-herdr-cli.mjs` (run from inside a Herdr pane) exercises the
  exact argv sequences against the real binary: split, zoom/focus the new pane
  (the backend itself no longer zooms on spawn; the zoom handoff still does),
  pi agent start, pane state, close + not-found classification. One live model call.
- `src/session-fixture.test.ts` replays a real captured session file
  (`src/fixtures/real-pi-session.jsonl`, one real entry per stopReason) through
  the watcher and the monitor, pinning the JSONL contract against real data.

## Environment rules

- Children inherit the parent env minus `PI_SESSION_FILE` (unchanged), plus
  `PI_SUBAGENTS_VFLO_DEPTH=<depth+1>` (nesting guard unchanged). The session
  directory is passed explicitly from the parent session manager; it is not
  inferred from inherited session metadata.
- In Herdr, depth is additionally injected with `--env` so the *pane shell*
  carries it; the pi process inherits it from the pane.
- Herdr child startup retains `--no-extensions` and explicitly adds the
  optional managed lifecycle extension described above. Missing integration
  files are ignored so Herdr support cannot turn a valid child spawn into a
  startup error.
- Herdr detection lives in `src/herdr.ts` (`isHerdrEnvironment()`,
  `herdrContextFromEnv()`) and nowhere else.

## Herdr CLI facts (live-verified against Herdr 0.9.0 unless noted)

- `herdr pane split --current --direction right --ratio 0.5 --cwd <dir>
  --no-focus --env K=V` → `{result:{pane:{pane_id,...}}}`. `--no-focus` keeps
  the split itself from changing focus. New pane gets its own `HERDR_PANE_ID`,
  so `--current` inside a child pane anchors correctly for recursive grandchild
  spawns.
- The current Herdr CLI reference documents `herdr pane zoom <pane-id> --on`
  to zoom that pane to full-screen. The `--on` mode is idempotent, and zoom
  focuses the target pane. Herdr has no zoom without focus. For this reason
  a spawn does NOT zoom the new pane: a spawn must never take keyboard focus
  away from the pane the user is typing in. The new pane appears as a split
  next to the parent, and the user zooms it by hand to watch it.
- Closing a zoomed pane clears the tab's zoom (live-verified on 0.9.5: layout
  `zoomed` becomes false and focus moves to the tab's first pane). The
  `ZoomHandoff` watcher (`src/zoom-handoff.ts`) re-zooms the next tracked
  subagent. This applies only when the user zoomed the closed pane. It uses `herdr pane list` (one call per tick; `focused` marks the
  only pane that can be zoomed) and `herdr pane layout --pane <id>` (`zoomed`
  plus `focused_pane_id`). It is separate from the child monitor because the
  monitor stops at task completion while the pane stays open. Polling was
  chosen over the socket event stream (`pane.closed`) for simplicity; the cost
  is up to one interval of split-view flash.
- `herdr agent start <name> --kind pi --pane <id> -- <pi args...>` waits until
  the pi TUI is detected (`interactive_ready`). Name rules:
  `[a-z][a-z0-9_-]{0,31}`, unique among live agents. On `agent_not_ready` the
  name stays reserved. **"Ready" does not mean Pi takes input**: see
  "Initial-prompt readiness".
- `herdr agent wait <name|pane> --until <status> --timeout <ms>` waits for
  an observed agent state (`idle`, `working`, `blocked`, `done`, or
  `unknown`). It matches the status only, so it also accepts Herdr's fallback
  guess. The backend uses `--until idle` only as the fallback readiness gate
  for children without the managed lifecycle hook.
- `herdr agent get <name>` → `{result:{agent:{agent_status, ...}}}`. While Herdr
  guesses the state, `screen_detection_skipped` and `agent_session` are
  absent, and `herdr agent explain <name>` shows
  `fallback_reason: default_known_agent_idle_fallback`. When the lifecycle
  hook owns the state, `screen_detection_skipped: true` and `agent_session`
  are present, and `explain` shows
  `screen_detection_skip_reason: full_lifecycle_hook_authority`. These fields
  are not a documented Herdr contract; `docs/smoke-herdr-cli.mjs` checks them.
- `herdr agent prompt <name|pane> <text>` types the text (bracketed paste) and
  presses Enter; it is used in fire-and-forget mode and fails with
  `agent_blocked` if the child sits at a dialog. The backend does not use
  `agent prompt --wait`: its fixed 5s submission observation can race Pi's
  startup handshake.
- `herdr pane get <id>` → `{result:{pane:...}}` or `{error:{code:"pane_not_found"}}`.
- `herdr pane close <id>` kills the process inside the pane.
- Server errors: JSON envelope `{error:{code,message}}`, exit 1; usage errors
  exit 2 as plain text. **The stream is version-dependent**: 0.8.2 was
  documented as stdout, while 0.9.0 writes the envelope to stderr and leaves
  stdout empty (`herdr pane get bogus:pane` → empty stdout, envelope on
  stderr). `parseCliResult()` searches both streams line by line, so no
  caller depends on the stream. It must stay that way: parsing stdout only
  made every error lose its `herdrCode`, which silently disabled pane-death
  classification and turned a recoverable startup condition into a hard
  subagent spawn failure, while the unit tests stayed green because their
  fakes fed envelopes on stdout.

## Initial-prompt readiness and startup deadline

The first task prompt is typed into the child's terminal by
`herdr agent prompt` (bracketed paste, then Enter as a separate write about
300ms later). This only works if Pi's editor already takes input. The
backend must therefore know when Pi is ready, and Herdr's "ready" and
`idle` do not tell it that (see the investigation below).

The startup sequence in `src/herdr-backend.ts` is:

1. `agent start` waits for Herdr to detect an interactive Pi process. This is
   NOT proof that Pi takes input.
2. The readiness gate (`startHerdrAgent`):
   - **With the managed lifecycle hook** (the normal case): poll
     `herdr agent get <name>` every 250ms (`waitForLifecycleHookIdle`) until
     `screen_detection_skipped === true` (the hook owns the state) AND
     `agent_status === "idle"`. The hook sends its first report from Pi's
     `session_start` event. Pi emits `session_start` only after it replaces
     its startup submit handler with the real one, so a hook-owned `idle`
     proves that Enter submits.
   - **Without the hook** (the file is not installed): `agent wait <name>
     --until idle`. This is the old gate. It can still lose the first prompt
     on a slow start, because there is no reliable readiness signal without
     the hook.

   The `agentStartTimeoutMs` setting (60s by default) is one combined budget
   for `agent start` plus the gate. The gate gets only the time left. If the
   hook never reports idle in time, the spawn rejects with
   `Subagent readiness timed out for Herdr agent <name> in pane <pane>: Pi's
   lifecycle hook did not report idle within ...ms (last seen: hook authority
   <bool>, status <status>)` and the pane is closed.
3. `agent prompt <name> <task>` submits the task in fire-and-forget mode.
   The session JSONL remains the authority for the task's result.
4. `HerdrChildMonitor` starts a one-shot startup-activity deadline (30 seconds
   by default). The first observed `working` or `blocked` Herdr state, or any
   assistant session message, cancels that deadline. If neither appears, the
   child result fails with a specific message naming the Herdr agent and pane:
   `Subagent startup timed out for Herdr agent <name> in pane <pane>: did not
   observe working or blocked state after the initial prompt within ...ms`.
   The monitor stops and failed-startup cleanup closes the pane best effort.

The deadline is a notification/backstop, not a recovery attempt. It prevents
a prompt that never starts from leaving the parent request pending forever,
while keeping Herdr status separate from task completion: only a normal
`stop` message in the session JSONL can complete the delegated task (Herdr
status only confirms that the run settled after it).

The backend deliberately does **not** use Herdr's confirmed
`agent prompt --wait` mode. Herdr has a fixed 5-second observation window for
that mode, and a stall response does not prove whether the text was
submitted. It also does not send a corrective Enter: the investigation below
shows the root cause is sending too early, and a blind Enter would only hide
that.

### Investigation: "did not observe working or blocked state" (2026-09)

**Symptom.** Sometimes a spawn failed after about 36s with the startup-timeout
message above. The child pane showed the task text in Pi's editor, not
submitted, as if Enter was never pressed. A retry of the same task a few
minutes later succeeded.

**Pattern in the session logs.** The failures came after a long idle period,
and the whole batch failed together (for example 0 of 4 `build` children).
Total time was about 6s of startup plus the 30s deadline.

**Earlier explanations that were wrong or incomplete.**

- "Pi's kitty-keyboard capability query swallows the Enter." This was the
  reason the idle gate was added. The gate did not stop the failures, because
  it passes on the same fallback guess (below).
- A blind corrective Enter, `agent prompt --wait`, the task as an argv
  positional, and the task as an `@file` positional were tried or rejected
  earlier (see this section and "Rejected alternative" below).

**Root cause (reproduced on demand).**

1. Before Pi's lifecycle hook reports anything, Herdr has no real state for
   the agent. For a known agent kind it then says `idle` from a guess:
   `herdr agent explain` shows
   `fallback_reason: default_known_agent_idle_fallback`. A Pi started with
   `--no-extensions` and no hook is still reported "ready" and `idle`
   after about 5s.
2. `herdr agent start` returns "ready" on that guess about 3.9s after
   launch, whether or not Pi has finished loading. `agent wait --until idle`
   then returns within milliseconds, also on the guess.
3. Pi loads all its extensions before it takes terminal input, and installs
   its real submit handler only after that. (While it starts, Pi's editor
   uses a startup submit handler that keeps the text and shows "Startup is
   still in progress".) On a warm start this is done before 3.9s. On a cold
   start (cold disk cache, several children each loading about a dozen
   extensions at the same time) it is not.
4. The prompt is typed while Pi is still loading. The text reaches the
   editor, but the Enter never submits it. The most likely mechanism: the
   terminal changes the carriage return to a line feed before Pi takes
   control of input, and Pi's editor inserts a line feed as a new line.
   The editor shows a blank line after the text, which agrees with this. The
   fix does not depend on this detail.
5. Pi then sits idle with the text in its editor, and the 30s startup
   deadline fails the task.

**Reproduction.** A child extension that blocks Pi's load for 6-8s
(`Atomics.wait` at module load), then the old sequence `agent start` →
`agent wait --until idle` → `agent prompt "/hotkeys"`: 3 of 3 runs left
`/hotkeys` in the editor. At send time `agent get` showed
`screen_detection_skipped: null` and no `agent_session`.

**Fix verification.**

- The same slow start with the hook-authority gate: 3 of 3 submitted. The gate
  opened at 6.6-8.6s instead of 3.9s.
- The real backend (`createHerdrBackend` with `HerdrCli`) against real Herdr
  with an 8s slow load: 2 of 2 tasks (multi-line text) were submitted at about
  8.85s and completed.
- Unit tests pin the gate: the fallback guess and a hook-owned non-idle state
  do not open it; a hook that never takes over fails the spawn and closes the
  pane; without the hook, the old `idle` wait is used.

**Alternatives considered for the fix.**

- *Chosen: gate on hook authority.* The smallest change that removes the
  cause. The risk is that `screen_detection_skipped` is not a documented
  Herdr contract. The check is strict (`=== true`), so if Herdr renames the
  field, every hooked spawn fails with a clear readiness timeout instead of
  losing its prompt without a sign. `docs/smoke-herdr-cli.mjs` checks the
  field against the real binary.
- *A child-side ready file.* A small child extension writes a file on
  `session_start` and the parent waits for it. This does not depend on
  Herdr fields, but it adds a second handshake. It is the fallback plan if
  Herdr changes the field.
- *Deliver the task inside Pi* (a child extension reads a task file and calls
  `pi.sendUserMessage`). No key presses at all; a prototype worked. It needs
  a parent→child file handshake after `agent start`, because `agent start`
  blocks until the agent is idle, and a child that starts its own turn at
  startup would hold `agent start` for the whole turn. This is the most
  robust option, but it is more code than the problem needs now.
- *State-checked Enter retry.* Rejected: it hides the cause, and the stray
  line feed stays in the task text.

### Rejected alternative: task text via argv

An earlier version of this work moved the task into pi's own CLI argv instead
of waiting for idle before using a normal prompt: pi's `[messages...]` positional
(`pi [options] [--] [messages...]`, documented in pi's `usage.md`) is
submitted automatically once the TUI is ready, entirely inside pi's own
process, so no typed keystrokes would ever cross the pty for the first
prompt — removing the race by construction rather than recovering from it.

This was rejected after live testing against the real binary: Herdr rejects
any `agent start` argv value containing a newline with
`invalid_agent_argument: agent arguments cannot be encoded safely for the
target shell`, before the child ever starts. (Shell metacharacters —
backtics, `$(...)`, quotes, pipes, semicolons — are all safely escaped;
only embedded newlines are rejected outright.) Real subagent task
descriptions are routinely multi-line, so this would have traded a rare
"prompt sits unsent" bug for a much more common "subagent refuses to start"
bug. A `@file`-based variant (writing the task to a temp file, passing
`@path` as the positional, reusing the same mechanism as
`--append-system-prompt`) was also verified live to handle arbitrary content
including newlines, but it changes what the model sees: pi wraps file
content as `<file name="...">...</file>` in the first message instead of
delivering it as a plain instruction, a real framing change from how the RPC
backend (`src/runner.ts`, `sendCommand(taskText, "prompt")`) delivers the
same task today. The readiness-gate plus startup-deadline approach was chosen
instead because it preserves that plain-message framing and every task shape
(including multi-line and arbitrary-content tasks) with no new argv-encoding
constraints.

## Non-goals

- No workflow-specific concepts; the backend knows nothing about tasks beyond
  the spec/handle contract.
- No reimplementation of the inspector; `/subagents` and Ctrl+Down keep working
  for RPC instances. Herdr instances appear in tracker state and therefore in
  the inspector list (abort and steering work through their control; the pane
  itself is the primary live view).
- No `subagent_done` protocol in this iteration: the JSONL watcher already
  implements automatic completion for the normal path (an interrupted turn
  followed by a later normal settle completes the task), and persistent or
  interactive children are terminated by pane death semantics. The
  `SubagentSpec.onEvent` channel is the natural seam if a child→parent
  completion signal is ever added.

## Known limitations

- **Inspector abort during startup.** Parent Escape (the tool signal) is
  honored mid-spawn — the backend checks it after every top-level startup
  step (split, start) and closes any half-created pane — but an abort
  from the inspector's `x` key during the multi-second Herdr startup window
  (split → start → prompt) can only mark the instance aborted; the spawn may
  still finish and later complete. The RPC backend has the same race with a
  much smaller window.
- **The readiness gate depends on an undocumented Herdr field.** The
  hook-authority gate reads `screen_detection_skipped` from `agent get`
  (verified on 0.9.0). If Herdr renames or removes it, every spawn with the
  managed hook fails with `Subagent readiness timed out ... hook authority
  false`. Run `docs/smoke-herdr-cli.mjs` after a Herdr upgrade.
- **Without the managed hook, the first prompt can still be lost.** The
  fallback gate (`agent wait --until idle`) accepts Herdr's idle guess, so a
  slow Pi start can leave the task unsubmitted in the editor. The startup
  activity deadline then reports it. Install
  `~/.pi/agent/extensions/herdr-agent-state.ts` to avoid this.
- **Requires a Herdr version with `pane zoom --on`, `agent get`, and
  `agent wait`.** `agent get` and `agent wait` were verified against 0.9.0;
  pane zoom is documented by the current CLI reference. There is no runtime
  feature detection or version check; an older Herdr that lacks a command fails
  startup, and the backend closes the leftover pane.
- **Managed hook load is part of startup.** The resolver skips an absent hook,
  but Pi treats an explicit `-e` path that disappears or fails to load as a
  startup error. The backend surfaces that error and closes the pane instead
  of silently launching a child with inaccurate status; this protects against
  hiding a broken or version-incompatible Pi installation.
- **Agent prompt rides in argv.** `herdr agent prompt` passes the task text
  as a single argv; extremely large task texts are bounded by ARG_MAX.
- **Pane death is not classified as crash vs user-kill.** Both resolve as a
  terminal `closed`/`failed` result (never success); an interrupted-last-turn
  resolves as `closed` rather than as a successful result.
- **Unreachable Herdr server.** After 3 consecutive pane-poll failures the
  monitor settles the task as an error rather than wedge forever.
- The golden fixture `src/fixtures/real-pi-session.jsonl` (real entries,
  strings truncated) pins the JSONL contract; regenerate it from live sessions
  if pi's on-disk format changes.

## Pause is the default stop

Killing a cancelled child lost its work: the pane, the pi process and its
in-memory state (its own subagent task ids, background jobs) were gone, and a
cancelled task could not be continued. The user wanted to stop a parent (for
example with Escape on a blocking subagent call), keep working with it, and
later resume the children. So every parent stop now has a mode
(`CancelMode` in `src/types.ts`), carried as the abort reason
(`SubagentCancelReason`) on the task's own signal. An abort without that
reason means kill (unknown intent = stop everything).

- Pause = press Escape in the child (Herdr: `pane send-keys <pane> esc`; RPC:
  the `abort` command). Pi aborts the turn, and a blocking subagent tool call
  inside it is aborted too, which pauses that child's children through the
  same code path, one level at a time. Pi awaits the tool call before it ends
  the turn, so a level becomes idle only after the levels below it stopped.
- The Herdr monitor waits for Herdr's `idle`/`done` status (Pi's lifecycle
  hook reports it on `agent_settled`, which Pi also emits after an aborted
  run). Escape is pressed again every 2s while the child stays busy (one
  press may only close a dialog); never twice inside Pi's double-Escape
  window, so the tree view cannot open.
- Outcomes: a "stop" that was already pending is delivered as the real
  result; a pending error as the failure; otherwise a paused result whose
  continuation boundary is the full session file. The manager saves the
  snapshot and the task becomes the conversation's latest id, so
  `subagent_continue` reuses the idle pane (or a replacement from the
  snapshot if the pane is gone).
- A pause before any activity is a kill: Escape could reach a prompt that Pi
  has not started yet, and nothing of value exists then.
- Escalation: the pause budget is `pauseTimeoutForChild()` =
  `15s + levelsBelow × (15s + kill time)`; a later kill request escalates at
  once. Both end in the pane-tree kill below.

## Kill terminates the pane tree

A Herdr child is a separate `pi` process in its own pane; its parent process
is the pane shell, and nested subagents are spawned by the child pi into more
panes. Detaching (the former abort) or signalling a process parent therefore
never stopped the tree, and cancelled work kept editing the shared worktree.

- Every Herdr spawn writes `.herdr-pane` (its pane id) into its private
  session dir right after the split. A child pi stores its session below the
  `--session-dir` it was given, and its own subagents create `pi-subagent-*`
  dirs below that, so the panes owned by a task are exactly the markers in
  its directory subtree (symlinks are not followed). Nothing else is closed.
- `terminatePaneTree` closes the root pane first (so it cannot spawn more),
  rescans until no unseen descendant appears, then closes descendants deepest
  first. Each close is repeated and verified with `pane get` until the pane
  is gone or the budget (`terminationTimeoutMs`, 20s) runs out. Herdr's pane
  close hangs up the pane process, which lets pi shut down gracefully.
- The task settles only after this finishes. Failures set
  `ChildRunResult.terminationError`; the manager then reports that
  termination FAILED rather than a clean cancel.
- A confirmed kill is continuable. The manager saves the history up to the
  last complete JSONL line (the kill can land mid-write); the cut turn is
  safe to replay because pi-ai `transformMessages` skips assistant messages
  that ended `aborted`/`error` and gives orphaned tool calls a synthetic
  "No result provided" result. The pane is gone, so `subagent_continue`
  takes the existing "pane gone" path and spawns a replacement from the
  snapshot. The terminate step therefore reports the session file even when
  no assistant entry was seen yet. A kill with `terminationError` is not
  continuable: the old child may still run, and a second one would race it.
- `resetSession` (session shutdown/switch) awaits all task results after
  aborting, so the parent does not exit before panes are closed.
- Limits: the Herdr CLI exposes no pid to signal, so there is no
  SIGTERM/SIGKILL step; a descendant is unreachable if its session dir is not
  under its ancestor's (parent session dir unavailable, `/tmp` fallback) or
  its pane id was reused.
- `herdr pane send-keys` (used by pause) was not verified against a live
  server for its success output: pressing keys in a real pane was not safe
  while live sessions ran. The client therefore treats exit 0 as success and
  an error envelope or non-zero exit as failure; a failed press escalates the
  pause to a kill.
