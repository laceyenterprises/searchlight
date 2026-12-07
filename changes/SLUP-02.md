# SLUP-02 — pin and record GAP judge models

GAP brief judges ran on each harness's default model, so a CLI update could
change the grader between batteries. `gap calibrate` and `gap run` now take
`--judge-model` (the claude-code primary) and `--second-judge-model` (the codex
second judge). Both reach `HarnessJudgeTransport` as `model_id` through
`default_brief_judges` in `sew/gap/judges.py`, and are checked as safe model
ids. `--second-judge-model` is refused when `SEW_GAP_JUDGES=claude-code` leaves
no second judge.

The calibration record and the battery's `runner-state.json` record `judges`
(judge id, model id, origin) and `judge_warnings`. A battery whose judges differ
from its calibration's is refused with a message naming both sets, before any
state is written. An unverifiable comparison requires
`--allow-unverified-judges` to start a battery and is recorded in its warnings.
Brief calibration checkpoints record the judges before grading. Calibration
and battery resumes require known judge model IDs and the original judge IDs,
model IDs and model origins. Start a fresh run if the saved evidence lacks
verifiable judges. Each graded judge entry in `brief_grade.py` records the
model id, or `unrecorded`.

Without a second judge flag, GAP resolves the Codex config model before
checking compatibility and passes it explicitly to each Codex judge call. The
manifest records the config origin. Judges with unknown model IDs use the
harness default and are recorded as `unrecorded`, with a warning.
`RUNBOOK-gap.md` documents the baseline pins,
`claude-opus-5-5` on claude-code and `gpt-6.1-sol` on codex.

Existing calibrations and published reports are unchanged; this ticket adds
fields and a refusal and does not change what any battery measures. `gap
recalibrate` and `gap agree` take no judge flags in this change.

Vendor facts, accessed 2026-12-06:

- `claude-opus-5-5` is listed as an API model id in the Claude API ID row of
  <https://platform.claude.com/docs/en/about-claude/models/overview>.
- `gpt-6.1-sol` is not on the OpenAI API models page
  (<https://developers.openai.com/api/docs/models>), whose visible cards show
  `gpt-6.2-sol` and `gpt-6.1-terra`. The Codex models page
  (<https://learn.chatgpt.com/docs/models>) reportedly mentions it in a part
  of the page this check read only as a summary. The runbook keeps the
  ticket's `gpt-6.1-sol` pin as given. Confirm the id against the Codex page
  before the first pinned battery.
