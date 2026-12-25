# dcp_engine interface

`dcp_engine` holds pi-dcp's rules in Python. It knows nothing of Vibe: a host
gives it messages and storage, and gets edits. Standard library only, Python
3.12+, relative imports only (the package is copied into other trees).

```python
@dataclass(frozen=True, slots=True)
class ContextRequest:
    messages: Sequence[Message]      # see below
    turn_id: str | None
    model: str
    provider: str | None
    context_window: int | None
    context_tokens: int | None       # provider-reported total of the last agent call

@dataclass(frozen=True, slots=True)
class ContextAnswer:
    edits: list[dict[str, Any]]      # see below
    notices: list[str]               # shown to the user, not to the model
    manages: bool = False            # hold off the host's automatic compaction

@dataclass(frozen=True, slots=True)
class CommandAnswer:
    text: str                        # shown to the user
    prompt: str | None = None        # send this to the model as the user's message

@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str                        # "compress" | "search_compressed"
    description: str
    input_schema: dict[str, Any]

class SettingsStore(Protocol):
    location: str                                  # named to the user, e.g. a path
    def load(self) -> Mapping[str, Any]: ...       # nested patch over the defaults
    def save(self, patch: Mapping[str, Any]) -> None: ...  # nested, one changed key

class Dcp:
    def __init__(self, *, session_id: str, log: EntryLog, settings: SettingsStore,
                 stats_path: Path | None = None, project: str = "",
                 tool_prefix: str = "") -> None: ...
    def transform(self, request: ContextRequest) -> ContextAnswer: ...
    def project_for_compaction(self, messages: Sequence[Message]) -> list[dict]: ...
    def asks_before(self, name: str) -> bool: ...
    def call_tool(self, name: str, call_id: str, arguments: Mapping[str, Any], *, approved: bool = False) -> str: ...
    def command(self, args: str) -> CommandAnswer: ...   # what follows "/dcp"
    def status_line(self) -> str: ...                    # short, e.g. "DCP 2 blocks, 41k saved"

def tool_specs() -> list[ToolSpec]: ...
COMMANDS: list[tuple[str, str, str]]   # subcommand, argument hint, description
```

- All methods are synchronous and are never called at the same time for one `Dcp`.
- When `asks_before(name)`, ask the user first and pass their yes as `approved`. Without
  it the call is refused.
- `call_tool` raises `ToolError(str)` for a refused call; the text goes to the model.
- `transform` calls `log.show(request.messages)` itself. The host may do so before, for
  `project_for_compaction` too: the engine keeps its own record of what it saw last.
- A new `Dcp` over the same log must continue exactly where the last one stopped
  (same edits for the same messages): restart, resume and fork depend on it.
- `project_for_compaction` returns only the edits that put blocks and pruned
  results in place: no labels, no nudges, no guidance, no new decisions, nothing stored.

Messages: `{index, role: system|user|assistant|tool, text}`; user may have
`context: True` (written by the harness, not a user turn); assistant has
`tool_calls: [{id, name, arguments}]`; tool has `tool_call_id, name, outcome:
success|failure`. Tools may be named `compress` or `<prefix>__compress`.

Edits (indexes refer to the request's messages; all or nothing):
`{type: replace, start, end (exclusive), text}`, `{type: insert, index, text}`,
`{type: append, index, text}` (not on assistant), `{type: set_tool_result, index,
text}`, `{type: set_reply, index, text?, arguments?: {call_id: object}}`. None leaves a
reply without text and without calls.
