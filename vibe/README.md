# Mistral Vibe setup

Everything needed to have our Mistral Vibe on another computer:

| Part | What it is |
| --- | --- |
| [install.sh](install.sh) | Builds and installs the fork, and links the rest into `~/.vibe` |
| [Karmak0ma/mistral-vibe](https://github.com/Karmak0ma/mistral-vibe) | [The fork](#the-fork) of Vibe, in a repository of its own. The other parts need it |
| [vibe-dcp/](vibe-dcp/README.md) | [DCP](#dcp): compresses old context |
| [subagents/](subagents/README.md) | [Subagents](#subagents) in Herdr panes |
| [sidebar/](sidebar/README.md) | [Sidebar](#sidebar) beside the conversation |
| [usage/](usage/README.md) | [Usage](#usage): what is left of the Claude, ChatGPT and Copilot plans |
| [advisor/](advisor/README.md) | Advisor: the model asks another model for a second opinion |
| [themes/](themes) | [Block themes](#block-themes), with `monokai-vflo` as the example |
| [config.example.toml](config.example.toml) | The settings that go with it |

[vibe-dcp-mcp/](vibe-dcp-mcp/README.md) is not part of this setup. It is the older DCP, which runs
pi-dcp itself as an MCP server and needs another branch of Vibe. The tests of `vibe-dcp`
compare against it.

## Install

Two ways. Both end with the same Vibe:

| Your computer | Way |
| --- | --- |
| Reaches GitHub, crates.io and rustup | [Build it](#build-it) |
| Behind a company proxy, where Vibe comes only from `pip3 install mistral-vibe` | [Install a wheel with pip](#behind-a-company-proxy). Nothing is compiled |

`pip3 install mistral-vibe` alone gives Mistral's own Vibe, without extensions, block themes or
anything else [the fork](#the-fork) adds.

### Build it

You need:

- Linux or WSL. macOS may work but was never tried. Not native Windows.
- `git`, a C compiler, [uv](https://docs.astral.sh/uv/getting-started/installation/) and
  [Rust through rustup](https://rustup.rs), which fetches the version the fork asks for.
- [Herdr](https://herdr.dev), for the subagents only.

```bash
git clone https://github.com/Karmak0ma/pi-tools.git ~/repos/pi-tools
~/repos/pi-tools/vibe/install.sh
```

This clones the fork from GitHub and builds it, which takes 5 to 20
minutes. It downloads from GitHub, rustup, crates.io and PyPI, so it fails where a proxy blocks
one of them. The `vibe` command it installs replaces one that `uv` installed before. Every Vibe
must be closed.

The extensions and the theme are links into this folder, so keep it where it is. A
`~/.vibe/config.toml` that exists is not changed: take what you want from
[config.example.toml](config.example.toml), at least its first two settings.

Then go to [First start](#first-start).

### Behind a company proxy

The fork is not on PyPI, but it is built already: each
[release](https://github.com/Karmak0ma/pi-tools/releases/latest) of this repository has it as a
wheel. Everything it depends on is exactly what Mistral's 3.2.8 depends on, so where
`pip3 install mistral-vibe` works, pip finds all of it the same way. Rust, a compiler and `uv`
are not needed.

You need x86_64 Linux or WSL with glibc 2.28 or later, Python 3.12 or later, and a proxy that lets
GitHub and your package index through. Close every Vibe, then:

```bash
git clone https://github.com/Karmak0ma/pi-tools.git ~/repos/pi-tools

wheel=mistral_vibe-3.2.8-cp312-abi3-manylinux_2_28_x86_64.whl
curl -fLo /tmp/$wheel https://github.com/Karmak0ma/pi-tools/releases/latest/download/$wheel

pip3 install /tmp/$wheel                               # the fork and what it needs
pip3 install --force-reinstall --no-deps /tmp/$wheel   # replaces Mistral's 3.2.8
~/repos/pi-tools/vibe/install.sh --links-only          # extensions, theme, settings
```

Do not skip the second `pip3` line. The fork has the same version number as Mistral's 3.2.8, and if that
is installed, the first one keeps it and says so only in passing.

If you used Vibe before, your `~/.vibe/config.toml` stays as it is. Add these above its first
`[table]`; [config.example.toml](config.example.toml) tells why and has the rest:

```toml
experimental_target_runtime = false
enable_update_checks = false
transcript_preview_lines = 8
theme = "monokai-vflo"
```

`install.sh` without `--links-only` builds Vibe, and `--wheel` needs `uv`, which does not
read pip's settings. Use neither here.

| Problem | What to do |
| --- | --- |
| `git` or `curl` cannot connect | `export HTTPS_PROXY=http://proxy.example.com:8080` first. Both use it, and so do pip and Vibe |
| `git` works but the wheel does not download | GitHub sends release files from `release-assets.githubusercontent.com`, which the proxy may block. Download the wheel elsewhere and copy it over, under the same name |
| pip does not find packages | Give it what `pip3 install mistral-vibe` uses with you: `--proxy http://proxy.example.com:8080`, or `--index-url` with your internal mirror. `pip3 config list` shows what is set |
| `externally-managed-environment` | Use a virtual environment: `python3 -m venv ~/.venvs/vibe && . ~/.venvs/vibe/bin/activate`, then the `pip3` lines. Start `~/.venvs/vibe/bin/vibe`, or link it into `~/.local/bin` |
| `vibe` is still Mistral's | `type -a vibe` lists every one. An older one, such as from `uv`, may come first in `PATH` |
| Vibe itself cannot connect | Set `HTTPS_PROXY`, and `SSL_CERT_FILE` if the company has its own certificate, before you start it. Later, `/proxy-setup` in Vibe saves them |

Do not run `pip3 install -U mistral-vibe` afterwards: it puts Mistral's Vibe back. If it happened,
run the two `pip3` lines again.

### First start

Start `vibe`. The first start asks for a Mistral account. After that:

- `/login claude`, `/login chatgpt` or `/login copilot` adds a plan, and `/model` picks one of
  its models. Sign in on each computer; do not copy `~/.vibe/accounts.json`.
- To see that the extensions are loaded: the sidebar is there from the start, `/dcp status`
  answers after your first message, and `/subagents` exists when Vibe runs inside Herdr.

### Update

`git pull` here is enough for the extensions and the theme; then `/reload` in Vibe. When
[the fork](https://github.com/Karmak0ma/mistral-vibe/commits) changed, close every Vibe and run
`install.sh` again: it fetches the changes and builds them.

Behind a proxy, `git pull` works the same. When there is a new
[release](https://github.com/Karmak0ma/pi-tools/releases/latest), download its wheel and run the `pip3` lines [above](#behind-a-company-proxy) again.

### Remove

`uv tool uninstall mistral-vibe`, or `pip3 uninstall mistral-vibe` if pip installed it, and
delete the links in `~/.vibe/extensions` and `~/.vibe/themes`. With Mistral's own Vibe, also delete `enable_update_checks = false`.

## The fork

[Mistral Vibe](https://github.com/mistralai/mistral-vibe) 3.2.8 with our commits, in
[Karmak0ma/mistral-vibe](https://github.com/Karmak0ma/mistral-vibe) on the branch
`feat/python-extensions`. Nothing of it is in a release of Mistral. It adds:

- **Python extensions.** A file or folder in `~/.vibe/extensions` runs inside Vibe. It can
  edit what the model is sent, check and change tool calls, add tools and slash commands,
  send messages, save state with a session, and draw dialogs, a status line, panels, screens
  and cards for its tool calls. `/reload` loads it again. An extension has all the rights
  of Vibe itself, so install only code you have read.
- **Tool calls you can read.** With `transcript_preview_lines`, the first lines of each result
  stay in the conversation, the model's thinking stays open, and edits show as a diff with
  the changed words marked. A shell command shows what it is for, the highlighted command, how
  it ended and its output, each apart from the others.
- **Other accounts.** Claude, ChatGPT and GitHub Copilot plans, and Anthropic and OpenAI keys,
  through `/login`. Read the fork's `docs/providers.md` before you use Copilot: Vibe signs in
  as another program there, and GitHub may act against that.
- **Themes of your own**, see [below](#block-themes).

Its documents are in the source, which `install.sh` puts in `~/.local/src/mistral-vibe-fork`:
`docs/extensions.md` tells how to write an extension, `docs/providers.md` is about accounts and
`docs/themes.md` about themes.

To work on the fork, commit on its branch and push it. `install.sh` builds what is pushed:

```bash
git clone git@github.com:Karmak0ma/mistral-vibe.git
git push origin feat/python-extensions
```

Then make a release with the new wheel, for the computers that cannot build. Build it in a clean
clone, such as the one of `install.sh`: leftovers of development make the build fail.

```bash
cd ~/.local/src/mistral-vibe-fork && uv build --wheel -o /tmp/wheel && rm -rf vibe/_bin
gh release create vibe-3.2.8-fork.<number> /tmp/wheel/*.whl -R Karmak0ma/pi-tools --latest
```

After a move to a newer Vibe, change the name of the wheel and the tag here.

The fork keeps Vibe's license, Apache 2.0.

## DCP

The model compresses finished work into summaries while it goes on, and can search the original
text behind them. Tool output that is there twice is sent once. The stored session does not
change. Vibe's own automatic compaction waits while DCP is at work. `/dcp` shows what was saved
and holds the settings.

It is a Python port of [pi-dcp](../pi/pi-dcp/README.md). The
link in `~/.vibe/extensions` must be called `dcp`. More: [vibe-dcp](vibe-dcp/README.md).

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

## Usage

With a model of a Claude, ChatGPT or Copilot plan, the bottom line and the sidebar show what is
left of it. `/limits` shows all three with their reset times. It asks Claude Code and Codex,
which must be installed and signed in, and GitHub after `/login copilot`. More: [usage](usage/README.md).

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

## License

[Apache License 2.0](../LICENSE), for the extensions, themes and scripts here and for the fork.
