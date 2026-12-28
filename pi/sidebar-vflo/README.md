# Sidebar VFLO

Configurable Pi right sidebar with model, context, subscription limits, cumulative usage, TODOs, subagent, and git diff panels. It intentionally does **not** install a footer.

For supported consumer subscriptions, a dedicated Limits panel shows one meter bar per rate-limit window — for example the separate 5-hour and weekly windows used by Anthropic and OpenAI Codex, or GitHub Copilot's monthly premium-request quota. Each bar empties as the window's remaining allowance shrinks. When the provider supplies a reset time, a countdown such as `(3h until reset)` or `(2d 2h until reset)` always appears below that window's bar. This keeps the layout consistent across windows and sidebar widths. Durations round up to whole hours; elapsed timestamps show `reset pending` until the provider supplies a new reset time. Unknown reset times show no countdown. When switching providers, the old quota clears immediately while the new provider's cached data loads.

The sidebar never calls the provider usage endpoints itself; those endpoints rate limit hard, and a second caller only makes both callers fail. The `pi-usage-vflo` extension owns the request and publishes its results to `~/.pi/agent/usage-vflo-shared.json`; the sidebar reads that file every 30 seconds while it is visible. **`pi-usage-vflo` must be installed and enabled**, otherwise the panel stays empty and says so. When numbers are missing or stale the panel shows a short note (`Waiting for usage data…`, `8m ago`, `refresh failed: …`) instead of disappearing. Unsupported/free providers such as OpenCode show no Limits panel at all.

The Todos panel shows the last 2 completed items, the ongoing one, then what is to come: up to 8 items by default. Click the panel (fullscreen TUI mode only) to expand it to the full list.

The Diff panel (last in the list) shows the uncommitted changes of the session's git repository: `N files  +A -R` with additions in green and removals in red, then one row per file. It shows up to 5 files; click it (fullscreen TUI mode only) to list all. New (untracked) files are listed as `new` but their lines are not counted. The panel is hidden outside a git repository.

## Install

From this repository:

```sh
pi install ./sidebar-vflo
```

After publishing, install the package with its npm name. The extension entrypoint is `src/index.ts`.

## Commands

- `/sidebar` opens the interactive settings menu for panel visibility and color preset
- `/sidebar [show|hide|toggle]` controls dock visibility
- Color presets: `monokai` (Sonokai Andromeda, matching the configured Neovim theme), `catppuccin`, and `dracula`
- Context usage is accent-colored through 40%, yellow from >40% through 60%, and red above 60%.

- `/sidebar-reset`
- `Alt+S` toggles the dock.
- Click the Todos or Diff panel (fullscreen TUI mode only) to expand/collapse it.

Configuration is saved in `~/.pi/agent/sidebar-vflo.json`. See [DESIGN.md](./DESIGN.md) for lifecycle, data contracts, TODO suppression, and subagent status mapping.

## License

[Apache License 2.0](../../LICENSE). The split pane is adapted from
[pi-atelier](https://github.com/michaelmjhhhh/pi-atelier), under the [MIT License](../../THIRD_PARTY_LICENSES.md).
