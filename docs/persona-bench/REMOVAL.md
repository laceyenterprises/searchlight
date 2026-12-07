# Removal and opt-out policy

The persona research bench names some public creators, because it checks whether each service gets their public
numbers right. Any creator can opt out, and opting out removes them from every Searchlight persona study.

## Who a study names, and what it shows

- **Only public professional creators.** A creator is named only with at least 10,000 followers on one platform when
  the set was frozen, and a public post in the 90 days before that.
- **A creator below that floor** who turns up in a service's results is shown only as `voice-NN`, with a follower
  tier.
- **Only public professional metrics.** Follower counts, posting cadence, engagement on public posts, themes and
  formats, all read from public pages and public APIs.
- **Never collected:**
  - contact details: emails, phone numbers, home locations;
  - personal-life details;
  - anything behind a login.

  A vendor that returns one of these unasked has it dropped before anything is written to disk.
- **No raw post text** and no raw vendor responses are published.
- **Measuring the services, not ranking people.** The panel is a measuring stick for the services. A study does not
  rank creators or tell anyone whom to follow.

## How to opt out

Ask in either of two ways. You only need to give the handles; send nothing else.

- **In public:** [open an issue](https://github.com/laceyenterprises/searchlight/issues/new) titled "Persona opt-out".
  List the handles or profile links to remove. If you know which study names them, add its report link.
- **In private:** use this repository's private report form (Security → Report a vulnerability) with the same
  details. Choose this if you do not want the request itself to be public.

You do not have to prove who you are. Removing a name never harms a study, so every request is honored, including a
request made on a creator's behalf.

## How fast removal happens

| When | What happens |
|---|---|
| Within 2 business days | The request is acknowledged on the issue or the private report |
| Within 7 days | The removal is merged and the site is rebuilt from it. Every published persona study is republished without the creator |
| From then on | Every future study, run and research pack built from this repository leaves the creator out |

## What removal does

1. **The opt-out list.** The handle goes into [`catalogs/persona/optout.txt`](../../catalogs/persona/optout.txt).
   It matches on every platform, or on one platform when written as `platform:@handle`; `name=Display Name` matches
   an exact display name. If you asked for a private removal, the handle goes into a list kept outside the
   repository instead. That list is applied with `--optout` at every publication.
2. **Published studies.** Every published persona study that names the creator is refreshed with
   `sew persona publish --replace`. The creator's rows leave `summary.json`, `REPORT.md`, `dashboard.html` and the
   other files in the bundle. To confirm, the maintainer runs `scripts/check_reports.py` with the removed handles and
   names in `SEW_REPORT_PRIVATE_NAMES` (one per line). The check fails if any published file still contains one, and
   it never prints them. The names come from the environment, so a private removal is never committed.
3. **The site.** It is rebuilt from the refreshed reports, so the study pages stop naming the creator once the change
   is merged and deployed.
4. **Every later stage.** The opt-out list is applied when a study set loads, to discovery output, to research packs
   and at publication. A handle on the list is never queried, and it is dropped from any service's results before
   anything is written.

**What stays.** The aggregate scores of each service stay as recorded at grading time. They describe how well a
service did, not the creator.

## What removal cannot reach

- **Git history.** Earlier commits still contain the published study as it was. Rewriting the public history would
  break every clone and fork. A request to also remove the history is handled case by case.
- **Copies made by others.** Forks, mirrors, search engine caches and research packs that other people built on their
  own machines are beyond the project's control. Those packs leave the creator out the next time they are rebuilt from
  an updated checkout.

## If you run the tool yourself

`sew persona research` and `sew persona remeasure` read the shipped opt-out list, an `optout.txt` beside your persona
spec, and any list you pass with `--optout`. Put your own handles there too: your own profile is never sent to a
vendor. A local `--baseline` file is read on your machine and never sent anywhere.
