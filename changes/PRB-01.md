# PRB-01 — validate persona study sets and protect creator identities

`sew persona set validate --set <id>` checks `catalogs/persona/<id>.yaml` offline.
The version 1 set declares inline personas, a creator panel, public job-board IDs,
and the five task families. The panel uses the set's freeze date. A creator needs
at least 10,000 followers on one platform and a public post within 90 days on a
listed account, including the freeze date and day 90. The set author attests to
each creator's public professional status. Account follower counts and post
dates can be omitted or set to `null`. Creator IDs must be unique across the
declared panel, including rows removed by opt-outs. Filtering may leave an empty
panel.

Copy `catalogs/persona/persona.template.yaml` to describe a persona. In a study,
`target_orgs` on a persona references IDs in the set's organization list. The
adjacent `optout.txt` is required, and the catalog ships an empty list with usage
comments. Opt-outs apply to the entire creator and carry matched account aliases
forward. Discovery matching trims and case-folds platform names and refuses
malformed platform names and non-text display names. Handle and display-name
matching ignores Unicode format and default-ignorable characters, applies NFKC,
and case-folds. Display-name matching also collapses whitespace. A leading `#`
starts a comment, and handle entries also accept inline comments. A `name:`
entry matches the full display name, including any `#`. If whitespace precedes
an embedded `#`, it also matches the text before that `#` for compatibility with
legacy inline comments. Put comments about name entries on separate lines.
Pass the loaded policy to discovery filtering before producing any artifacts.
The discovery publication projection emits only a label and follower count. It
uses `voice-NN` for public professional creators below the floor or without a
qualifying count.

Offline tests cover the CLI, round-trip, invalid input, both eligibility
boundaries, opt-out matching and alias removal, and the discovery projection.
The loader assesses evidence in the set as supplied by its author. Set validation
makes no network calls to verify the profile or its reported metrics.
