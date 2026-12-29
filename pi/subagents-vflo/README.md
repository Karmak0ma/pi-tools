# subagents-vflo

A pi extension that enables delegating tasks to specialized subagents running in isolated subprocess contexts.

## Features

- **Multi-task execution** — Run up to 8 tasks in parallel (4 concurrent max)
- **Agent specialization** — Define custom agents with specific tools, models, and system prompts
- **Full isolation** — Each subagent runs in its own `pi` subprocess with no shared state
- **TUI Inspector** — Visual inspector mode to monitor subagent progress in real-time
- **Live streaming** — See subagent output as it's generated
- **Live usage header** — Track input, output, cached tokens, and context-window utilization while each subagent works
- **Persistent child history** — Store each child session as an isolated JSONL file below the parent Pi session directory
- **Context-preserving follow-ups** — Continue completed subagent conversations with blocking or async requests
- **Steering** — The parent model can tell a running background subagent something with `subagent_steer`. See [Steering a running subagent](#steering-a-running-subagent)
- **Pause or kill** — Stopping a subagent pauses it by default (its turn stops, its work is kept, `subagent_continue` resumes it); kill ends it and its nested subagents. See [Stopping subagents](#stopping-subagents-pause-or-kill)
- **Agent discovery** — Built-in, user, and project agents with clear override precedence
- **Child extension UI bridge** — Blocking RPC dialogs are presented as parent-side modals with FIFO ownership and fail-closed cancellation

## Installation

Add this extension to your pi configuration:

```json
{
  "extensions": ["./path/to/subagents-vflo/src"]
}
```

Or symlink/copy the directory into your pi extensions path.

## Usage

The extension registers a `subagent` tool that accepts a `tasks` array:

```json
{
  "tasks": [
    {
      "agent": "explore",
      "task": "Find all TypeScript files that import the database module",
      "model": "claude-sonnet-4-20250514",
      "cwd": "/path/to/project"
    },
    {
      "agent": "build",
      "task": "Add error handling to the auth middleware"
    }
  ]
}
```

### Task Fields

| Field | Required | Description |
|-------|----------|-------------|
| `agent` | Yes | Name of the agent to use (`explore`, `build`, or custom) |
| `task` | Yes | The prompt/instruction for the subagent |
| `model` | No | Override the model for this task |
| `cwd` | No | Working directory for the subagent |

### Steering a running subagent

`subagent_steer({ taskId, message })` tells a subagent something while it works,
such as a correction or a narrower goal. The subagent is not stopped: it reads
the message after its current tool calls and goes on with the same task, whose
result arrives as usual. The call returns at once.

- The parent model can only do this while no blocking call of its own waits, so
  it is for tasks started with `async: true`.
- A message is held while the subagent cannot take one, and sent when it works
  again: before it started (also in the queue), while its Herdr pane shows a
  dialog, and after you pressed Escape in its pane. A message from the parent
  never restarts a turn that you stopped there.
- A message counts as read when it is in the child's session. If the task ends
  before that, the result quotes it; `subagent_status` counts the unread ones.
- A message that cannot be delivered does not fail the task.

To steer one yourself, type in its Herdr pane, or use the inspector's message mode.

### Stopping subagents: pause or kill

There are two ways to stop a running subagent:

- **Pause (default).** The subagent's current turn is interrupted, as if you
  pressed Escape in it. Its process (Herdr: its pane) stays alive and idle
  with its whole history, and any nested subagent it was waiting on is paused
  the same way. The result says `paused` and names the task id; resume it with
  `subagent_continue`, blocking or (at the top level) `async: true`.
- **Kill.** The subagent and every nested subagent it started are ended
  (Herdr: their panes are closed). Files already written and the history on
  disk stay, but the processes and their in-memory state (for example the
  ids of their own subagents) are gone. A killed task can still be
  continued: `subagent_continue` starts a new process from its saved
  history. The interrupted tool call has no result in that history, and its
  nested subagents cannot be continued (their work must be started again).
  A kill whose termination failed cannot be continued, because the old
  process may still be running.

| Action | Effect |
|---|---|
| Escape on the parent while it waits on a blocking `subagent`/`subagent_continue` call | pause those tasks |
| `subagent_cancel({ ids })` | pause |
| `subagent_cancel({ ids, kill: true })` | kill; also closes an idle (completed or paused) subagent that is still open |
| inspector `x` / `X` | pause / kill |
| session shutdown or switch | kill the running ones; idle (completed, paused) panes stay open |
| Escape inside a child's own pane | interrupts only that child's turn; the parent keeps waiting |

A task is reported stopped only after the child stopped working. A pause that
does not take effect in time (a hung tool, a child that ignores Escape) is
escalated to a kill, and the result then says so. The pause budget grows with
the levels that can sit below the child, because each level must first pause
its own children.

Typical use: you press Escape on a parent that is waiting on a blocking
subagent call, give the parent new instructions, then tell it to resume the
paused child with `subagent_continue({ taskId, task: "continue", async: true })`
while you keep working with the parent.

### Continue a completed, paused or killed subagent

Both blocking and async calls return task IDs. Once a task completes successfully,
or is paused or killed by its parent, the parent can send another request to its saved
conversation:

```json
{
  "taskId": "task-1",
  "task": "Check whether the same issue exists in the other backend.",
  "async": true
}
```

Send this to **`subagent_continue`**, not `subagent`. `taskId` and `task` are
required; `async` defaults to false. The result contains a **new task ID**.
Use that new ID for status, waiting, cancellation, and the next follow-up.
Blocking results include IDs in their text and `details.taskIds`; async results
and completion notifications also include them.

Rules and limits:

- Wait for successful completion (or a pause) first. A queued or running
  child cannot be continued, and only one request in a conversation can be
  active at a time. A killed task can be continued only in a new process
  (see [Stopping subagents](#stopping-subagents-pause-or-kill)).
- Use the latest successfully completed or paused ID in the conversation. Older ancestors
  cannot create competing branches. A failed or cancelled follow-up does not
  replace the latest successful ID, so you can retry from that ID.
- The child keeps its conversation messages, tool results and Pi context
  changes, including compaction. There are no per-request configuration
  overrides; use a new `subagent` call for those.
- **Herdr:** if the original pane is open and its original child is idle,
  the request runs in that same pane and Pi process. Manual conversation and
  settings changes made there remain part of the live session. Only new
  output and usage belong to the follow-up result; old replies are not replayed.
  Safe reuse requires Pi's managed lifecycle hook to report idle/done. Busy,
  blocked, unknown, replaced or untracked children return an error, as do
  connection failures; these never silently open a duplicate pane. Do not type
  into the child while the parent submits a follow-up: Herdr cannot reserve
  terminal input against simultaneous human input.
- **Closed Herdr pane or default RPC backend:** the request forks the frozen
  completed history into a private session and starts a replacement child,
  with the original resolved agent settings. A closed Herdr pane gets a new
  pane; later manual input after the saved completion is not restored. This
  fallback restores conversation context, not process memory. Project files
  are not rolled back or isolated.
- Async follows the same rules as the initial call: top-level interactive TUI
  sessions receive a completion notification; nested or non-TUI calls fall back
  to blocking. Existing status, wait, cancel and inspector controls also work
  for follow-up IDs.
- Task IDs belong to the parent's session and are saved in its file. After a
  restart, `/reload`, `/resume` or a fork, `subagent_status` still lists them and
  `subagent_continue` accepts them. Leaving a session still kills the tasks that
  run; they can be continued like any killed task, and background results that
  were still due are added to the history without starting a turn.
  - A follow-up then always starts a new child from the saved history. An idle
    Herdr pane from before is not used again; close it yourself.
  - A crash of the parent saves nothing about the tasks that ran at that moment.
- Continuation requires readable completed child history. If it cannot be read,
  the task still returns its original result with a warning, but cannot be
  continued. A task keeps only a position in the child JSONL file, not a copy,
  so a deleted JSONL file ends the conversation. If a newer Pi migrated the
  file to another session format, the continuation is refused.
  `task-N.continuation` files are full copies from older versions. Only tasks
  from that time still use them; delete them when you no longer need to
  continue those tasks.

A nested agent must declare `subagent_continue` in its `tools:` allowlist if it
needs to issue follow-ups; declaring `subagent` alone does not grant that tool.

## How subagents get their tools

A subagent runs in its own pi process (the **child**). The session that starts
it is the **parent**. Two settings decide what the child can do. Each setting
has one job:

| Setting | Job |
| --- | --- |
| `packages` in `~/.pi/agent/subagents-vflo_settings.json` | Which extensions the child loads. This is the complete list. |
| The agent's tool list | Which tools the child may use. |

### Which extensions the child loads

The child starts with `--no-extensions`. It always loads pi's built-in
`builtin:codemode` and `builtin:mcp`. It also loads the packages in `packages`
and nothing else. Your normal `settings.json` packages are **not** loaded.

```json
{
  "packages": [
    "/path/to/pi-dcp",
    "npm:pi-web-access"
  ]
}
```

- `--no-extensions` also turns off pi's other built-in extensions. To load
  one, add it as `builtin:<name>`, for example `builtin:tool-search`.
- `builtin:mcp` connects each child to every *enabled* server in
  `~/.pi/agent/mcp.json`, in the background. Servers with `"enabled": false`
  do not start.
- Loading `builtin:codemode` does not give the agent the `codemode` tool. The
  agent must have `codemode` in its tool list, or inherit it from the parent.
- The extension reads this list once. After you change it, run `/reload` or
  restart pi.

### Which tools the agent may use

The extension finds the tool list in this order and uses the first one it
finds:

1. **Custom agent:** `tools:` in the agent file.
2. **Built-in `explore` or `build`:** `default_agents.<name>.tools` in the
   settings file. If that is not set, the bundled list:
   `explore` = `read, grep, find, ls, bash`, `build` = `read, bash, edit, write`.
3. **No list (custom agent without `tools:`):** the tools that are active in
   the parent, except tools whose extension the child does not load.

The list goes to the child's `--tools` option without changes. The extension
adds nothing to it. `compress`, MCP tools, and `codemode` are normal tools:
list them if the agent needs them.

A list can contain:

- pi core tools: `read`, `bash`, `edit`, `write`, `grep`, `find`, `ls`,
  `powershell`;
- any tool that an extension in the parent registered, if that extension is
  also in `packages`. The tool does not have to be active in the parent;
- patterns with `*`, for example `mcp__docs__*` for all tools of one MCP
  server. The extension does not check patterns.

### Tools that turn on other tools

Some extensions keep their tools off until the model asks for them. For
example, pi-web-access keeps `web_search` and `fetch_content` off until the
model calls `web_enable`. A tool that is not in the child's list does not
exist in the child, so `web_enable` can only turn on tools that are also in
the list. List all of them:

```json
"tools": ["read", "bash", "web_enable", "web_search", "source_check", "fetch_content", "get_search_content"]
```

An agent without a list inherits only what is active in the parent **now**.
If the parent has not called `web_enable`, such an agent gets `web_enable`
but not `web_search`, and its call to `web_enable` fails.

### MCP tools and codemode

pi keeps MCP tools available to `codemode` scripts when the agent's list has
no `mcp__` entry. So an agent with `codemode` in its list can call **every**
MCP tool from a script. To limit this, add
at least one `mcp__...` name or pattern to the list. Then pi keeps only the MCP
tools that the list names.

### Checks before the child starts

Every name in an agent's list (except patterns) must be a pi core tool or a
tool that the child will have. If not, the child does not start, and the
error tells you what to fix:

| Error | Cause | Fix |
| --- | --- | --- |
| `"X": no extension in the parent session registers this tool` | Nothing in the parent registers `X`. | Check the spelling. Install the extension in the parent too, or remove `X` from the list. |
| `"X": its extension ... is not in "packages"` | The child does not load the extension that registers `X`. | Add the package to `packages`, then run `/reload`. Or remove `X` from the list. |
| `"X": this session is a subagent and does not have this tool` | A subagent tries to start a child with `X`, but `X` is not in the subagent's own tool list. | Add `X` to the tool list of the agent that spawns the child. |

### Nested subagents

An agent can start its own subagents when its tool list has `subagent` and
`packages` lists this extension. For example, an orchestrator agent declares
`tools: read, bash, edit, write, subagent`.

**A child never gets more tools than the agent that spawns it.** pi gives a
subagent only the tools in its own list. So if a reviewer needs `codemode`,
the orchestrator that spawns the reviewer must list `codemode` too, even when
the orchestrator does not use it.

**Recursion is bounded.** An agent that declares `subagent` (like an orchestrator) can dispatch subagents of its own — including one named like itself, because every child discovers the same user/project agent files. runChild stamps each child with a generation counter (`PI_SUBAGENTS_VFLO_DEPTH` environment variable) and refuses to spawn at nesting level `MAX_NESTING_DEPTH` (3): two orchestrator layers (for example phase orchestrator → wp-owner → specialists) work, deeper self-dispatch chains return a child error instead of forking pi processes without bound.

## Child extension dialogs

Children run in Pi RPC mode. When a configured child extension requests `select`,
`confirm`, `input`, or `editor`, the request is bridged to an immediate parent
modal. Requests from concurrent children are serialized globally in FIFO order;
the modal identifies the agent, task, working directory, and active child tool
calls (including the full `bash` command when available). Herdr-hosted children
are interactive sessions instead — their dialogs render directly in the child
pane, where the user answers them.

Responses stay bound to the originating child and are sent exactly once. Escape,
abort, child exit, session shutdown, malformed known requests, and conservative
local timeout handling all fail closed; the bridge never infers approval or
reorders select options. Pi remains authoritative for the child RPC timeout.

The bridge is independent of the subagent inspector, so dialogs appear whether
the inspector is open or closed. A waiting child is marked `waiting for input`
in the inspector, but the inspector is not a second response path.

## Child session storage

Each child runs with pi session persistence enabled. When the parent session is
persistent, the extension creates a unique child directory below the exact
project session directory returned by the parent Pi session manager. With the
default Pi configuration, that parent directory is below
`~/.pi/agent/sessions/--path-to-project--/`, so child history appears for
example at:

```text
~/.pi/agent/sessions/--path-to-project--/pi-subagent-AbCd12/20260101_120000_uuid.jsonl
```

The unique child directory is intentional: the inspector's watcher can scan
it without also consuming the parent or a sibling child's messages. Pi's
session list remains limited to direct `.jsonl` files, so nested child history
does not pollute `/resume`. The child session directory and JSONL history
remain after the child exits so they can be inspected; there is no automatic
history cleanup, so remove stale `pi-subagent-*` directories manually when
needed. If the parent is running with `--no-session` or its session directory
is unavailable, the extension falls back to a unique `/tmp/pi-subagent-*`
directory.

Each child directory also gets a `parent-session` file with the path of the
session that spawned it. Pi does not record this link anywhere else.
[session-manager](../session-manager/README.md) reads it to group a subagent
under its parent session.

## Herdr execution backend

When the parent Pi session runs inside a [Herdr](https://herdr.dev/)
workspace (`HERDR_ENV=1` plus `HERDR_PANE_ID`), spawned subagents become real,
interactive Pi sessions instead of headless RPC children:

- Each subagent gets its **own pane** in the current Herdr workspace. The
  backend creates it with `herdr pane split --current --no-focus`. The spawn does
  not change focus: you keep typing in the pane you were in. The spawn also
  does not zoom the child, because Herdr zoom always focuses the zoomed pane.
  Zoom a child by hand to watch it full-screen. The first task of a batch splits right; later tasks split down
  (and a narrow parent always splits down).
- When you close a subagent pane that you zoomed, Herdr would drop back to the split
  view. A small watcher (`src/zoom-handoff.ts`, polls every 500ms) zooms the
  next subagent of the same tab instead. It only acts if the closed pane was
  zoomed, so a split view you chose on purpose stays. With no other subagent
  left, Herdr's default layout applies.
- When the extension itself closes a finished pane (`keep_subagent_panes_open`),
  it zooms the **parent** pane, so you see one session full-screen instead of
  the remaining split. It acts only if you are looking at the parent's tab and
  nothing is zoomed there yet. A pane you close by hand keeps the behavior above.
- The child is launched with `herdr agent start <name> --kind pi`. Herdr says
  "ready" and `idle` from a guess before Pi can take input, so the backend
  sends the first task prompt only when Pi's lifecycle hook reports `idle`
  (`herdr agent get` shows `screen_detection_skipped: true`). Without this
  gate, a slow (cold) start left the task unsubmitted in the child's editor.
  See "Initial-prompt readiness" in `docs/design-herdr-backend.md`. Model,
  tools, thinking level, cwd, agent system prompt, and configured child
  extensions are preserved from RPC mode; the nesting-depth marker is injected
  into the pane env. Herdr also loads its managed `herdr-agent-state.ts`
  lifecycle extension when it is installed, even though unrelated extensions
  remain disabled by `--no-extensions`, so the Herdr agents view can show
  working, idle, and blocked states accurately.
- The extension's subagent inspector does **not** auto-open (it never did);
  the pane itself is the live view. `/subagents` still lists Herdr instances
  for status, abort, and steering.

The parent decides task completion through the child's **session JSONL**.
Herdr's `idle`/`done` pane status remains a UI-seen state, not task semantics;
a hook-reported `idle` gates the first prompt, and a later `working`/`blocked` state
cancels a 30-second startup-activity deadline:

- A turn that settles normally (`stop`) completes the task and delivers the
  result to the parent, exactly like the RPC path. If no `working`/`blocked`
  state or assistant session message appears after the initial prompt within
  the startup deadline, the task fails with a specific startup-timeout message
  instead of remaining pending forever.
- An **interrupted turn** (Escape inside the child pane) does not complete or
  fail the task. Its lifecycle becomes `interrupted`; the pane, session,
  watcher, and parent request stay alive for manual/corrective input. A later
  normal turn returns the same task to `running` and still completes it
  automatically. Only the final normal `stop` message supplies the parent
  result; partial text from the aborted turn is discarded.
- Pane death is a terminal task event, distinct from a turn interruption. An
  interrupted task becomes `closed`, an errored task becomes `failed`, and an
  otherwise active task becomes `closed`; a dead pane is never reported as a
  successful completion.
- A parent **pause** (Escape on a blocking call, `subagent_cancel`, the
  inspector's `x`) presses Escape in the child's pane (`herdr pane send-keys`)
  and settles the task as paused once Herdr reports the child idle. The pane
  stays open; `subagent_continue` reuses it. A pause before the child showed
  any activity is a kill (Escape could miss a prompt Pi has not started).
- A parent **kill** (`subagent_cancel` with `kill: true`, the inspector's `X`,
  session shutdown, an escalated pause) stops the child **and every nested
  subagent it started**: the backend closes their Herdr panes (see
  `src/pane-tree.ts`) and settles the task as `closed` (shown as aborted) only
  after Herdr confirms the panes are gone. If a pane cannot be closed within
  the termination budget, the task result says termination FAILED instead of
  reporting a clean abort. Escape pressed inside the child pane is different:
  it interrupts only the current child turn and is non-terminal, so the pane
  remains available for manual correction.
- By default, a request that already completed (or was paused) leaves its
  pane (and its idle descendants) open for `subagent_continue`; completion,
  child errors, and shutdown after completion never close it. Only an
  explicit kill of that task closes it, unless you change
  [`keep_subagent_panes_open`](#closing-finished-herdr-panes). Safety cleanup after a startup-activity or completion/error
  fallback timeout also closes the tree. Startup command failures close their
  incomplete pane.

The RPC runner stays the fallback outside Herdr and keeps its existing
process/turn protocol. Both backends now expose the same explicit delegated
lifecycle and final-output classification. Backend selection lives in
`src/herdr.ts`; the two implementations share one contract in
`src/backends.ts`.

### Closing finished Herdr panes

Set `keep_subagent_panes_open` in `~/.pi/agent/subagents-vflo_settings.json`,
or pick it from the `/subagents-settings` menu (the menu writes the same key
and keeps the rest of the file):

```json
{ "keep_subagent_panes_open": "never_close" }
```

| Value | Menu label | Effect |
| --- | --- | --- |
| `never_close` | Never close | Every finished pane stays open. |
| `close_on_success` | Close on success | A completed subagent's pane closes. A failed pane stays open so you can read the error. |
| `close_on_success_and_failure` (default) | Close on success and failure (default) | Completed and failed panes close. |

- The pane and its nested subagent panes close **before** the result
  reaches the parent, so a quick `subagent_continue` never reuses a pane
  that is about to close.
- A **paused** pane always stays open: pause means "resume later". A kill
  closes the pane in every mode.
- A closed pane does not block `subagent_continue`. It forks the saved
  history into a new pane, but the old pi process and any manual input you
  typed in the pane after the result are lost.
- The value is read each time a subagent finishes, so a change applies
  without `/reload`. A missing value means the default. An
  unknown value means `never_close`, so a typo never closes a pane.

### Renaming the agent in the focused Herdr pane

`herdr-plugin/` is a small **Herdr plugin** (not loaded by Pi). It adds one
action, `vflo.subagents.rename-current-agent`, that renames the agent in the
Herdr pane that has focus. It works for any agent Herdr recognizes, not only
subagents spawned by this extension.

Register it once, then bind a key in `~/.config/herdr/config.toml`:

```bash
herdr plugin link /path/to/subagents-vflo/herdr-plugin
```

```toml
[[keys.command]]
key = "prefix+shift+a"          # free in Herdr's defaults; change as you like
type = "plugin_action"
command = "vflo.subagents.rename-current-agent"
description = "rename agent"
```

Reload with `herdr server reload-config` (or `prefix+shift+r`). You can also
run it without a key: `herdr plugin action invoke vflo.subagents.rename-current-agent`.

Behavior:

- The action reads `focused_pane_id` from Herdr's action context and checks it
  with `herdr agent get`. A pane without an agent shows the Herdr notification
  "No agent in focused pane" and nothing else happens.
- Otherwise a small popup opens, prefilled with the current name. **Enter**
  confirms, **Esc** (or Ctrl+C) cancels, Ctrl+U clears the line.
- Confirming runs `herdr agent rename <pane-id> <name>`. Herdr validates the
  name (`[a-z][a-z0-9_-]{0,31}`, unique among live agents); an error stays in
  the popup so you can fix it. **Empty input clears the name**
  (`herdr agent rename <pane-id> --clear`), which is Herdr's own "no name" state.
- The name lives only in Herdr. Any view that shows Herdr agent names (the
  sidebar, pane borders, other plugins) updates through Herdr's normal state.

## Built-in Agents

### `explore`
Fast read-only codebase reconnaissance. Its bundled model is `openai-codex/gpt-5.6-luna`; its bundled thinking level is `medium`.

**Bundled tools:** `read`, `bash`, `find`, `ls`, `grep`. See [How subagents get their tools](#how-subagents-get-their-tools).

### `build`
General-purpose agent with full coding capabilities. Its bundled model is `openai-codex/gpt-5.6-luna`; its bundled thinking level is `xhigh`.

**Bundled tools:** `read`, `bash`, `edit`, `write`. See [How subagents get their tools](#how-subagents-get-their-tools).

You can override the built-in agents' model, thinking level and tools in
`~/.pi/agent/subagents-vflo_settings.json`, one block per agent under
`default_agents`:

```json
{
  "default_agents": {
    "explore": { "model": "openai-codex/gpt-5.6-luna", "thinking": "medium" },
    "build": {
      "model": "openai-codex/gpt-5.6-luna",
      "thinking": "max",
      "tools": ["read", "bash", "edit", "write", "compress", "ask_advisor"]
    }
  }
}
```

Every field is optional; an omitted field keeps the bundled value.

- `model`: an exact model ID available in the parent pi session.
- `thinking`: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`.
  `max` is model-specific; Pi clamps an unsupported level to one the selected
  model supports.
- `tools`: replaces the bundled tool list. It is checked like an agent
  file's `tools:` list. See
  [How subagents get their tools](#how-subagents-get-their-tools).

Invalid or blank values are ignored one field at a time. These settings change
only built-in defaults; a user or project agent named `explore` or `build`
still overrides the matching built-in agent.

## Custom Agents

Define custom agents as Markdown files with YAML frontmatter:

### User Agents (global)
Place `.md` files in `~/.pi/agent/agents/`:

```markdown
---
name: reviewer
description: Code review specialist
model: claude-sonnet-4.5
tools:
  - read
  - bash
  - grep
---

You are a code review specialist. Analyze code for:
- Bug risks
- Performance issues
- Security vulnerabilities
- Style inconsistencies
```

### Project Agents (per-project)
Place `.md` files in `.pi/agents/` in your project root (or any ancestor directory).
The extension looks for them from the folder the task runs in: the task's
`cwd` if it has one, else the parent's folder. So a task with `cwd` in another
git worktree uses the agent files of that worktree.

> **Security warning:** Project-local agents are always auto-loaded by this extension. They are repo-controlled prompt files and can influence tool usage and file access. Only use this extension in repositories you trust.

```markdown
---
name: test-writer
description: Writes comprehensive test suites
tools:
  - read
  - bash
  - edit
  - write
---

You are a test-writing specialist for this project.
Follow the existing test patterns and use vitest.
```

### Precedence

1. **Project agents** (highest) — `.pi/agents/*.md`
2. **User agents** — `~/.pi/agent/agents/*.md`
3. **Built-in agents** (lowest) — `explore`, `build`

A custom agent with the same name as a built-in overrides it.

## TUI Inspector Mode

When subagents are present in the current session, open the visual inspector with either:

- `/subagents` — recommended, reliable across terminals
- `Ctrl+↓` — keyboard shortcut, if your terminal sends that chord correctly

Inside the inspector:

| Shortcut | Action |
|----------|--------|
| `Ctrl+↑` | Exit inspector mode |
| `Ctrl+O` | Expand/collapse tool output |
| `←` / `→` | Cycle between subagent tabs (wraps around) |
| `↑` / `↓` | Scroll conversation body |
| `PgUp` / `PgDn` | Scroll by page |
| `t` | Enter message mode for the selected subagent |
| `Enter` | Steer the selected running subagent (in message mode) |
| `x` | Pause running subagent (work kept, continuable) / Exit if not running |
| `X` | Kill subagent and its nested subagents (running, or an idle open pane) |
| `Escape` | Cancel message entry only |

The inspector shows:
- **Tab bar** — All subagent instances with status icons (○ queued, ⏳ running, ✓ completed, ✗ error, ⊘ aborted)
- **Task header** — Model, thinking effort, allowed tools, live input/output/cached token totals, and context usage as `X / Y (N%)`
- **Conversation body** — Reconstructed transcript with assistant text, tool calls, tool results, and stderr
- **Footer** — Navigation hints and current status
- **Live updates** — Streaming text as it arrives

## Model Resolution

Models are resolved against the models that are actually available in the current pi session. Set built-in Explore and Build defaults with the `default_agents` object in `~/.pi/agent/subagents-vflo_settings.json`; this can be in the same file as `packages`, which lists provider or tool extensions loaded by child processes. For example, add `npm:opencode-pi` to `packages` when using the `opencode-cli` models. The `packages` list also decides which extension tools children can use — see [How subagents get their tools](#how-subagents-get-their-tools).

Resolution order is:

1. **Task-level override** — `model` field on the task item, if provided and available
2. **Agent default** — agent `model` from YAML frontmatter, if defined and available
3. **Parent fallback** — the model currently used by the parent pi session

Bare model ids prefer the parent provider when that provider offers the requested model.

In practice this means:

- Built-in `explore` and `build` use their configured model defaults; if a setting is omitted, both use the bundled default `openai-codex/gpt-5.6-luna`.
- The built-in thinking defaults are `medium` for `explore` and `xhigh` for `build`.
- Custom `.md` agents may specify their own default model in frontmatter. A custom agent named `explore` or `build` overrides that built-in and its settings-file model default.

Warnings are emitted whenever resolution falls back from an unavailable task or agent model to the next level.

## Concurrency & Limits

| Parameter | Value | Description |
|-----------|-------|-------------|
| `MAX_TOTAL_TASKS` | 8 | Maximum tasks per invocation |
| `MAX_CONCURRENT` | 4 | Maximum simultaneously running subprocesses |

Tasks beyond the concurrent limit are queued and spawned as earlier tasks complete.

## Error Handling

- **Invalid agent name** — Task fails immediately with clear error message
- **Invalid tools** — See [Checks before the child starts](#checks-before-the-child-starts)
- **Invalid CWD** — Non-existent or non-directory paths rejected pre-spawn
- **Non-zero exit** — Task marked as failed, stderr preview included
- **Pause** — RPC `abort` (like Escape); the child settles and exits with its history, which `subagent_continue` resumes in a new child. Killed if it does not settle in time
- **Kill** — SIGTERM sent, SIGKILL after 5 seconds if not exited
- **Signal aborted before spawn** — Queued tasks are skipped

## Output Format

### Single Task
Returns the subagent's final output as text content directly.

### Multiple Tasks
Returns a summary showing:
- Success/failure counts
- Per-task results with status icons
- Error messages for failed tasks
- Aggregate token usage

Each task's text preview is capped at 12,000 characters. If it is longer and
the parent session has a persistent log, the result includes a `jq` command that
extracts the complete text from that session JSONL file. The complete text is
retained in the tool result's `details.summaries[index].finalOutput` field.
Single-task results still return their full text without this batch preview cap.

### Persisted Details
Structured summaries are stored in the tool call's `details` field for later reference, including:
- Agent name, task, model used
- Stop reason and duration
- Token usage (input/output)
- Tool calls made
- Error messages and stderr previews
- Context window of the child's model (for the context bar)

### Tool row

All subagent tools draw one card with a `[subagent]` label. The header shows the task counts per state and the total
turns, tokens and cost. Each task has one row: a state badge (`DONE`, `FAIL`,
`RUN` with a spinner, `WAIT`, `STOP`), the agent, the model, a context bar and
the task's turns, tokens and cost.

- The context bar is the child's context use divided by its model's context
  window. It is hidden when the window is unknown.
- Only running and failed tasks show their last tool call. Failed tasks also
  show the error.
- The task's answer is not shown, also not when expanded. The answer goes to
  the parent model. `Ctrl+O` adds the task text, the error and stderr in full.
- While a blocking call runs, the row is redrawn every 100 ms so the spinner
  keeps moving during long tool calls. The bar and the numbers change after
  each model turn of the child.
- `subagent_status`, `subagent_steer` and `subagent_cancel` show the tasks as they
  were when the call returned, with their ids, and so does a `subagent_wait` that
  ran out of time before any task finished. These cards do not change later: after
  a cancel, a task can still show `RUN` with the note that a pause was requested.
  A line with `!` says what needs attention, such as unread messages.

## Development

```bash
# Install dependencies
npm install

# Run tests
npm test

# Run tests in watch mode
npm run test:watch

# Type check
npx tsc --noEmit
```

### Test Coverage

- **260 tests** across 27 test files
- Unit tests per module (types, resolver, tracker, agents, runner, render)
- Integration tests for the full execution flow
- Validation matrix for all error scenarios
- TUI component tests with mock theme/tracker
- Backend tests: Herdr detection, CLI parsing, session watching, pane
  lifecycle (completion, interruption, death, startup failures), and the
  non-Herdr fallback path

## Architecture

```
src/
├── index.ts           — Tool registration, execution orchestration, lifecycle hooks
├── types.ts           — Constants, interfaces, type definitions
├── agents.ts          — Agent discovery (builtin, user, project) with precedence
├── resolver.ts        — Model, tool, and CWD resolution with validation
├── backends.ts        — SubagentBackend contract, default (RPC) backend, selection
├── runner.ts          — RPC subprocess spawning, process management, event streaming
├── herdr.ts           — Herdr detection + CLI client
├── path-utils.ts      — Shared filesystem-path canonicalization helpers
├── herdr-backend.ts   — Herdr pane backend (spawn, JSONL observation, lifecycle)
├── session-watcher.ts — Incremental session-JSONL scanner used by the Herdr backend
├── steering.ts        — Messages to a running subagent: held, sent, read
├── tracker.ts         — SubagentTracker class, runtime instance management
├── render.ts          — Tool-row rendering (renderCall/renderResult, formatUsage)
└── tui.ts             — TUI inspector mode (component, manager, keyboard handling)
```

## License

[Apache License 2.0](../../LICENSE). Adapted from the subagent example of [pi](https://github.com/earendil-works/pi), under the [MIT License](../../THIRD_PARTY_LICENSES.md).

Not published to npm.
