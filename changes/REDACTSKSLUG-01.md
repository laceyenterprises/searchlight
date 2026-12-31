# Preserve citation slugs in research artifacts

SEW keeps citation URL slugs that begin with the generic `sk-` key prefix
intact in saved transcripts and final answers. A token is kept only when the
character before it is `/`, wherever that is (a URL path, or a path inside a
query value such as `?next=/...`), and the token is a citation slug:

- lowercase `[a-z0-9]` segments joined by hyphens, an optional trailing
  hyphen, and nothing token-like after it;
- a word counts only when it is letters alone, so hex and UUID segments, which
  carry digits, never qualify, and a UUID-shaped body never passes;
- a long slug has two or more segments of up to 24 characters, two of them
  words of three or more letters;
- a short slug (a company name and a topic, such as `sk-telecom-ai` or
  `sk-hynix-2026`) is at most 24 characters, its first segment a word of four
  or more letters and every other segment letters or at most four characters.

A token with an uppercase letter, a UUID or hex body, or no `/` before it,
including any value straight after `=` in a query string, in JSON or in bare
text, keeps its typed redaction marker.

Known limit: a short slug led by a name of under four letters
(`sk-on-ev-battery`) redacts; the same name in a longer headline slug with two
words passes.

The publication secret scan (`scripts/publication-gates.py`) uses the same
rule, loaded from `sew/provider_errors.py`, so an artifact that cites such a
URL is not reported as a provider key, and a key in a path still is.
