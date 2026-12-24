# Work-unit fixture control directory

Bind the fixture runner with `--controls` so it can find its shared control
directory when a host clears the environment. Pass that directory to
`sew insight unit conformance` with `--fixture-controls` and use it for any
fixture admission the host runs. Both flags take precedence over
`WORK_UNIT_FIXTURE_CONTROL_DIR`. Local conformance can allocate a temporary
directory when neither source is set.
