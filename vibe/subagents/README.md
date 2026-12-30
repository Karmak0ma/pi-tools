# subagents for Mistral Vibe

Subagents that each run as a Vibe of their own in a [Herdr](https://herdr.dev) pane,
where you can watch them, answer their questions and take over. It follows
[subagents-vflo](../../pi/subagents-vflo/README.md) for pi.

It needs a Vibe with Python extensions ([the fork](../README.md#the-fork)) and Herdr.
Outside Herdr it does nothing, and Vibe's own subagents work as always. Inside Herdr it
turns those off, so that the model does not see two ways to do the same.

## Install

[install.sh](../install.sh) does this, or by hand:

```bash
mkdir -p ~/.vibe/extensions
ln -s ~/repos/pi-tools/vibe/subagents ~/.vibe/extensions/subagents
```

Then start Vibe again. Turn on Vibe's own `herdr` plugin too
(`enabled_plugins = ["herdr"]` in `~/.vibe/config.toml`): Herdr then shows which
subagent waits for you, and so does `/subagents`.

## Tools

The model sees them as `subagents__<name>`.

| Tool | What it does |
| --- | --- |
| `subagent` | Starts 1 to 8 tasks, 4 at a time. Waits for them, or with `async` returns at once |
| `subagent_continue` | Gives a subagent its next request. It remembers its work |
| `subagent_steer` | Says something to a subagent while it works. Returns at once |
| `subagent_status` | The states, without waiting |
| `subagent_wait` | Waits for background tasks and returns their results |
| `subagent_cancel` | Pauses, or with `kill` closes |

`/subagents` lists the tasks of the session with their panes.

- **Background results** arrive as one message when all tasks of a call have ended.
  Results that `subagent_wait` returned are not sent again. In `vibe -p` and in a
  subagent, `async` waits all the same, and the answer says so.
- **Steering** does not stop the subagent: it reads the message after its current tool
  calls and goes on with the same task. One that is still in the queue reads it soon after
  it starts. If the task ends first, its result quotes what was not read. The parent's model
  can only do this while no call of its own waits, so start the subagent with `async`. To
  steer one yourself, type in its pane.
- **Pause** stops the turn and keeps the pane. A subagent that does not stop within
  10 s is killed. **Kill** closes the pane and those of all subagents below it. The
  session is saved in both cases and can be continued.
- **The bottom line** of the parent shows how many subagents are at work or in the queue.
  The [sidebar](../sidebar/README.md) lists them.
- **The call in the conversation** has a row for each task: its state, how full its context
  is, its tool calls, tokens and time, and what it does now. It goes on after an `async`
  call returned. A click shows the tasks in full. The answers are not there, as in the pi
  extension: they are for the model. It needs a Vibe with cards.
  `subagent_status` shows the same rows as they were at the time of the call, and what
  else it told the model: unread messages, a result that is not delivered yet, a
  subagent that waits for you. `subagent_steer` shows the message and when the subagent
  reads it. `subagent_cancel` shows its tasks until they have stopped.
- **Esc in the parent** pauses the subagents it waits for, and theirs.
- **Esc in a subagent's pane** does not end its task. Go on there; the next turn that
  ends well is the result. What you ask in a pane after that is yours alone.
- **When you close the parent's session**, its running subagents are killed, with all
  below them. Paused ones keep their panes. After `vibe --resume` the model is told once
  which were killed, and all can be continued.
- **After a `/reload`, a crash, or when you close the parent's pane**, running subagents go on. The parent
  picks them up at once after a `/reload` and when `vibe --resume` opens the session.
  A result that came in the meantime then starts a turn, also that of a call that waited.
  One that had not started yet starts again, and a pane that the crash left empty is closed.
- **A result counts as delivered** once a turn or the history has it. One that Vibe still
  held when the session closed is sent again after `vibe --resume`. This needs a Vibe whose
  `session.send` tells it.
- **A call that waits during a `/reload`** returns and says so, and the results arrive as a
  message. In `vibe -p` and in a subagent, which no message can wake, the answer tells the
  model to call `subagent_wait` instead. After a crash, those find the results in their
  history at the next turn.
- **Continuing always opens a new pane** on the saved session, also when the old one is
  still open. What ran in the background in the old pane, such as a server, ends.

## Agents

`explore` may only use the tools to read, search and look things up, and a shell, with
which it is only told not to change anything. `build` can do everything that the session
which starts it can, and may start subagents.

`build` has Vibe's own system prompt with a few lines added. In `explore` its prompt takes
the place of the part of Vibe's that is about editing and talking to you; the tools,
skills, `AGENTS.md` and the text of other extensions stay. Vibe does that only for an agent
profile, so the extension writes `agents/subagent-explore.toml` and
`prompts/subagent-explore.md` in `~/.vibe`. Do not edit those, they are written again: to
change the agent, make a file named `explore`.

Others are Markdown files:

- yours in `~/.vibe/extension-data/subagents/agents/`; `/reload` reads them again;
- a project's in `.vibe/agents/` of the closest folder at or above the one the task
  runs in. They are used only when you trust that folder, for they are instructions
  from whoever wrote the repository.

A project's agent takes the place of yours with that name, and yours of a built-in one.

With a model that the parent's Vibe does not have, no task of the call starts, and the
answer lists the models there are. That holds for a model from the call, from an agent's
file and from the [settings](#settings).

When a subagent's Vibe cannot start for another reason, such as a mistake in the folder's
configuration, its task fails with the error. With a Vibe that does not know
`VIBE_EXIT_ON_FAILURE`, and for a start that hangs, that takes 60 s; the pane is then
closed whatever the settings say.

```markdown
---
name: reviewer
description: Reviews a change      # tells the model when to use it
model: devstral                    # optional; an alias from your config.toml
thinking: high                     # optional
subagents: true                    # optional; may start subagents of its own
tools: [read_file, bash, "subagents__*"]  # optional; may use only these
disabled_tools: [todo]             # optional; may use all but these
---

You review code. Look for bugs first.
```

The text is added to Vibe's system prompt. Without a `model`, a subagent uses the one its
parent is set to; [settings](#settings) can give the built-in ones a default. A tool that is not allowed is still in the model's list, but each call
is refused. With `tools`, name the tools of extensions too: DCP's are `dcp__*`,
and those to start subagents `subagents__*`.
Subagents can be nested three deep.

**Limits hold for all below.** A subagent of a `reviewer` may use a tool only when the
`tools` of both allow it, and none of the `disabled_tools` of either. This is so for
built-in agents too: a `build` started by an agent with `tools: [read_file,
"subagents__*"]` cannot write a file, and an `explore` started by it has no shell.

## Settings

`~/.vibe/extension-data/subagents/settings.json`, read each time it is needed:

| Name | Meaning |
| --- | --- |
| `keep_subagent_panes_open` | `close_on_success_and_failure` (default), `close_on_success` or `never_close`. A paused subagent always keeps its pane |
| `default_agents` | The model and thinking of the built-in agents, see below |
| `environment` | Names of variables that subagents get from the parent. A pane has the environment of the Herdr server, so a key you exported in one shell is not there. `PATH` and `VIBE_HOME` always come along |

```json
{
  "default_agents": {
    "explore": { "model": "claude-code/claude-haiku-5-5", "thinking": "low" },
    "build": { "model": "claude-code/claude-opus-5-6", "thinking": "medium" }
  }
}
```

`model` is an alias as `/model` has it, and both are optional: what is left out comes from
the session that starts the subagent. What a task asks for goes before these defaults, and
a Markdown file named `explore` or `build` replaces the agent together with them. With a
mistake in `default_agents`, no subagent starts and the answer says what to correct. A new
default holds for new subagents, not for one that is continued.

In `~/.vibe/config.toml`, `disabled_in_subagents` under `[extensions]` names extensions
that subagents go without.

## Good to know

- A subagent runs under the approval policy the parent has when it starts, and asks you
  in its own pane.
- It trusts its folder when you do: in general, or for the parent's session. A git
  worktree, wherever it is, is trusted when its repository is. Trust is never a reason to
  wait: in any other folder a subagent works without the folder's `AGENTS.md`, `.vibe`
  and so on, and the model tells you when you have not decided about it yet.
- `--max-price` and the like, and the parent's totals, do not count subagents.
- Prompts and results stay in `~/.vibe/extension-data/subagents/children`, readable by
  you only. Nothing deletes them.
- A fork of a session does not know the subagents of the original.

## How it works

The same code runs in the parent and in each subagent. They talk through files in the
subagent's folder: see [`child.py`](child.py) for those and [`parent.py`](parent.py)
for the life of a task. Herdr only opens, checks and closes panes: its status does not
change when a turn is interrupted, and typing into a pane would mix with what you type.

## Tests

```bash
cd ~/repos/pi-tools/vibe/subagents
~/repos/mistral-vibe-python-extensions/.venv/bin/python -m pytest -p no:cacheprovider tests
```

`tests/herdr_vibe.py` runs everything in real panes with a mock model, in about a
minute. Its first lines say how to start it.
