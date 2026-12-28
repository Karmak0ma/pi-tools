# pi-tools

Extensions, themes, and configuration for the Pi coding agent, Mistral Vibe and Herdr.

## Pi extensions

| Extension | Summary |
| --- | --- |
| [herdr-review](pi/herdr-review/README.md) | Review Git changes in Pi or an optional Herdr split, and send line comments back to the Pi session. |
| [pi-dcp](pi/pi-dcp/README.md) | Compress context and prune tool output without changing stored session entries. |
| [pi-msg-timestamps](pi/pi-msg-timestamps/README.md) | Show local timestamps on transcript messages and supported tool calls and results. |
| [pi-opencode-bridge](pi/pi-opencode-bridge/README.md) | Use the local OpenCode CLI as a model provider in Pi. |
| [pi-usage-vflo](pi/pi-usage-vflo/README.md) | Show Claude, OpenAI Codex, and GitHub Copilot subscription usage in a status line and menu. |
| [session-manager](pi/session-manager/README.md) | Browse, search, preview, and manage sessions, including subagent sessions; optionally generate session titles. |
| [sidebar-vflo](pi/sidebar-vflo/README.md) | Add a configurable sidebar for model, context, usage, tasks, subagents, and Git information. |
| [subagents-vflo](pi/subagents-vflo/README.md) | Run specialized subagents in isolated Pi processes, with parallel tasks, monitoring, and follow-ups. |
| [tool-expansion](pi/tool-expansion/README.md) | Expand or collapse individual tool outputs by clicking their headers in fullscreen mode. |

## Mistral Vibe

[vibe](vibe/README.md) sets up Mistral Vibe on a new computer: `vibe/install.sh` builds our fork of Vibe and links the rest. Behind a company proxy, [install it with pip](vibe/README.md#behind-a-company-proxy) instead.

| Part | Summary |
| --- | --- |
| [fork](vibe/README.md#the-fork) | Vibe 3.2.8 with Python extensions, themes of your own, tool results in the conversation, and Claude, ChatGPT and Copilot plans. |
| [vibe-dcp](vibe/vibe-dcp/README.md) | The rules of pi-dcp in Python, as an extension of the fork. |
| [subagents](vibe/subagents/README.md) | Subagents in Herdr panes. |
| [sidebar](vibe/sidebar/README.md) | Model, context, plan limits, usage, todos, subagents and git diff beside the conversation. |
| [usage](vibe/usage/README.md) | What is left of the Claude, ChatGPT and Copilot plans, in the bottom line, the sidebar and `/limits`. |
| [themes](vibe/README.md#block-themes) | Themes that give each kind of message its own background, with monokai-vflo as the example. |
| [vibe-dcp-mcp](vibe/vibe-dcp-mcp/README.md) | The older DCP, which runs pi-dcp itself over MCP. Not part of the setup. |

## Themes and other tools

- [monokai-vflo](pi/monokai-vflo/README.md) provides a Monokai theme and custom assistant layout for Pi, plus a Windows Terminal palette.
- [vflo-theme-setup](pi/vflo-theme-setup/README.md) contains a portable color and font configuration for Kitty, tmux, Pi, and Herdr.
- [herdr-open-in-nvim](pi/herdr-open-in-nvim) is a Herdr plugin that opens file links in an nvim split.

## DCP setup

[pi-dcp](pi/pi-dcp/README.md) supports model-specific exclusions through `disabledModels` in its extension configuration. Keep Pi's `compaction.enabled` set to `true`: DCP blocks normal threshold compaction only for models where DCP is enabled and healthy. Excluded models use Pi's normal compaction. Manual compaction and overflow recovery remain available for all models.

If you followed the older instruction to disable Pi compaction, enable it once in Pi settings and run `/reload`. See the [DCP installation instructions](pi/pi-dcp/README.md#installation) and [model exclusion configuration](pi/pi-dcp/README.md#disable-dcp-for-specific-models) for details.

## Pi dependency policy

Extensions use `"*"` for Pi-provided package dependencies so a Pi update does not require changing extension version ranges. Pi supplies these packages at runtime; do not bundle a separate runtime copy. Development dependencies also use `"*"` where local typechecking needs them.

Package lockfiles record exact development installs for repeatable checks, not a required Pi host version. To test against a newer Pi release, update the Pi packages in the affected extension with `npm update`, then run its checks. A wildcard does not guarantee API compatibility: keep capability checks and rerun tests after Pi updates. Historical version-adoption plans do not override this policy.

## License

[Apache License 2.0](LICENSE), for everything in this repository unless noted here. [NOTICE](NOTICE) has the credits, and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) has the MIT notices of the code we adapted.

[vibe/fork](vibe/README.md#the-fork) holds our changes to Mistral Vibe, which is under Apache 2.0 as well. Earlier commits had other licenses: AGPL-3.0-or-later for pi-dcp and its Vibe versions, MIT for the rest.
