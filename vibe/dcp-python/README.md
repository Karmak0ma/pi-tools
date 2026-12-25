LICENSE-NOTICE: AGPL-3.0-or-later. This is a derived work of
[pi-dcp](../../pi/pi-dcp/README.md), which is AGPL-3.0-or-later.

# dcp-python

The rules of pi-dcp in Python. The model compresses older work into summaries,
can search what they replaced, and duplicate tool output is pruned. The package
`dcp_engine` knows nothing of a host: it gets messages and storage and gives
edits. [INTERFACE.md](INTERFACE.md) is its API. Standard library only, Python
3.12 or later.

This is a port of behaviour, not of structure. Much of pi-dcp copes with Pi
(identity joins, provider adapters, generations, mutexes, dialogs). Here the
messages arrive as one consistent list, so none of that exists.

## Use in Vibe

Two ways, both on branches of Vibe and in no release:

- **As an extension** (`feat/python-extensions`):
  `ln -s /path/to/pi-tools/vibe/dcp-python ~/.vibe/extensions/dcp`, then restart
  Vibe. `/dcp` works like in pi-dcp. Settings and statistics are in
  `~/.vibe/extension-data/dcp`.
- **Built in** (`feat/builtin-dcp`): `vibe/app_server/_dcp` is a copy of
  `dcp_engine`, switched on with `[dcp] enabled = true`. After a change here, copy
  the files again: `cp dcp_engine/*.py <vibe>/vibe/app_server/_dcp/`.

`tests/e2e_vibe.py` runs the extension in Vibe's terminal UI; the file says how.

## Layout

| File | Content |
| --- | --- |
| [engine.py](dcp_engine/engine.py) | One session: when each rule runs |
| [units.py](dcp_engine/units.py) | Protocol units, labels, eligibility |
| [compression.py](dcp_engine/compression.py) | The `compress` call: checks, blocks, refusals, receipt |
| [state.py](dcp_engine/state.py) | Stored operations and what they add up to |
| [render.py](dcp_engine/render.py) | Labels, blocks and nudges in a request |
| [pruning.py](dcp_engine/pruning.py) | Duplicates, question inputs, sweep |
| [protected.py](dcp_engine/protected.py) | Protected tools and file patterns |
| [nudges.py](dcp_engine/nudges.py) | When to ask for a compression |
| [search.py](dcp_engine/search.py), [stemmer.py](dcp_engine/stemmer.py) | `search_compressed`: BM25 as MiniSearch computes it |
| [commands.py](dcp_engine/commands.py) | `/dcp` |
| [config.py](dcp_engine/config.py) | Settings |
| [view.py](dcp_engine/view.py) | Host messages in, edits out |
| [stats.py](dcp_engine/stats.py) | Savings and their ledger |
| [prompts.py](dcp_engine/prompts.py) | Texts for the model, copied from pi-dcp |
| [jscompat.py](dcp_engine/jscompat.py) | Where JavaScript and Python count differently |
| [entry_log.py](dcp_engine/entry_log.py) | Storage |

## Test

```sh
python -m pytest -p no:cacheprovider -q tests
DCP_PARITY_SEEDS=600 python -m pytest -p no:cacheprovider -q tests   # long run
```

[test_parity.py](tests/test_parity.py) runs each conversation through this package
and through [vibe-dcp](../vibe-dcp/README.md), which runs pi-dcp's own source, and
compares every edit, notice, tool result and command text. It needs Node.js 24
and pi-dcp's dependencies; without Node.js or vibe-dcp it is skipped.
[test_engine.py](tests/test_engine.py) covers what the comparison cannot.

## Differences from pi-dcp under vibe-dcp

Meant:

- Ids, the search refs made from them, and dates differ.
- The guidance does not contain the `mcp_<server>__<name>` sentence.
  `/dcp status` does not speak of Pi's compaction.
- `/dcp debug` has no lines for generations, baselines, the API, the provider
  adapter or the join. These are Pi's machinery.
- The receipt of a compression is drawn in the style `full` (`cards.py`), and a click opens
  the summaries. A Vibe without cards shows it as text.
- Settings that only steer Pi's UI do not exist: `receiptStyle`,
  `pruneNotificationType`. Settings that pi-dcp reads and never uses are also
  gone: `debug`, `compress.showCompression`, `compress.summaryBuffer`. A stored
  file that has them loads.
- `compress.permission: "ask"` asks in Vibe's question box, and waits without pi-dcp's
  limit of 30 s. Where nobody can answer, as in `vibe -p`, it refuses.
- Vibe's automatic compaction is held off while the rules are at work
  (`ContextAnswer.manages`), as pi-dcp cancels Pi's. The model may not start one with
  Vibe's tool `compact_context` either. `/compact` and a compaction after a refused
  request still happen.
- A refused tool call raises `ToolError`; the text is the same.
- `/dcp` and the tools answer that they are not available before the first
  request. A tool may have any `<prefix>__` name.
- `project` of `Dcp` is the folder that protected file patterns resolve against.
- `/dcp status` names the settings store as the configuration when it holds
  anything.
- An invalid setting is left out alone, and percentages that do not fit together fall
  back to their defaults. pi-dcp ignores the whole file. An invalid
  `compress.permission` counts as `ask`. Vibe says so when the session starts, and so do
  `/dcp status` and `/dcp reload`. `/dcp set` does not save into a file that would still
  be invalid. A file that is not JSON gives the defaults, also with a notice.

Where vibe-dcp or pi-dcp behaves by chance or fails:

- A command (`decompress`, `manual`, `sweep`) typed after a message that got no
  reply stays. vibe-dcp forgets it for a turn, because it rebuilds its state from
  the messages up to the last reply.
- An empty reply inside a compressed range is dropped. vibe-dcp fails the request.
- A reply that is only a copied label is sent as it is. vibe-dcp empties it, and Vibe
  refuses that together with all other edits.
- Two active blocks that start at the same message (possible after `recompress`):
  the wider one is shown. pi-dcp orders them by their random ids.
- `/dcp decompress` without a current label lists blocks in the order they were
  made. pi-dcp orders them by their random ids.
- A stored operation that does not apply is ignored. pi-dcp switches itself off.

Small limits:

- The 256 KiB limit of one `compress` call is measured on this package's stored
  form, which is a little smaller than pi-dcp's.
- Search: two different texts with equal scores can order differently in the
  last bit of a float; letters outside the Basic Multilingual Plane are not
  word letters.

Not ported, because the host cannot produce it: host context edits, images, shell
(`!`) messages, native compaction summaries, thinking parts, aborted replies,
`old-error-input` pruning and version-1 entries of old Pi sessions.
