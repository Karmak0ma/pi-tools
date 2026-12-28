# sidebar for Mistral Vibe

A panel at the right of the conversation, with the sections of
[sidebar-vflo](../../pi/sidebar-vflo/README.md) for pi:

| Section | Shows |
| --- | --- |
| model | The model and its thinking level |
| context | The tokens of the last model call against what the model can take. Yellow from 40 %, red from 60 % |
| limits | What is left of the plan that pays for the model, and when it is reset: that of Vibe, or with the [usage](../usage/README.md) extension that of Claude, ChatGPT or Copilot |
| usage | The tokens of the whole session, without its subagents. `In` is what did not come from the cache. In blue, purple and green as in pi |
| todos | The model's plan, with the marks of Vibe's own: the last 2 completed items, the ongoing one, then what is to come. A finished plan goes after 5 turns, and so does a cancelled item |
| subagents | Those of the [subagents](../subagents/README.md) extension that this Vibe worked on |
| diff | The changes in the repository that are not committed |

A section with nothing to show is left out.

## Install

It needs a Vibe with Python extensions: [the fork](../README.md#the-fork).
[install.sh](../install.sh) links it, or do it by hand:

```bash
ln -s ~/repos/pi-tools/vibe/sidebar ~/.vibe/extensions/sidebar
```

Then `/reload`, or start Vibe again.

## Use

- **Alt+S** or `/sidebar` hides and shows it. Vibe hides it by itself below 100 columns.
- **`/sidebar settings`** chooses the sections and the colors: those of Vibe's theme,
  `monokai`, `catppuccin` or `dracula`.
- **Click** a list with more rows than it shows to see all of them, and again to see
  fewer. `/sidebar expand todos` does the same from the keyboard.
- The mouse wheel scrolls it.

All of it is remembered for every session in
`~/.vibe/extension-data/sidebar/settings.json`, except which lists are expanded.

## How it works

It builds the whole panel once a second from what Vibe knows. Vibe sends only a panel
that changed to the terminal, so this costs next to nothing, and no change can be missed.

- **limits** makes no request of its own. Vibe reads the plan at its start and after turns,
  once a minute at most, and the section shows that. It is empty with an API key that is
  billed for use. For models of Claude, ChatGPT and Copilot plans it shows what the
  [usage](../usage/README.md) extension found, and is empty without that.
- **diff** runs `git` when a turn ends and every 5 minutes, and only while it is shown. The
  lines of new files are not counted: that would mean to read them all.

## Other than in pi

- Vibe's own subagents, which it uses outside Herdr, are not listed. Vibe has a list of
  them itself.
- The provider of the model is not shown.
- The width is Vibe's choice: a third of the terminal, 48 columns at most.

## Tests

```bash
cd ~/repos/pi-tools/vibe/sidebar
~/repos/mistral-vibe-python-extensions/.venv/bin/python -m pytest -p no:cacheprovider -q tests
```

`tests/e2e_vibe.py` runs it in a real Vibe; its first lines say how.
