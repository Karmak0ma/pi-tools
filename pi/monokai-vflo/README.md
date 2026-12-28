# monokai-vflo

Pi package with Victor's Monokai theme, reconstructed from the images in `/mnt/c/Users/Victor/Desktop/monokai`.

## Install and select

```sh
pi install ~/repos/pi-tools/pi/monokai-vflo
```

Start a new interactive Pi session, then use `/settings` to select
`monokai-vflo`. Installation makes the theme available; it does not select it
or change other Pi settings automatically.

For a one-session preview without changing package settings:

```sh
pi -e ~/repos/pi-tools/pi/monokai-vflo
```

The package contains:

- `themes/monokai-vflo.json`: the variables, token mappings, and HTML-export
  backgrounds from `unnamed.jpg` and `unnamed2.jpg`, with the tool-background
  adjustments described below.
- `package.json`: new packaging, since no package manifest was shown.

## Windows Terminal palette

`windows-terminal-monokai.json` translates the foreground, background, cursor,
and all 16 ANSI colors from `kitty.jpg` into a Windows Terminal color-scheme
object. It does not change terminal settings automatically. Selection colors
are omitted because the screenshot does not specify them.

Open Windows Terminal Settings, then **Open JSON file**. Add this object to the
existing top-level `schemes` array without replacing other schemes. Select
**Monokai VFLO** under the Ubuntu profile's **Appearance → Color scheme** and
save. For the closest font match, install `JetBrainsMonoNL Nerd Font Mono` on
Windows and select it for the profile at size 10. Keep opacity at 100% and acrylic
off when comparing colors; transparent backgrounds depend on what is behind the
window and cannot reproduce a fixed palette.

The palette controls terminal-default and ANSI colors, not Pi's explicit RGB
panel colors. Matching it is a separate step from tuning the Pi theme. Identical
`TERM=tmux-256color` and `COLORTERM=truecolor` values also do not prove that tmux
passes RGB sequences unchanged.

## Tool-background contrast

Tool panels use lighter, state-specific backgrounds so they stand out from the
surrounding dark areas without changing user-message or assistant-text colors:

| State | Original | Current |
|---|---|---|
| Running | `#2b2d3a` | `#3c4052` (blue) |
| Success | `#313b42` | `#3c4c43` (green) |
| Error | `#3b383e` | `#523c45` (red) |

The colors remain separate variables even where the originals matched message
backgrounds. This keeps the change limited to tool states. Text colors and HTML page/card backgrounds remain unchanged.

## Limits

The theme intentionally leaves newer optional color tokens unspecified. Pi
supplies its documented fallbacks rather than invented screenshot values.

## Validation

Loaded in Pi 1.12.0 with a session that has thinking, tool calls, a diff, Markdown and code. The
colors on screen are those of the theme file.
