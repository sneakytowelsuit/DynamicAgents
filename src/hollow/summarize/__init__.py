"""Approval summaries: what approvers see INSTEAD of the requester's prompt (docs/approvals-v2.md).

`build_summarizer(config.approvals.summarizer)` -> a `hollow.core.types.Summarizer`. The LLM
summarizer falls back to the template one on any failure, so a summary always exists.
"""

from hollow.summarize.factory import build_summarizer
from hollow.summarize.llm import SYSTEM_PROMPT, LLMSummarizer, scrub
from hollow.summarize.template import TemplateSummarizer, template_summary

__all__ = [
    "SYSTEM_PROMPT",
    "LLMSummarizer",
    "TemplateSummarizer",
    "build_summarizer",
    "scrub",
    "template_summary",
]
