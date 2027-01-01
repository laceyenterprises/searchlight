# Preserve citation slugs in research artifacts

SEW keeps citation URL slugs that begin with the generic `sk-` key prefix
intact in saved transcripts and final answers. A token is a slug only
directly after `/` and only when it is all lowercase words: three or more
hyphen-separated `[a-z0-9]` segments of up to 24 characters, two or more with
three letters, an optional trailing hyphen, and nothing token-like after it.
Mixed-case keys and UUID-shaped bodies keep their typed redaction markers.
The slash check applies in any context, including a query or JSON value
beginning with `/`.

Short citation slugs such as `sk-telecom-ai`, `sk-on-ev-battery`,
`sk-hynix-q3-up`, `sk-hynix-2026` and `sk-innovation` still redact because
they lack two qualifying segments after `sk-`.
