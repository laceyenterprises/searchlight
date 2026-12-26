# Repair topic brief answers and rerun selected questions

Topic briefs repair citation placement and split multi-sentence items before
checking the answer against verified claims. Advisory questions supplied as text
become lists, and invalid entries are dropped. The brief records repairs on
individual attempts. Writer retries include the previous reply and the failure
reason. `--attempts` sets the answer writer's limit from 1 to 4, with a default of 2.

For the answers style, `--questions ID,ID` updates selected questions in an
existing brief for the same run. The command rebuilds the Markdown and HTML,
refreshes affected summaries, and adds the rerun's calls to the brief total.
