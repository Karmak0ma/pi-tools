# vibe-dcp-mcp

[pi-dcp](../../pi/pi-dcp/README.md) for Mistral Vibe: the model compresses older
work into summaries, can search what they replaced, and duplicate tool output is
pruned. Vibe's stored history does not change.

This is an adapter, not a second implementation. It runs pi-dcp's own source,
unchanged, and plays the part of Pi for it. The two directories must stay next to
each other as they are in this repository.

## Requirements

- A Vibe with context tools (`context_tool` in `[[mcp_servers]]`). No released
  version has them: they are on the branch `feat/context-extensions`.
- Node.js 24 or later, and pi-dcp's dependencies: `npm install` in `pi/pi-dcp`.
- Linux, macOS or WSL.

## Install

In `~/.vibe/config.toml`, with the path of your checkout:

```toml
[[mcp_servers]]
name = "dcp"
transport = "stdio"
command = ["node", "/path/to/pi-tools/vibe/vibe-dcp-mcp/src/server.ts"]
context_tool = "transform_context"

# Otherwise Vibe asks before each compression and each search.
[tools.dcp_compress]
permission = "always"
[tools.dcp_search_compressed]
permission = "always"
```

For the `/dcp` command, in `~/.vibe/hooks.toml`:

```toml
[[hooks]]
name = "dcp"
type = "pre_agent"
match = "main"
command = "node /path/to/pi-tools/vibe/vibe-dcp-mcp/src/hook.ts"
```

And, so that Vibe knows and completes `/dcp`:

```sh
ln -s /path/to/pi-tools/vibe/vibe-dcp-mcp/skills/dcp ~/.vibe/skills/dcp
```

The server receives the whole conversation, subagents' included. It sends nothing
over the network.

## Commands

`/dcp` works once the session has had a first message.

| Command | Effect |
| --- | --- |
| `/dcp` | Show the settings |
| `/dcp set <name> <value>` | Change one, for example `/dcp set nudge.maxContextPercent 60` |
| `/dcp status`, `context`, `debug`, `stats` | As in Pi |
| `/dcp compress [focus]` | Ask the model for a compression now |
| `/dcp decompress [N or bNNNN]`, `recompress [N or bNNNN]` | As in Pi |
| `/dcp sweep [N]`, `manual [on or off]`, `reload` | As in Pi |

Some answers still speak of Pi, because the text is pi-dcp's.

## Files

All in `~/.vibe/dcp`, or in `VIBE_DCP_DIR`. If you set that, set it for Vibe and
in the server's `env`: the hook and the server must agree.

- `dcp.jsonc`, `dcp_settings.json`: settings, with pi-dcp's names and meaning.
  They are apart from Pi's.
- `dcp_stats.jsonl`: savings over all sessions.
- `sessions/`: the blocks and pruning decisions, a file for each conversation. It
  holds the summaries. Without its file, a conversation is sent uncompressed
  again. Nothing deletes old files.

## Compared with pi-dcp

The same code decides, so these are the same: labels, block rules and merging,
protected output, recall cues, search, pruning and when it takes effect, nudges
and their thresholds, manual mode, statistics, and the guidance the model gets.
State follows a restart, a fork and a rewind.

What Vibe does not allow, or does differently:

| In Pi | In Vibe |
| --- | --- |
| Settings menu | `/dcp set` |
| Coloured receipt and its styles | Plain text, inside the folded tool row and as a notice; `receiptStyle` has no effect |
| Statistics screen | The same tables as text |
| Labels the model imitates are removed from its reply | Removed from what the model is sent; the reply on screen keeps them |
| pi-dcp stops Pi's compaction at the threshold | Vibe's own compaction stays on. It goes by the size that is really sent, so it seldom starts. If it does, the blocks and the text behind them are gone: pi-dcp starts again from Vibe's summary |
| A request too large to send is stopped | It is sent, and Vibe compacts if the provider refuses it |
| `compress.permission = "ask"` | Vibe's permission for the tool decides |
| The tools disappear for an excluded model | They stay in the list and answer that they are unavailable |
| Project settings | Not read: Vibe does not say whether the folder is trusted |
| Dates in search results | When this adapter first saw the message |
| Cache warming | Vibe has none |

## Development

```sh
npm run check
```

`test/e2e_vibe.py` runs it in Vibe's terminal UI against a mock model; the file
says how. `src/pi-stub.ts` stands in for Pi's packages: when pi-dcp imports a new
name from them, the server does not start until the name is there.

## License

[Apache License 2.0](../../LICENSE), like [pi-dcp](../../pi/pi-dcp/README.md#license).
