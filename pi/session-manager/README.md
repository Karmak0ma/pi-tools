# session-manager

`/sm` opens a full-screen session browser for every folder:

- folders pane (`All` plus each session folder), session list with last activity, and a preview of the last assistant reply with metadata;
- fuzzy search on titles ([uFuzzy](https://github.com/leeoniya/uFuzzy)) and word search in the session text;
- archive, rename, delete, sort by activity/created, "this folder", subagent sessions (folded under their parent when the link is known).

It also gives each new session a short title made by a small model from the first prompt.

## Keys

| Key | Action |
|---|---|
| `↑↓` / `jk` | move |
| `PgUp` `PgDn` | move half a page |
| `g` `G` | go to first / last entry |
| `Enter` | open session (from folders: go to list) |
| `→` | read the whole session in the right pane (from folders: go to list) |
| `←` | folders pane |
| `/` | search (Enter keeps the filter, Esc clears) |
| `a` | archive / unarchive |
| `r` | rename (writes the index and a `session_info` name) |
| `d` `d` | delete: press `d` twice; any other key cancels. Uses the `trash` CLI if installed, else deletes for good (same as `/resume`). The current session cannot be deleted. Subagent histories of the session stay. |
| `Space` | fold / unfold subagents |
| `n` | new session |
| `s` `.` `c` `t` | sort, show archived, this folder, show subagents |
| `Esc` | clear search, then close |

In the session pane (`→`): `↑↓`/`jk` scroll one line, `PgUp` `PgDn` scroll half a page, `g` `G` go to the top / bottom, `Enter` opens the session, `←`/`Esc` go back to the list. It shows the active branch: your messages, assistant text, and one line per tool call. Thinking and tool results are left out.

The pane reads the session file only when you press `→`, and keeps it in memory only while the pane has focus. Nothing is copied to disk. The file is streamed, so very large sessions (hundreds of MB, mostly tool results) load in about a second.

## Why not `/resume` and `pi -r`

Pi handles both before extensions run and has no hook to replace that picker. This extension adds `/sm` instead.

## Titles

- Saved in `~/.pi/agent/session-manager/index.json` (with the archive flags). Old sessions are not back-filled.
- Also set as the Pi session name, but only when the session has no name. Subagents keep their `--name` (for example `explore`, the Herdr pane title). The list shows them as `explore - <title>`.
- Session files are not changed for titles or archiving: writing to a file changes its mtime, which is the "last activity" time.

## Config

`~/.pi/agent/session-manager.json` (all keys optional):

```json
{ "titleModel": "openai-codex/gpt-6-luna", "generateTitles": true }
```

## Files

- `~/.pi/agent/session-manager/index.json`: titles and archive flags. Keep it.
- `~/.pi/agent/session-manager/scan-cache.json`: scan cache. Safe to delete; it is rebuilt.

## Performance

A worker thread scans the files, so the UI does not freeze. The first scan of ~3,400 sessions takes about 15 s; the list fills while it runs. Later opens read only new or changed files (about 0.3 s). The worker keeps the search text; the UI asks it for body matches.

## Subagent sessions

They are in nested `pi-subagent-*` directories, which Pi's own list does not read. Nested subagents link to the session one level up. subagents-vflo writes a `parent-session` file with the parent session path into each subagent directory; it links the subagent to its parent. Older top-level subagent directories do not have this file and show without a parent.
