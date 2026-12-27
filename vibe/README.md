# Mistral Vibe setup

Everything needed to have our Mistral Vibe on another computer:

| Part | What it is |
| --- | --- |
| [install.sh](install.sh) | Builds and installs the fork, and links the rest into `~/.vibe` |
| [fork/](fork) | [The fork](#the-fork) of Vibe, as a git bundle. The other parts need it |
| [dcp-python/](dcp-python/README.md) | [DCP](#dcp): compresses old context |
| [subagents/](subagents/README.md) | [Subagents](#subagents) in Herdr panes |
| [sidebar/](sidebar/README.md) | [Sidebar](#sidebar) beside the conversation |
| [themes/](themes) | [Block themes](#block-themes), with `monokai-vflo` as the example |
| [config.example.toml](config.example.toml) | The settings that go with it |

[vibe-dcp/](vibe-dcp/README.md) is not part of this setup. It is the older DCP, which runs
pi-dcp itself as an MCP server and needs another branch of Vibe. The tests of `dcp-python`
compare against it.

## Install

You need:

- Linux or WSL. macOS may work but was never tried. Not native Windows.
- `git`, a C compiler, [uv](https://docs.astral.sh/uv/getting-started/installation/) and
  [Rust through rustup](https://rustup.rs), which fetches the version the fork asks for.
- [Herdr](https://herdr.dev), for the subagents only.

```bash
git clone https://github.com/Karmak0ma/pi-tools.git ~/repos/pi-tools
~/repos/pi-tools/vibe/install.sh
```

This clones Vibe from Mistral, adds our commits, and builds it, which takes 5 to 20 minutes.
The `vibe` command it installs replaces one that `uv` installed before. Every Vibe must be
closed.

The extensions and the theme are links into this folder, so keep it where it is. A
`~/.vibe/config.toml` that exists is not changed: take what you want from
[config.example.toml](config.example.toml), at least its first two settings.

Then start `vibe`. The first start asks for a Mistral account. After that:

- `/login claude`, `/login chatgpt` or `/login copilot` adds a plan, and `/model` picks one of
  its models. Sign in on each computer; do not copy `~/.vibe/accounts.json`.
- To see that the extensions are loaded: the sidebar is there from the start, `/dcp status`
  answers after your first message, and `/subagents` exists when Vibe runs inside Herdr.

### Without building

A wheel built on one computer works on others with x86_64 Linux, glibc 2.28 or later, and the
other packages come from PyPI. It is 90 MB, too large for this repository, so copy it yourself:

```bash
cd ~/.local/src/mistral-vibe-fork && uv build --wheel -o /tmp/wheel && rm -rf vibe/_bin   # where it was built
~/repos/pi-tools/vibe/install.sh --wheel mistral_vibe-3.2.8-*.whl                         # on the other one
```

### Update

`git pull` here is enough for the extensions and the theme; then `/reload` in Vibe. When
`fork/` changed, close every Vibe and run `install.sh` again.

### Remove

`uv tool uninstall mistral-vibe`, and delete the links in `~/.vibe/extensions` and
`~/.vibe/themes`. With Mistral's own Vibe, also delete `enable_update_checks = false`.

## The fork

[Mistral Vibe](https://github.com/mistralai/mistral-vibe) 3.2.8 with our commits, on the
branch `feat/python-extensions`. Nothing of it is in a release of Mistral. It adds:

- **Python extensions.** A file or folder in `~/.vibe/extensions` runs inside Vibe. It can
  edit what the model is sent, check and change tool calls, add tools and slash commands,
  send messages, save state with a session, and draw dialogs, a status line, panels, screens
  and cards for its tool calls. `/reload` loads it again. An extension has all the rights
  of Vibe itself, so install only code you have read.
- **Tool calls you can read.** With `transcript_preview_lines`, the first lines of each result
  stay in the conversation, the model's thinking stays open, and edits show as a diff with
  the changed words marked.
- **Other accounts.** Claude, ChatGPT and GitHub Copilot plans, and Anthropic and OpenAI keys,
  through `/login`. Read the fork's `docs/providers.md` before you use Copilot: Vibe signs in
  as another program there, and GitHub may act against that.
- **Themes of your own**, see [below](#block-themes).

Its documents are in the source, which `install.sh` puts in `~/.local/src/mistral-vibe-fork`:
`docs/extensions.md` tells how to write an extension, `docs/providers.md` is about accounts and
`docs/themes.md` about themes.

`fork/python-extensions.bundle` holds our commits only, on top of Mistral's tag `v3.2.8`.
To work on the fork, commit on its branch and write the bundle again:

```bash
git -C <fork> bundle create ~/repos/pi-tools/vibe/fork/python-extensions.bundle v3.2.8..feat/python-extensions
```

After a move to a newer Vibe, change the tag here and `base` in `install.sh`. Computers that
have the old source must then delete it first.

The fork keeps Vibe's license, Apache 2.0.

## DCP

The model compresses finished work into summaries while it goes on, and can search the original
text behind them. Tool output that is there twice is sent once. The stored session does not
change. Vibe's own automatic compaction waits while DCP is at work. `/dcp` shows what was saved
and holds the settings.

It is a Python port of [pi-dcp](../pi/pi-dcp/README.md), under AGPL-3.0-or-later like that. The
link in `~/.vibe/extensions` must be called `dcp`. More: [dcp-python](dcp-python/README.md).

## Subagents

The model hands tasks to other Vibes, each in a Herdr pane of its own, where you can watch, answer
and take over. Up to four run at a time, in the background if wanted, and they can be
continued later. `explore` only reads and `build` does everything; add your own as Markdown
files. Outside Herdr the extension does nothing, and Vibe's own subagents work as always.
More: [subagents](subagents/README.md).

## Sidebar

A panel at the right with the model, how full the context is, plan limits, tokens, todos,
subagents and the git diff. **Alt+S** hides it, and `/sidebar settings` chooses sections and
colors. It needs 100 columns. More: [sidebar](sidebar/README.md).

## Block themes

In the fork, a theme can put a background behind each kind of entry, so that your messages, the
answers and the tool calls are easy to tell apart. A theme is a file
`~/.vibe/themes/<name>.toml` that starts from one of Vibe's and changes what it names:

```toml
extends = "monokai"

[colors]
background = "#2c2e34"

[blocks]
user = "#313b42"
tool = "#3c4c43"
tool_error = "#523c45"
```

[monokai-vflo](themes/monokai-vflo.toml) is the complete example: the colors of
[our Pi theme](../pi/monokai-vflo/README.md), with blocks for your messages and for tool calls
that run, ended well or failed. Pick a theme with `/theme`; after an edit, `/theme` or `/reload`
shows it.
