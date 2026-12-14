# GRADESURROGATE-02 — Clean captured pages before verification

Grading replaces unpaired surrogates with U+FFFD in newly captured pages before
saving or using them, including grounding redirects and nested keys and values.
Verification uses the same page data on the first run and on resume. Hashing also
replaces unpaired surrogates before UTF-8 encoding.

Clean and previously saved pages retain their existing verification digests.
