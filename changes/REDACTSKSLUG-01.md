# Preserve citation slugs in research artifacts

SEW keeps citation URL slugs that begin with the generic `sk-` key prefix
intact in saved transcripts and final answers. A token is a slug only
directly after `/` and only when it is all lowercase words: three or more
hyphen-separated `[a-z0-9]` segments of up to 24 characters, two or more with
three letters, an optional trailing hyphen, and nothing token-like after it.
Mixed-case keys in paths, and any key in a query string, JSON value or bare
text, keep their typed redaction markers.
