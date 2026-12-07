"""Create a starter topic file."""

from pathlib import Path

from .catalog import TopicError
from .guards import private_path

_TEMPLATE = """\
# Use a short lowercase ID containing letters, digits or hyphens.
topic: example-topic
title: Example research topic
context: Describe what the research should help you understand.
visibility: private  # Change to public only for a topic that can be shared.
# Quote text that YAML could read as a number, date or boolean.
# For example, use "NO" for Norway and quote numeric terms or IDs.
# jurisdiction: Example jurisdiction
defaults:
  freshness_days: 365
  questions_per_cluster: 3  # Set to 0 to use only explicit questions.
sources:
  prefer: [regulator.example.gov]
  avoid: []
never_send: []  # List terms that must never reach a research vendor.
# arms: [exa.research]
# max_usd: 10
keywords: []
clusters:
  - id: rules
    label: Rules
    description: Find the applicable rules and their effective dates.
    terms: [effective dates]
questions:
  - text: When do the rules take effect?
    priority: normal  # high, normal or low
"""


def init_topic(path: str | Path) -> Path:
    """Write a private starter file without replacing an existing file."""
    target = private_path(path)
    try:
        with target.open("x", encoding="utf-8") as output:
            output.write(_TEMPLATE)
    except FileExistsError:
        raise TopicError("topic file already exists") from None
    except OSError:
        raise TopicError("cannot write topic template") from None
    return target
