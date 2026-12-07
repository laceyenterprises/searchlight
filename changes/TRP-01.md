# TRP-01 — Prepare private research topics

`sew topic init --topic PATH` writes a commented YAML starter, and
`sew topic validate --topic PATH` reports field errors together and checks the
location of private files. Topic files default to private. The path guard finds
Git worktrees by looking for `.git` entries along the resolved path. Worktrees
configured externally, such as a bare dotfiles repository used with
`--work-tree`, are outside that check. The outbound guard reports a matching
`never_send` term by its zero-based index.

INS can plan and execute a set supplied as a path, including the
`<topic>.set.json` filename used by topic freeze. The file loader shares the
catalog validation and resolves any baseline beside the set file.

Offline tests cover template creation, validation, Git worktrees and symlinks,
Unicode and URL-encoded request text, INS set validation, and byte-for-byte
compatibility of the INS dry-run output.
