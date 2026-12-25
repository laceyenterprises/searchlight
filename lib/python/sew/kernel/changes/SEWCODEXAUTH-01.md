# Codex work-unit sign-in

Codex work units prefer an explicit `OPENAI_API_KEY`, then the login supplied
in `WORK_UNIT_CODEX_AUTH_JSON`, then an existing `CODEX_HOME` login. Native
collection and rubric grading use the same order.
Native collection settles usage according to the selected credential.

The runner writes the vended login as `auth.json` with mode `0600` in the
isolated Codex home with mode `0700`. It removes that home when execution
finishes, including on failure or cancellation. A malformed vended login
holds the work unit with `sign_in_required`. The login variable stays out of
the Codex child environment.
