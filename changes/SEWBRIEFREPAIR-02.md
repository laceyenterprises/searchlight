# Recover topic brief answers after sentence check failures

Topic briefs split multi-sentence answer items within the six-item limit and
join overflowing items with semicolons. Sentence checks recognize more legal
abbreviations and give the writer the offending text on a retry.

On the final attempt, deterministic checks can remove failing items and send
the rest to the support judge when at least two remain. Attempts record the
dropped indices and reasons, and the rendered answer shows the count.

The brief output directory holds rejected answer writer replies in
`rejected-replies.jsonl` by default. Use `--no-keep-rejected` to disable it.
