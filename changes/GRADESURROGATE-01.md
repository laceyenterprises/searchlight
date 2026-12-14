# GRADESURROGATE-01 — Keep grading when a verify page contains unpaired surrogates

The shared JSON writer replaces unpaired UTF-16 surrogate code points in keys
and values with U+FFFD before writing UTF-8. This lets grading save the verify
page and continue. Valid Unicode retains its existing output bytes, and a
failed write still removes its temporary file.

Keys that collide after replacement get numeric suffixes as needed, preserving
their values and any existing valid keys. Output keys are sorted after cleaning.

The pre-registration records the fix and reuse of earlier grading files. The
grading method, prompts, models, pins and versions are unchanged.
