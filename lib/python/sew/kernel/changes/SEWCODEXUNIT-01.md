# Codex rubric replies and work-unit diagnostics

The judge transport reads Codex’s last-message file as UTF-8, including in
work units started under an ASCII locale. Masked adapter failures produce one
line on `insight unit run` stderr with the exception class and the Searchlight
module and function. Result files retain the existing `runner_failure` schema.
