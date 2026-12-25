# SEARCHLIGHTCIDIET-01

Standalone CI skips tests for prose-only diffs once it excludes known test
inputs. Selection follows Python imports and static data paths, including
fixtures addressed relative to a test file. A dynamic fixture path can claim
files under a specific static directory prefix. Unmapped inputs fall back to
the full suite. Explicit `DATA_TESTS` entries cover inputs with indirect paths,
and published report inputs select their report and site readers.

The offline runner distributes tests with `pytest-xdist --dist worksteal`.
