"""Readable labels for codes shown in styled output. Imports no Rich.

Explanations of review reasons, reading conditions and unavailable figures reuse the
Markdown report's own wording, so the terminal and the report say the same thing; the
code always stays beside its explanation. Answer labels name a fact's measure the way the
report's summary names the same figure, and otherwise in words formed from the measure.
"""

from ai_cost_intelligence.reporting.markdown_report import REVIEW_REASON_TEXT, UNAVAILABLE_TEXT

__all__ = ["condition_text", "measure_label", "reason_text", "unavailable_text"]

_CONDITION_TEXT = {
    **REVIEW_REASON_TEXT,
    "provisional_billing": (
        "The active bill is provisional: it is not final, so its amounts may change when the "
        "period is invoiced."
    ),
    "adjusted_billing": "The active bill corrects a bill that was previously final.",
}

_MEASURE_LABELS = {
    "estimated_usage_cost": "Estimated usage cost",
    "actual_usage_cost": "Actual usage charges",
    "actual_total_cost": "Total bill",
    "variance_amount": "Usage variance",
    "variance_percent": "Usage variance, percent of the estimate",
    "variance_label": "Usage variance label",
    "residual_amount": "Residual not explained by identified charges",
    "relative_tolerance": "Relative tolerance (a fraction of the estimate)",
}


def reason_text(code: str) -> str | None:
    """The report's explanation of a financial review reason, if it has one."""
    return REVIEW_REASON_TEXT.get(code)


def condition_text(code: str) -> str | None:
    """The explanation of a reading condition, if there is one."""
    return _CONDITION_TEXT.get(code)


def unavailable_text(code: str) -> str | None:
    """The report's explanation of why a figure is not available, if it has one."""
    return UNAVAILABLE_TEXT.get(code)


def measure_label(measure: str) -> str:
    """A fact's measure in words, such as "Usage variance" for variance_amount."""
    found = _MEASURE_LABELS.get(measure)
    if found is not None:
        return found
    words = measure.replace("_", " ").strip()
    return words[:1].upper() + words[1:]
