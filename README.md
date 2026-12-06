# pi-tools
Set of extensions and themes for pi coding agent

## Git review

[herdr-review](pi/herdr-review/README.md) opens a file list and unified Git diff inside Pi's terminal, with no browser or Herdr requirement. When running inside Herdr, it opens a focused split on the right with an Agents-list entry named `review` instead. Click a source row's `[+]` to add an inline comment, save with Ctrl+S, and submit unsent notes as feedback to Pi. Sent revisions remain visible; `n`/`p` navigate comments and `r` refreshes the diff. Open it with `/review` or Alt+R after installing the Pi extension; the Herdr launcher is optional. Use `/review develop...HEAD` to review committed changes since the merge base with another branch.

## Session browser

[session-manager](pi/session-manager/README.md) adds `/sm`: a full-screen browser with folders, search, preview, archive, rename and subagent sessions. It also gives new sessions a short title made by a small model (configurable).

## DCP setup

[pi-dcp](pi/pi-dcp/README.md) supports model-specific exclusions through `disabledModels` in its extension configuration. Keep Pi's `compaction.enabled` set to `true`: DCP blocks normal threshold compaction only for models where DCP is enabled and healthy. Excluded models use Pi's normal compaction. Manual compaction and overflow recovery remain available for all models.

If you followed the older instruction to disable Pi compaction, enable it once in Pi settings and run `/reload`. See the [DCP installation instructions](pi/pi-dcp/README.md#installation) and [model exclusion configuration](pi/pi-dcp/README.md#disable-dcp-for-specific-models) for details.

## Pi dependency policy

Extensions use `"*"` for Pi-provided package dependencies so a Pi update does not require changing extension version ranges. Pi supplies these packages at runtime; do not bundle a separate runtime copy. Development dependencies also use `"*"` where local typechecking needs them.

Package lockfiles record exact development installs for repeatable checks, not a required Pi host version. To test against a newer Pi release, update the Pi packages in the affected extension with `npm update`, then run its checks. A wildcard does not guarantee API compatibility: keep capability checks and rerun tests after Pi updates. Historical version-adoption plans do not override this policy.
