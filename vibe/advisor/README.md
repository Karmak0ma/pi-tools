# advisor for Mistral Vibe

The model asks another model for a second opinion: before a plan that matters, when it is
stuck, or when you ask for it. The other one can come from any account in `/model`, so a
Mistral session can ask Claude or GPT, and the other way round.

It is a Python port of the core of
[pi-advisor-flow](https://github.com/philipbrembeck/pi-advisor) 0.19.0 for pi.

## Install

It needs a [fork](../README.md#the-fork) whose extensions can ask a model
(`session.complete`). [install.sh](../install.sh) links it, or do it by hand:

```bash
ln -s ~/repos/pi-tools/vibe/advisor ~/.vibe/extensions/advisor
```

`/reload`, or start Vibe again. The link must be called `advisor`, or the tool has another
name. `/login claude`, `/login chatgpt` and so on add the accounts.

## Use

- **`/advisor`** chooses the advisor and how much it thinks, a second model for when the
  first one fails, how much of the conversation it reads, and how often it can be asked.
- **`/advisor review [focus]`** has the model ask it now.
- **`/advisor status`** tells who it is and how often it was asked.

The model asks with the tool `advisor__ask`. The card in the conversation shows the advice
while it is written; a click shows all of it, with the question.

It is remembered for every session in `~/.vibe/extension-data/advisor/settings.json`.

## What it costs and who reads it

**The provider of the advisor gets the recent conversation**: your messages, the replies,
and what tools read and printed. Secrets in them are not taken out.

- It reads the newest 25,000 characters. Your last message is kept if it fits in half of
  that. An entry that is too long is left out whole, and a tool result over 4,000
  characters loses its middle. The advisor is told where something is missing.
- It is asked 5 times in a session at most, failed calls included. The count starts again
  with Vibe and with `/reload`.
- Its tokens are on the card, not in the usage of the session.

## When it is not asked

- It is the model of the session. That would not be a second opinion.
- In subagents.
- It is off. The model still sees the tool until `/reload`.

If no model answers, the session's model is told to go on without advice.

## Other than in pi

- One tool result cannot fill the whole room: pi has a limit of 50 KB for each.
- `/advisor` does not change the model of the session. `/model` does.
- Not there yet: git changes for the advisor, the check for loops, switches for the rules
  when to ask, follow-up questions, files, the redaction of secrets, `AGENTS.md` as a part
  of its own, and statistics.
- Not planned: Scout, Jev and translations.

With DCP, the advisor reads the conversation before DCP compresses it. It does not work with
`experimental_target_runtime`, where Vibe shows extensions no messages.

## Tests

```bash
cd ~/repos/pi-tools/vibe/advisor
<fork>/.venv/bin/python -m pytest -p no:cacheprovider -q tests
```

`tests/e2e_vibe.py` runs it in a real Vibe; its first lines say how.

## License

The prompt of the advisor and the rules when to ask it come from pi-advisor-flow, MIT,
Copyright (c) 2025 Philip Brembeck.
