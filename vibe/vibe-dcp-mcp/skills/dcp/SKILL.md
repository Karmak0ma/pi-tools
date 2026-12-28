---
name: dcp
description: The user's /dcp command for pi-dcp, which compresses the context. Never load this skill yourself.
---

If the user's message asks for a pi-dcp compression pass, the command worked: do
what the message asks and ignore the rest of this text.

If the message is only `/dcp` with its arguments, it did not reach pi-dcp: its
`pre_agent` hook is not set up or did not run. Tell the user this, and that the
README of `vibe-dcp-mcp` describes the hook. Do nothing else.
