# usage for Mistral Vibe

What is left of your Claude, ChatGPT and GitHub Copilot plans. The Vibe version of
[pi-usage-vflo](../../pi/pi-usage-vflo/README.md).

## What it shows

- **Bottom line**: `claude 5h 38% · wk 62%` with a `claude-code/...` model,
  `codex 5h 41% · wk 39%` with a `chatgpt/...` one and `copilot premium 67%` with a
  `copilot/...` one. Nothing with other models, also not
  with those of an API key, which has no plan.
- **Sidebar**: the same plan in the *limits* section of the [sidebar](../sidebar/README.md).
- **`/limits`**: all three plans at once, with reset times, credits, request counts and the limits of single
  models. **r** asks again, **Esc** closes. `/usage` is Vibe's own, for the Mistral plan.

When a new answer fails, the last numbers stay and say how old they are, and `/limits`
tells why.

## Install

It needs a Vibe with Python extensions: [the fork](../README.md#the-fork).
[install.sh](../install.sh) links it, or do it by hand:

```bash
ln -s ~/repos/pi-tools/vibe/usage ~/.vibe/extensions/usage
```

Then `/reload`, or start Vibe again.

For Claude it needs [Claude Code](https://code.claude.com/docs), signed in with
`claude auth login`, and for ChatGPT the [Codex CLI](https://github.com/openai/codex),
signed in with `codex login`. A ChatGPT login in Vibe is not needed.
Copilot needs `/login copilot` in Vibe; read the fork's `docs/providers.md` before that.

## How it works

pi-usage-vflo sends pi's tokens to the providers. For Claude and ChatGPT
this one reads no token: it starts Claude Code or Codex for about a second and asks for the
limits, which uses no model. Copilot has no such program here, so GitHub is asked with the
token that Vibe keeps in `~/.vibe/accounts.json`. It goes to GitHub only, or to the GitHub
Enterprise of the account.

| Plan | Question |
| --- | --- |
| Claude | `get_usage`, a control request of `claude -p` |
| ChatGPT | `account/rateLimits/read` of `codex app-server` |
| Copilot | `GET https://api.github.com/copilot_internal/user` |

`get_usage` and the address of GitHub are not documented, so they can change at any time.

The providers refuse questions that come too often. So the answers are shared through the
file of pi-usage-vflo, `~/.pi/agent/usage-vflo-shared.json`, or without pi one in
`~/.vibe/extension-data/usage`. All open Vibes and pis together ask about once in 5 minutes, and
when pi was told to wait, Vibe waits too. This takes for granted that Claude Code, Codex,
Vibe and pi are signed in to **the same accounts**; otherwise they show each other's numbers.
The bottom line and the sidebar follow the plan of the model, so a `chatgpt/...` model must
belong to the account of the Codex CLI as well.

## Tests

```bash
cd ~/repos/pi-tools/vibe/usage
~/repos/mistral-vibe-python-extensions/.venv/bin/python -m pytest -p no:cacheprovider -q tests
```
