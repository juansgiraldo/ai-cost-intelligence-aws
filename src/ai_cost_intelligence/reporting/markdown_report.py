"""Render the human-readable report from the JSON report document.

The Markdown is rendered only from the JSON document, never from the run result, so the
two formats cannot disagree: every figure shown here is a value the JSON report holds.
Nothing is calculated. Amounts are shown exactly, with trailing zeros trimmed to two
decimal places and nothing rounded, so a nonzero amount can never be displayed as zero.

Every piece of text that comes from the evidence or the reference files is placed on a
single line and has its Markdown punctuation escaped, so it cannot open a heading, break
a table row, start emphasis or a link, or inject HTML.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ai_cost_intelligence.application.runner import RunResult
from ai_cost_intelligence.reporting.json_report import (
    REPORT_FORMAT_V2,
    REPORT_FORMATS,
    build_report,
)

__all__ = ["display_amount", "render_markdown", "render_markdown_report"]


def render_markdown_report(result: RunResult) -> str:
    """The Markdown report of one run, rendered from its JSON report document."""
    return render_markdown(build_report(result))


def render_markdown(document: Mapping[str, Any]) -> str:
    """Render a JSON report document as Markdown. The document is only read."""
    if document.get("report_format") not in REPORT_FORMATS:
        raise ValueError(f"expected a document in one of the {REPORT_FORMATS} formats")
    sections = [
        _header(document),
        _summary(document),
        _scope(document),
        _financial(document),
        _evidence(document),
        _billing(document),
        _ownership(document),
        _allocation(document),
    ]
    text = "\n\n".join(section.strip("\n") for section in sections if section)
    return text.rstrip("\n") + "\n"


# --- Text, values and tables -------------------------------------------------------------

_ESCAPED = set("\\`*_[]<>|~&#")
_LINE_BREAKS = {" ", " ", "\u0085"}


def _text(value: Any) -> str:
    """Source text made safe for one line of Markdown, including a table cell."""
    out = []
    for char in str(value):
        if char in _LINE_BREAKS or unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp"):
            out.append(" ")
        elif char in _ESCAPED:
            out.append("\\" + char)
        else:
            out.append(char)
    return "".join(out).strip() or "(empty)"


_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+=,-]*")


def _id(value: Any) -> str:
    """An identifier as code when it is safe inside a code span, else as escaped text."""
    if value is None:
        return "Unknown"
    text = str(value)
    if _IDENTIFIER.fullmatch(text):
        return f"`{text}`"
    return _text(text)


def _ids(values: Iterable[Any], empty: str = "None") -> str:
    rows = [_id(value) for value in values]
    return ", ".join(rows) if rows else empty


def display_amount(value: str | None, missing: str = "Not available") -> str:
    """An exact decimal string for display: trailing zeros trimmed to two places.

    Only zeros after the second decimal place are removed, so the value is unchanged and
    nothing is rounded. This works on the text alone and never consults a Decimal context.
    """
    if value is None:
        return missing
    sign = "-" if value.startswith("-") else ""
    integer, _, fraction = value.lstrip("-").partition(".")
    fraction = fraction.rstrip("0").ljust(2, "0")
    return f"{sign}{integer}.{fraction}"


def _usd(value: str | None, currency: str, missing: str = "Not available") -> str:
    return missing if value is None else f"{display_amount(value)} {currency}"


def _plain(value: Any, missing: str = "Unknown") -> str:
    """A count, quantity or other exact value shown as written in the JSON."""
    if value is None:
        return missing
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return _text(value)


def _yes(value: bool | None, missing: str = "Not available") -> str:
    if value is None:
        return missing
    return "Yes" if value else "No"


def _table(headers: Sequence[str], rows: Iterable[Sequence[str]], right: Iterable[int] = ()) -> str:
    aligned = set(right)
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---:" if i in aligned else "---" for i in range(len(headers))) + " |",
    ]
    for row in rows:
        if len(row) != len(headers):
            raise ValueError("table row does not match its header")
        lines.append("| " + " | ".join(cell or " " for cell in row) + " |")
    return "\n".join(lines)


def _place(source: Mapping[str, Any]) -> str:
    return f"{_text(source['file'])} {_id(source['locator'])}"


def _label(source: Mapping[str, Any], v2: bool) -> str:
    """A billing line's name in a table: its locator, qualified by its file in a v2 report,
    where one revision can have several files."""
    return _place(source) if v2 else _id(source["locator"])


def _window(start: str | None, end: str | None) -> str:
    if start is None and end is None:
        return "Unknown"
    return f"{_plain(start)} to {_plain(end)}"


# --- Vocabulary --------------------------------------------------------------------------

REVIEW_REASON_TEXT = {
    "usage_incomplete": (
        "Usage for the period is not complete: a source is declared incomplete or has a "
        "relevant rejection."
    ),
    "consolidation_unresolved": (
        "Some usage evidence is unresolved: a deduplication conflict, an unresolved group or "
        "an ambiguous group."
    ),
    "pricing_incomplete": "At least one request estimate is not priced.",
    "billing_incomplete": "No complete billing revision exists.",
    "stale_active_revision": (
        "A revision later in the chain than the active one is incomplete, so the active bill "
        "may be out of date."
    ),
    "period_not_compared": "Usage or billing is missing on one side of the comparison.",
    "usage_variance_outside_tolerance": (
        "Actual usage charges differ from the estimate by more than the tolerance."
    ),
    "unclassified_charges": "At least one charge could not be classified and is not zero.",
    "consolidation_discrepancy": (
        "Provider and gateway records of the same request disagree on at least one field."
    ),
    "unblended_cost_basis": (
        "The active bill's amounts are unblended costs, because its export has no net-cost "
        "column. The export shows no discount, but discounts it does not show cannot be "
        "ruled out."
    ),
}

COST_BASIS_TEXT = {
    "net_unblended_cost": "net unblended cost (after discounts)",
    "unblended_cost": "unblended cost (before any discount the export does not show)",
}

CHARGE_STATUS_TEXT = {
    "in_both": "In both",
    "only_in_previous": "Only in the replaced bill",
    "only_in_this": "Only in this revision",
}

UNAVAILABLE_TEXT = {
    "no_complete_bill": "no billing revision is complete, so there is no bill to compare with",
    "incomplete_usage": (
        "usage evidence for the period is incomplete or not fully consolidated, so the "
        "estimate would understate or misstate usage"
    ),
    "incomplete_pricing": ("at least one request could not be priced, so no estimate total exists"),
}

INCOMPLETE_TEXT = {
    "declared_incomplete": "declared incomplete",
    "relevant_rejections": "relevant rejections",
}

UNALLOCATED_TEXT = {
    "unattributed_usage": "The share of the pooled weight from requests with no known owner.",
    "ownership_conflict": "The share of the pooled weight from requests whose owner is in conflict.",
    "incomplete_usage": "Usage for the period is incomplete, so no pooled weights were built.",
    "unresolved_consolidation": (
        "Some usage evidence is not consolidated into single requests, so no pooled weights "
        "were built."
    ),
    "incomplete_estimates": (
        "At least one request estimate is not priced, so no estimated-cost weights were built."
    ),
    "no_usage_basis": "The complete evidence yields no positive weight to share the line by.",
    "untagged": (
        "No listed tag resolves to an owner in force at the line's usage start, or the tag "
        "is absent."
    ),
    "tag_conflict": "The line's tags resolve to more than one owner.",
    "no_evaluation_time": "The line has no usage start, so its tags cannot be evaluated.",
    "policy_unallocated": "The policy leaves this charge type unallocated.",
}

OUTCOME_TEXT = {
    "allocated": "Allocated",
    "ownerless_share_unallocated": "Allocated except the ownerless share",
    "blocked": "**Blocked**: nothing allocated",
    "owner_unresolved": "Not allocated: owner unresolved",
    "unallocated_by_policy": "Not allocated by policy",
}

STATE_TEXT = {
    "final": "Final",
    "provisional": "Provisional",
    "adjusted": "Adjusted (corrects a final bill)",
    "incomplete": "No complete bill",
}


# --- Header and summary ------------------------------------------------------------------


def _header(document: Mapping[str, Any]) -> str:
    scenario = document["scenario"]
    scope = scenario["scope"]
    billing = document["billing"]
    currency = scenario["currency"]
    parts = ["# AI Cost Reconciliation Report"]

    if scenario["synthetic"]:
        parts.append(
            "> **Synthetic data.** This scenario is declared synthetic. Its accounts, models, "
            "prices, owners and amounts are fictional and are not real AWS charges."
        )
    if billing["stale"]:
        parts.append(
            f"> **Stale bill.** Every billed figure in this report, including the allocation, "
            f"comes from revision {_id(billing['active_revision_id'])} "
            f"(snapshot {_id(billing['active_snapshot_id'])}), an older bill. Later "
            f"revision(s) {_ids(billing['stale_because'])} are incomplete and were not "
            "applied, so the newer bill is not reported and these figures may be out of date."
        )
    if not billing["complete"]:
        parts.append(
            "> **No complete bill.** No billing revision is complete, so billing figures are "
            "not available and nothing is compared, bridged or allocated. This is not a bill "
            "of zero: the bill is unknown. Usage, per-request estimates and ownership are "
            "still reported."
        )
    if billing["provisional"]:
        parts.append(
            f"> **Provisional bill.** The active revision {_id(billing['active_revision_id'])} "
            "is not final, so its amounts may change when the period is invoiced. Provisional "
            "billing is reported on its own and is not a financial review reason."
        )
    if billing["adjusts_final_revision"]:
        parts.append(
            f"> **Adjusted bill.** The active revision {_id(billing['active_revision_id'])} "
            "corrects a bill that was previously final."
        )
    if billing.get("active_cost_basis") == "unblended_cost":
        parts.append(
            f"> **Unblended cost basis.** The active revision "
            f"{_id(billing['active_revision_id'])} comes from an export without a net-cost "
            "column, so its amounts are unblended costs. The export shows no discount, but "
            "discounts its query left out cannot be ruled out, so financial review is required."
        )

    parts.append(
        f"Scenario {_id(scenario['scenario_id'])}, {_text(scope['provider'])} "
        f"{_text(scope['channel'])}, billing period {_plain(scope['billing_period_start'])} "
        f"(included) to {_plain(scope['billing_period_end'])} (excluded), as of "
        f"{_plain(scenario['as_of'])}. Report format {_id(document['report_format'])}."
    )
    parts.append(
        f"Amounts are exact decimal values in {_text(currency)}. Trailing zeros are trimmed "
        "to two decimal places and no amount is rounded. Negative amounts, such as credits, "
        "keep their minus sign. *Unknown* marks a value the evidence does not state, and "
        "*Not available* marks a figure that could not be produced, with the reason beside it."
    )
    return "\n\n".join(parts)


def _summary(document: Mapping[str, Any]) -> str:
    currency = document["scenario"]["currency"]
    financial = document["financial"]
    period = financial["period"]
    comparison = None if period is None else period["comparison"]
    bridge = financial["bridge"]
    billing = document["billing"]
    review = document["review"]
    ownership = document["ownership"]
    allocation = document["allocation"]
    evidence = document["evidence"]

    unavailable = financial["comparison_unavailable_reason"]
    why = "" if unavailable is None else f" ({UNAVAILABLE_TEXT[unavailable]})"

    if review["requires_review"]:
        review_text = "**Required**: " + _ids(review["reasons"])
    else:
        review_text = "Not required"

    if evidence["usage_complete"]:
        usage_text = "Complete"
    else:
        incomplete = [s["source_id"] for s in evidence["usage_sources"] if not s["complete"]]
        usage_text = "**Incomplete**: " + _ids(incomplete)
    if evidence["consolidation"]["has_unresolved"]:
        usage_text += "; some evidence is not consolidated"

    if billing["complete"]:
        billing_text = (
            f"{STATE_TEXT[billing['state']]}, revision {_id(billing['active_revision_id'])}"
        )
        if billing["stale"]:
            billing_text = "**Stale**: " + billing_text
    else:
        billing_text = "**No complete bill**"

    if comparison is not None:
        position = "within" if comparison["status"] == "matched" else "**outside**"
        percent = comparison["variance_percent"]
        variance = (
            f"{_usd(comparison['variance_amount'], currency)}"
            + ("" if percent is None else f" ({display_amount(percent)}% of the estimate)")
            + f", {position} tolerance"
        )
    else:
        variance = "Not available (no comparison, see the estimated usage cost)"

    if allocation is None:
        allocation_text = "Not available (no complete bill)"
    else:
        allocation_text = (
            f"{_usd(allocation['allocated_total'], currency)} allocated to owners and "
            f"{_usd(allocation['unallocated_total'], currency)} unallocated, of "
            f"{_usd(allocation['total_amount'], currency)}"
        )
        if not document["flags"]["every_line_fully_allocated"]:
            allocation_text += "; not every line is fully allocated"

    rows = [
        ("Financial review", review_text),
        ("Usage evidence", usage_text),
        ("Billing", billing_text),
        (
            "Estimated usage cost",
            _usd(None if period is None else period["estimated_usage_cost"], currency)
            + ("" if comparison is not None else why),
        ),
        (
            "Actual usage charges",
            _usd(
                None if period is None else period["actual_usage_cost"],
                currency,
                "Not available (no complete bill)",
            ),
        ),
        ("Variance (actual usage minus estimate)", variance),
        (
            "Total bill",
            _usd(
                None if period is None else period["actual_total_cost"],
                currency,
                "Not available (no complete bill)",
            ),
        ),
        (
            "Residual not explained by identified charges",
            _usd(None if bridge is None else bridge["residual_amount"], currency)
            + (
                ""
                if bridge is not None and bridge["residual_amount"] is not None
                else " (no comparison, see the estimated usage cost)"
            ),
        ),
        (
            "Ownership",
            (
                f"{ownership['attributed']} attributed, {ownership['unattributed']} unattributed, "
                f"{ownership['conflict']} in conflict, of {ownership['requests']} requests"
            ),
        ),
        ("Allocation", allocation_text),
    ]
    return (
        "## Summary\n\n"
        + _table(("Measure", "Value"), rows)
        + "\n\nFinancial review concerns the reconciliation of usage with the bill only. A run "
        "that needs no review can still have unattributed or conflicting ownership and "
        "unallocated amounts, which sections 5 and 6 report on their own."
    )


# --- 1. Scope and provenance -------------------------------------------------------------


def _scope(document: Mapping[str, Any]) -> str:
    scenario = document["scenario"]
    scope = scenario["scope"]
    references = document["references"]
    files = references["files"]
    pricing = references["pricing"]
    policies = references["policies"]
    currency = scenario["currency"]

    facts = [
        ("Scenario", _id(scenario["scenario_id"])),
        ("Description", _text(scenario["description"])),
        ("Synthetic data", _yes(scenario["synthetic"])),
        ("Provider and channel", f"{_text(scope['provider'])} / {_text(scope['channel'])}"),
        ("Payer account", _id(scope["payer_account_id"])),
        ("Source account", _id(scope["source_account_id"])),
        (
            "Billing period",
            (
                f"{_plain(scope['billing_period_start'])} (included) to "
                f"{_plain(scope['billing_period_end'])} (excluded)"
            ),
        ),
        ("Currency", _text(currency)),
        ("As of", _plain(scenario["as_of"])),
    ]
    reference_rows = [
        ("Rate card", _id(references["rate_card_version"]), _text(files["rate_card"])),
        ("Model catalog", _id(references["model_catalog_version"]), _text(files["model_catalog"])),
        ("Ownership references", _id(references["ownership_version"]), _text(files["ownership"])),
        (
            "Allocation policy",
            _id(references["allocation_policy_id"]),
            _text(files["allocation_policy"]),
        ),
        ("Pricing policy", _id(references["pricing_policy_id"]), "scenario manifest"),
    ]
    policy_rows = [
        (
            "Period reconciliation",
            _ids(
                [policies["reconciliation_policy_id"]]
                if policies["reconciliation_policy_id"]
                else [],
                "Not available (no complete bill)",
            ),
        ),
        (
            "Cost bridge",
            _ids(
                [policies["cost_bridge_policy_id"]] if policies["cost_bridge_policy_id"] else [],
                "Not available (no complete bill)",
            ),
        ),
        ("Request consolidation", _ids(policies["consolidation_policy_ids"])),
        ("Pricing arithmetic", _ids(policies["pricing_arithmetic_policies"])),
        ("Pooled weighting", _ids(policies["pooled_weighting_policy_ids"])),
        ("Allocation rounding", _ids(policies["allocation_rounding_policy_ids"])),
    ]
    settings = [
        ("Required pricing metrics", _ids(pricing["required_metrics"])),
        ("Contract version", _plain(pricing["contract_version"], "None declared")),
        ("Absolute tolerance", _usd(pricing["absolute_tolerance"], currency)),
        (
            "Relative tolerance",
            f"{_plain(pricing['relative_tolerance'])} (a fraction of the estimate)",
        ),
    ]
    warnings = document["warnings"]
    warning_text = (
        _table(
            ("Warning", "File", "Field", "Message"),
            (
                (_id(w["code"]), _text(w["file"]), _text(w["field"]), _text(w["message"]))
                for w in warnings
            ),
        )
        if warnings
        else "None. The loader found no valid but risky configuration."
    )
    return "\n\n".join(
        [
            "## 1. Scope and Provenance",
            _table(("Item", "Value"), facts),
            "### Reference Data and Policies",
            _table(("Reference", "Version or identifier", "File"), reference_rows),
            _table(("Rule", "Policy identifier"), policy_rows),
            _table(("Pricing setting", "Value"), settings),
            "### Configuration Warnings",
            warning_text,
        ]
    )


# --- 2. Financial summary ----------------------------------------------------------------


def _financial(document: Mapping[str, Any]) -> str:
    currency = document["scenario"]["currency"]
    financial = document["financial"]
    period = financial["period"]
    bridge = financial["bridge"]
    review = document["review"]
    parts = ["## 2. Financial Summary", "### Usage Comparison"]

    unavailable = financial["comparison_unavailable_reason"]
    if period is not None and period["comparison"] is not None:
        comparison = period["comparison"]
        rows = [
            ("Estimated usage cost", display_amount(comparison["estimated_cost"])),
            ("Actual usage charges", display_amount(comparison["actual_usage_cost"])),
            ("Variance (actual minus estimate)", display_amount(comparison["variance_amount"])),
            ("Variance, percent of the estimate", display_amount(comparison["variance_percent"])),
            ("Absolute tolerance", display_amount(comparison["absolute_tolerance"])),
            ("Relative tolerance (fraction)", _plain(comparison["relative_tolerance"])),
        ]
        parts.append(_table(("Measure", f"Amount ({_text(currency)})"), rows, right=(1,)))
        if comparison["status"] == "matched":
            status = "The variance is within tolerance."
        else:
            status = "The variance is **outside** tolerance."
        parts.append(
            f"Comparison status {_id(comparison['status'])}; period status "
            f"{_id(period['status'])}. {status}"
        )
        if period["status"] in ("unmatched_usage", "unmatched_billing"):
            parts.append(
                "One side of the comparison is empty: "
                + (
                    "there is usage but no usage charge."
                    if period["status"] == "unmatched_usage"
                    else "there are usage charges but no priced usage."
                )
            )
    else:
        parts.append(f"Not available: {UNAVAILABLE_TEXT[unavailable]}.")
        if period is not None:
            parts.append(
                f"Period status {_id(period['status'])}. The active bill is still read: "
                f"actual usage charges {_usd(period['actual_usage_cost'], currency)}, total bill "
                f"{_usd(period['actual_total_cost'], currency)}. No estimate total exists, so "
                "no variance is stated."
            )

    parts.append("### Request Estimates")
    parts.append(_estimates(document))

    parts.append("### Cost Bridge")
    if bridge is None:
        parts.append("Not available: no billing revision is complete, so there is no bill.")
    else:
        identified = bridge["identified_charges"]
        unclassified = bridge["unclassified_charges"]
        rows = [
            ("Actual usage charges", display_amount(bridge["actual_usage_cost"])),
            (
                f"Identified other charges ({len(identified)} lines)",
                display_amount(bridge["identified_amount"]),
            ),
            (
                f"Unclassified charges ({len(unclassified)} lines)",
                display_amount(bridge["unclassified_amount"]),
            ),
            ("Total bill", display_amount(bridge["actual_total_cost"])),
            ("Estimated usage cost", display_amount(bridge["estimated_usage_cost"])),
            ("Total difference (bill minus estimate)", display_amount(bridge["total_difference"])),
            (
                "Usage difference (actual usage minus estimate)",
                display_amount(bridge["usage_difference"]),
            ),
            (
                "Residual not explained by identified charges",
                display_amount(bridge["residual_amount"]),
            ),
        ]
        parts.append(_table(("Component", f"Amount ({_text(currency)})"), rows, right=(1,)))
        if bridge["residual_amount"] is None:
            parts.append(
                "The differences and the residual are not available, because no usage "
                "comparison exists. The charge components are still shown."
            )
        else:
            parts.append(
                "The residual is the part of the difference between the bill and the estimate "
                "that identified charges do not account for. It consists of the usage "
                "difference and any unclassified charges. The components add up to the total "
                "bill, which shows the arithmetic is consistent. It does not show that the "
                "residual, or any discrepancy, has been explained."
            )
        charge_rows = [
            (
                _place(c),
                _text(c["line_item_type"] or "Unknown"),
                _id(c["charge_type"]),
                "Identified",
                display_amount(c["net_amount"]),
            )
            for c in identified
        ] + [
            (
                _place(c),
                _plain(c["line_item_type"]),
                _id(c["charge_type"]),
                "**Unclassified**",
                display_amount(c["net_amount"]),
            )
            for c in unclassified
        ]
        if charge_rows:
            parts.append(
                _table(
                    (
                        "Line",
                        "Native type",
                        "Charge type",
                        "Classification",
                        f"Amount ({_text(currency)})",
                    ),
                    charge_rows,
                    right=(4,),
                )
            )
        else:
            parts.append("The active bill has no charges other than usage.")

    parts.append("### Financial Review")
    if review["requires_review"]:
        parts.append("Review is **required** for these reasons:")
        parts.append(
            _table(
                ("Reason", "Meaning"),
                (
                    (_id(code), REVIEW_REASON_TEXT.get(code, "Unknown reason"))
                    for code in review["reasons"]
                ),
            )
        )
    else:
        parts.append("Review is not required: none of the financial review conditions holds.")
    flags = document["flags"]
    parts.append(
        (
            "This status covers the financial reconciliation only. "
            + (
                "Every request is attributed. "
                if flags["every_request_attributed"]
                else "Ownership is **not** fully resolved (section 5). "
            )
            + (
                "Allocation is not available. "
                if flags["every_line_fully_allocated"] is None
                else "Every line is fully allocated. "
                if flags["every_line_fully_allocated"]
                else "Not every billing line is fully allocated (section 6). "
            )
            + ("The active bill is provisional." if flags["provisional_billing"] else "")
        ).rstrip()
    )
    return "\n\n".join(parts)


def _records(provider: int, gateway: int) -> str:
    return (
        f"{provider} provider record{'' if provider == 1 else 's'} and "
        f"{gateway} gateway event{'' if gateway == 1 else 's'}"
    )


def _no_primary_text(group: Mapping[str, Any]) -> str:
    """Why a consolidation group has no primary record, from its status and reason."""
    provider, gateway = group["provider_records"], group["gateway_records"]
    records = _records(provider, gateway)
    if group["reason"] == "provider_evidence_not_available":
        return (
            f"Gateway evidence only ({records}). The provider-primary policy needs a provider "
            "record, so no record is primary."
        )
    if group["status"] == "ambiguous":
        return (
            f"Ambiguous: {records} share this request identity, more than one from the same "
            "source, so no record was chosen as primary."
        )
    if group["reason"] == "missing_request_scope":
        return (
            f"Unresolved: the account, region or provider request id is missing ({records}), "
            "so the evidence cannot be joined to a request."
        )
    if group["reason"] == "different_request_scope":
        return f"Unresolved: the records name different request scopes ({records})."
    return (
        f"No record is primary (status {_id(group['status'])}, reason "
        f"{_plain(group['reason'], 'none given')}; {records})."
    )


def _estimates(document: Mapping[str, Any]) -> str:
    currency = document["scenario"]["currency"]
    rows = []
    for request in document["requests"]:
        estimate = request["estimate"]
        if estimate is None:
            if request["primary_observation_id"] is None:
                why = _no_primary_text(request["consolidation"]) + " The request is not priced."
            else:
                why = "The primary record has no estimate in the run result."
            rows.append((_id(request["label"]), "Not priced", "Not available", why))
            continue
        components = "; ".join(
            f"{_id(c['metric'])} {_plain(c['quantity'])} at {_id(c['rate_card_id'])}: "
            + (
                display_amount(c["amount"], "Unknown")
                if c["status"] == "priced"
                else f"Unknown ({_id(c['status'])})"
            )
            + (
                f", candidate rates {_ids(c['candidate_rate_ids'])}"
                if c["status"] != "priced" and c["candidate_rate_ids"]
                else ""
            )
            for c in estimate["components"]
        )
        rows.append(
            (
                _id(request["label"]),
                _id(estimate["status"]),
                display_amount(estimate["total_amount"], "Unknown"),
                components,
            )
        )
    if not rows:
        return "No request was observed."
    return _table(
        ("Request", "Status", f"Estimate ({_text(currency)})", "Components"), rows, right=(2,)
    )


# --- 3. Evidence quality -----------------------------------------------------------------


IDENTITY_SOURCE_TEXT = {
    "admin_metadata": (
        "the governed field {field} of the key's administrator metadata, which LiteLLM "
        "merges with its team's, the team's value winning"
    ),
    "key_mapping": (
        "the authenticated key itself, mapped to an application by an `api_key:` mapping "
        "in the ownership references"
    ),
}


def _gateway_declaration(source_id: str, gateway: Mapping[str, Any]) -> str:
    """How a LiteLLM payload source is placed and owned, as its declaration states."""
    identity = gateway["application_identity"]
    routed = "; ".join(
        f"{_id(row['model_id'])} ({_id(row['model_group'])}) in account "
        f"{row['account_id']}, {row['region']}"
        for row in gateway["routed_models"]
    )
    return (
        f"Usage source {_id(source_id)} holds LiteLLM {gateway['litellm_version']} payloads "
        f"from the gateway namespace {_id(gateway['namespace'])}. A payload names neither "
        "account nor region, so each attempt takes them from the routed deployment it names, "
        f"as the scenario declares: {routed}. Authenticated application identity comes from "
        + IDENTITY_SOURCE_TEXT[identity["source"]].format(field=_id(identity["field"]))
        + ". These are declarations the evidence cannot verify."
    )


def _evidence(document: Mapping[str, Any]) -> str:
    evidence = document["evidence"]
    deduplication = evidence["deduplication"]
    consolidation = evidence["consolidation"]
    sources = evidence["usage_sources"]
    parts = ["## 3. Evidence Quality"]

    parts.append(
        "Usage for the period is "
        + ("complete." if evidence["usage_complete"] else "**incomplete**.")
    )
    parts.append(
        _table(
            (
                "Usage source",
                "Profile",
                "Declared complete",
                "Complete",
                "Raw records",
                "Accepted",
                "Excluded",
                "Relevant rejections",
                "Why incomplete",
            ),
            (
                (
                    _id(s["source_id"]),
                    _id(s["profile"]),
                    _yes(s["declared_complete"]),
                    _yes(s["complete"]) if s["complete"] else "**No**",
                    str(s["raw_records"]),
                    str(s["accepted_observations"]),
                    str(s["excluded_records"]),
                    str(s["relevant_rejections"]),
                    ", ".join(INCOMPLETE_TEXT[r] for r in s["incomplete_reasons"]) or "None",
                )
                for s in sources
            ),
            right=(4, 5, 6, 7),
        )
    )
    for source in sources:
        if "gateway" in source:
            parts.append(_gateway_declaration(source["source_id"], source["gateway"]))

    parts.append("### From Raw Records to Requests")
    totals = evidence["usage_records"]
    rows = [
        ("Raw usage records read", totals["raw_records"]),
        ("Excluded as out of scope", totals["excluded_records"]),
        ("Relevant rejections", totals["relevant_rejections"]),
        ("Usage observations accepted", totals["accepted_observations"]),
        ("Replays set aside (same identity, same content)", deduplication["replays"]),
        (
            "Conflicting identities (same identity, different content)",
            deduplication["conflicting_identities"],
        ),
        ("Unique usage observations", deduplication["unique_observations"]),
        ("Consolidated requests", consolidation["requests"]),
        ("Requests with a provider record", consolidation["requests_with_provider_record"]),
        (
            "Requests with a provider-primary record",
            consolidation["requests_with_primary_record"],
        ),
    ]
    parts.append(_table(("Stage", "Count"), ((label, str(n)) for label, n in rows), right=(1,)))
    parts.append(
        "A raw record is one line of a usage file. An accepted observation is one source's "
        "record of one request. A replay is a redelivered copy of an observation already "
        "kept, and is counted once. A consolidated request joins the provider and gateway "
        "observations of the same request, so a request seen by both sources is one request."
    )

    parts.append("### Excluded Records")
    excluded = evidence["excluded_records"]
    parts.append(
        _table(
            ("Record", "From", "Reason", "Detail"),
            (
                (
                    _place(row["source"]),
                    _id(row["origin"]["id"]),
                    _id(row["reason"]),
                    _text(row["detail"]),
                )
                for row in excluded
            ),
        )
        + "\n\nExcluded records are proved out of scope by their own valid fields. They "
        "could never contribute to this scope's figures and do not affect completeness."
        if excluded
        else "None."
    )

    parts.append("### Relevant Rejections")
    rejections = evidence["relevant_rejections"]
    if rejections:
        parts.append(
            _table(
                ("Record", "From", "Reason", "Field", "Detail", "Completeness cost"),
                (
                    (
                        _place(row["source"]),
                        _id(row["origin"]["id"]),
                        _id(row["reason"]),
                        _plain(row["field"], "None"),
                        _text(row["detail"]),
                        (
                            f"Usage source {_id(row['origin']['id'])} is incomplete"
                            if row["completeness_effect"] == "usage_source_incomplete"
                            else f"Billing revision {_id(row['origin']['id'])} is incomplete"
                        ),
                    )
                    for row in rejections
                ),
            )
        )
        parts.append(
            "A relevant rejection lies in scope, or cannot be placed, and could not be "
            "accepted. Its source or revision is incomplete, so the remaining evidence is not "
            "presented as a complete financial picture."
        )
    else:
        parts.append("None. No in-scope record was rejected.")

    parts.append("### Replays and Conflicts")
    replays = deduplication["replay_records"]
    if replays:
        parts.append(
            _table(
                ("Observation", "Kept", "Replay set aside"),
                (
                    (
                        _id(r["usage_observation_id"][:16]) + "…",
                        _place(r["kept"]),
                        _place(r["replay"]),
                    )
                    for r in replays
                ),
            )
        )
    else:
        parts.append("No replays.")
    conflicts = deduplication["conflict_records"]
    if conflicts:
        parts.append(
            "**Conflicting evidence.** These observations share an identity but differ in "
            "content. None of them is chosen, so the request stays unresolved:"
        )
        parts.append(
            _table(
                ("Observation", "Records"),
                (
                    (
                        _id(c["usage_observation_id"][:16]) + "…",
                        "; ".join(_place(r) for r in c["records"]),
                    )
                    for c in conflicts
                ),
            )
        )
    else:
        parts.append("No conflicting evidence.")

    parts.append("### Consolidation")
    counts = consolidation["status_counts"]
    parts.append(
        _table(
            ("Consolidation status", "Requests"),
            ((_id(status), str(n)) for status, n in sorted(counts.items())),
            right=(1,),
        )
    )
    by_label = {r["label"]: r for r in document["requests"]}
    discrepancies = consolidation["discrepancies"]
    if discrepancies:
        difference_rows = []
        for item in discrepancies:
            request = by_label[item["request"]]
            for difference in request["consolidation"]["differences"]:
                difference_rows.append(
                    (
                        _id(item["request"]),
                        _id(difference["field"]),
                        _plain(difference["primary"]),
                        f"{_plain(difference['other'])} ({_text(difference['other_source'])})",
                    )
                )
        parts.append(
            "Provider and gateway disagree on these requests. The provider record is primary "
            "and its value is the one priced."
        )
        parts.append(
            _table(("Request", "Field", "Provider (used)", "Other source"), difference_rows)
        )
    else:
        parts.append("No provider and gateway discrepancy.")
    unresolved = consolidation["unresolved_requests"]
    if unresolved:
        parts.append(
            "These groups have no provider-primary record, so they are not priced and their "
            "ownership is not evaluated."
        )
        parts.append(
            _table(
                ("Request", "Status", "Reason", "Explanation"),
                (
                    (
                        _id(u["request"]),
                        _id(u["status"]),
                        _plain(u["reason"], "None given"),
                        _no_primary_text(u),
                    )
                    for u in unresolved
                ),
            )
        )
    return "\n\n".join(parts)


# --- 4. Billing history ------------------------------------------------------------------


def _revision_outcome(revision: Mapping[str, Any], has_active_bill: bool) -> str:
    if revision["active"]:
        text = "**Active**"
    elif revision["applied"]:
        text = f"Applied, then replaced by {_id(revision['replaced_by_revision_id'])}"
    else:
        reasons = ", ".join(INCOMPLETE_TEXT[r] for r in revision["incomplete_reasons"])
        text = f"Not applied: incomplete ({reasons})"
        if revision["makes_active_bill_stale"]:
            text += "; makes the active bill **stale**"
        elif revision["bypassed_by_revision_id"] is not None:
            text += "; bypassed by the later complete revision " + _id(
                revision["bypassed_by_revision_id"]
            )
        elif not has_active_bill:
            text += "; no complete active bill exists"
        else:
            text += "; no later revision was applied"
    return text


def _billing(document: Mapping[str, Any]) -> str:
    currency = document["scenario"]["currency"]
    billing = document["billing"]
    revisions = billing["revisions"]
    parts = ["## 4. Billing History"]

    active = next((r for r in revisions if r["active"]), None)
    if active is None:
        parts.append(
            "**No complete bill.** No revision could be applied, so the bill for this period "
            "is unknown. That is different from a complete bill with no charges."
        )
    else:
        text = (
            f"Active bill: revision {_id(active['revision_id'])}, snapshot "
            f"{_id(active['snapshot_id'])}, state {STATE_TEXT[billing['state']]}"
        )
        text += (
            ". It is **stale**: later revision(s) "
            + _ids(billing["stale_because"])
            + " are incomplete and were not applied."
            if billing["stale"]
            else ". No later revision is pending."
        )
        if billing["active_line_count"] == 0:
            text += (
                " The active bill is complete and contains no in-scope charges, so its total "
                "is a known zero."
            )
        parts.append(text)

    parts.append(
        _table(
            (
                "#",
                "Revision",
                "Source version",
                "Declared complete",
                "Declared final",
                "Complete",
                "Lines",
                "Excluded",
                "Rejections",
                "Outcome",
            ),
            (
                (
                    str(r["chain_position"]),
                    _id(r["revision_id"]),
                    _id(r["source_version"]),
                    _yes(r["declared_complete"]),
                    _yes(r["declared_final"]),
                    _yes(r["complete"]),
                    str(r["accepted_lines"]),
                    str(r["excluded_records"]),
                    str(r["relevant_rejections"]),
                    _revision_outcome(r, billing["active_revision_id"] is not None),
                )
                for r in revisions
            ),
            right=(0, 6, 7, 8),
        )
    )

    v2 = document["report_format"] == REPORT_FORMAT_V2
    notes = []
    for r in revisions:
        statuses = ", ".join(f"{n} {_text(s)}" for s, n in r["line_statuses"].items()) or "no lines"
        where = _revision_files(r) if v2 else _text(r["file"])
        note = f"{_id(r['revision_id'])} ({where}): line statuses {statuses}."
        if v2 and r["cost_basis"] is not None:
            note += f" Its amounts are {COST_BASIS_TEXT[r['cost_basis']]}."
        if r["supersedes"] is None:
            note += " It supersedes nothing."
        else:
            note += f" It declares that it supersedes {_id(r['supersedes'])}."
        if r["replaced_previous_other_than_declared"]:
            note += (
                f" That revision was not applied, so it replaced {_id(r['previous_revision_id'])},"
                " the bill actually active."
            )
        if r["adjusts_final_revision"]:
            note += (
                " It corrects a previously final revision, so its invoiced lines are "
                f"{_id(r['invoiced_line_status'])}."
            )
        if not v2 and r["removed_lines"]:
            note += f" Applying it removed {len(r['removed_lines'])} line(s) of the previous bill."
        if v2 and r["replaced_source_rows"]:
            note += (
                f" Applying it replaced {len(r['replaced_source_rows'])} source row(s) of the "
                "previous bill."
            )
        notes.append("- " + note)
    parts.append("\n".join(notes))

    if v2:
        parts.extend(_delivery_checks(revisions))

    if active is not None:
        source = _revision_files(active) if v2 else _text(active["file"])
        parts.append(f"### Active Bill Lines\n\nFrom {source}.")
        if active["lines"]:
            parts.append(_lines_table(active["lines"], currency, v2))
            if billing["is_final"] is False:
                parts.append("These lines are not final.")
        else:
            parts.append("No lines: the bill is complete and empty.")

    if v2:
        parts.extend(_replacements(revisions, currency))
    removed = [] if v2 else [(r, line) for r in revisions for line in r["removed_lines"]]
    if removed:
        parts.append("### Removed Lines")
        parts.append(
            "A removed line belonged to the bill that a revision replaced, and its grain (for "
            "example its usage window) has no counterpart in the newer revision. Its amount is "
            "not part of the bill that replaced it."
        )
        parts.append(
            _table(
                (
                    "Removed by",
                    "Line",
                    "Native type",
                    "Charge type",
                    "Status",
                    "Usage window",
                    f"Amount ({_text(currency)})",
                ),
                (
                    (
                        _id(r["revision_id"]),
                        _place(line["source"]),
                        _plain(line["line_item_type"]),
                        _id(line["charge_type"]),
                        _id(line["billing_status"]),
                        _window(line["usage_start"], line["usage_end"]),
                        display_amount(line["net_amount"]),
                    )
                    for r, line in removed
                ),
                right=(6,),
            )
        )
    parts.append(
        "Lines of revisions that were not applied, and of earlier bills, are kept in the JSON "
        "report. No total is stated for a revision that is not active."
    )
    return "\n\n".join(parts)


def _revision_files(revision: Mapping[str, Any]) -> str:
    names = [_text(f["path"]) for f in revision["files"]]
    if revision["delivery_manifest"] is not None:
        names.append(f"delivery manifest {_text(revision['delivery_manifest'])}")
    return ", ".join(names)


CHECK_TEXT = {True: "Passed", False: "**Failed**", None: "Not checked"}


def _delivery_checks(revisions: Sequence[Mapping[str, Any]]) -> list[str]:
    delivered = [r for r in revisions if r["delivery"] is not None]
    if not delivered:
        return []
    parts = [
        "### Delivery Checks",
        (
            "Each delivered revision is one export execution. Its AWS manifest must name the "
            "execution, list exactly the declared chunks by their full S3 URIs, place them in "
            "the scope's billing-month partition, state the number of data records the chunks "
            "hold, and give the columns every chunk header repeats. A failed or unchecked "
            "comparison is a relevant rejection, so the revision is incomplete."
        ),
        _table(
            ("Revision", "Execution", "Files", "Partition", "Rows", "Columns", "Cost basis"),
            (
                (
                    _id(r["revision_id"]),
                    CHECK_TEXT[r["delivery"]["checks"]["execution_matches"]],
                    CHECK_TEXT[r["delivery"]["checks"]["files_match"]],
                    CHECK_TEXT[r["delivery"]["checks"]["partition_matches"]],
                    CHECK_TEXT[r["delivery"]["checks"]["row_count_matches"]]
                    + (
                        ""
                        if r["delivery"]["declared_row_count"] is None
                        else f" ({_plain(r['delivery']['counted_rows'], 'unknown')} of "
                        f"{r['delivery']['declared_row_count']})"
                    ),
                    CHECK_TEXT[r["delivery"]["checks"]["columns_match"]],
                    _plain(r["cost_basis"], "Not determined"),
                )
                for r in delivered
            ),
        ),
    ]
    files = [
        f"- {_id(r['revision_id'])}: {_text(f['path'])} was delivered as {_text(f['uri'])}."
        for r in delivered
        for f in r["files"]
    ]
    parts.append("\n".join(files))
    return parts


def _replacements(revisions: Sequence[Mapping[str, Any]], currency: str) -> list[str]:
    parts: list[str] = []
    replaced = [r for r in revisions if r["replaced_source_rows"]]
    if replaced:
        parts.append("### Replaced Source Rows")
        parts.append(
            "Applying a revision replaces the whole previous bill. A delivered row is "
            "identified only within its own export execution, so every row of the previous "
            "bill is replaced, even when the same charge appears again. A replaced source row "
            "is not evidence that its charge was cancelled; the charge comparison below "
            "shows which charges have a counterpart."
        )
        parts.append(
            "\n".join(
                f"- {_id(r['revision_id'])} replaced {len(r['replaced_source_rows'])} source "
                f"row(s) of {_id(r['previous_revision_id'])}."
                for r in replaced
            )
        )
    compared = [r for r in revisions if r["charge_comparison"] is not None]
    if compared:
        parts.append("### Charge Comparison")
        parts.append(
            "Charges are matched between a revision and the bill it replaced by their "
            "structured key: native type, currency, usage window, usage type, operation, "
            "resource and region and unit. The key is not unique, so a key can hold several "
            "lines. A key on one side only means the other bill has no line with that grain, "
            "which can also follow from rows being split or grouped differently; it is not "
            "proof that a charge was cancelled or newly incurred. No amount is computed."
        )
        for r in compared:
            comparison = r["charge_comparison"]
            parts.append(
                f"{_id(r['revision_id'])} against {_id(comparison['previous_revision_id'])}:"
            )
            parts.append(
                _table(
                    (
                        "Native type",
                        "Usage type",
                        "Usage window",
                        "Status",
                        "Same amounts",
                        f"Replaced bill ({_text(currency)})",
                        f"This revision ({_text(currency)})",
                    ),
                    (
                        (
                            _plain(c["key"]["line_item_type"]),
                            _plain(c["key"]["usage_type"]),
                            _window(c["key"]["usage_start"], c["key"]["usage_end"]),
                            CHARGE_STATUS_TEXT[c["status"]],
                            _yes(c["same_amounts"], "Not applicable"),
                            ", ".join(display_amount(x["net_amount"]) for x in c["previous_lines"])
                            or "None",
                            ", ".join(display_amount(x["net_amount"]) for x in c["lines"])
                            or "None",
                        )
                        for c in comparison["charges"]
                    ),
                )
            )
    return parts


def _lines_table(lines: Sequence[Mapping[str, Any]], currency: str, v2: bool) -> str:
    return _table(
        (
            "Line",
            "Native type",
            "Charge type",
            "Status",
            "Invoice",
            "Usage window",
            "Quantity",
            f"Amount ({_text(currency)})",
        ),
        (
            (
                _label(line["source"], v2),
                _plain(line["line_item_type"]),
                _id(line["charge_type"]),
                _id(line["billing_status"]),
                _plain(line["invoice_id"], "None"),
                _window(line["usage_start"], line["usage_end"]),
                (
                    "Unknown"
                    if line["usage_quantity"] is None
                    else f"{_plain(line['usage_quantity'])} {_plain(line['usage_unit'], '')}".strip()
                ),
                display_amount(line["net_amount"]),
            )
            for line in lines
        ),
        right=(6, 7),
    )


# --- 5. Ownership ------------------------------------------------------------------------


def _owner_cell(ownership: Mapping[str, Any]) -> str:
    status = ownership["status"]
    if status == "attributed":
        return _id(ownership["application_id"])
    if status == "conflict":
        return "**Conflict**: " + _ids(ownership["conflicting_application_ids"])
    return f"**Unattributed** ({_id(ownership['reason'])})"


def _ownership(document: Mapping[str, Any]) -> str:
    ownership = document["ownership"]
    requests = document["requests"]
    parts = ["## 5. Ownership"]
    parts.append(
        f"Of {ownership['requests']} consolidated requests, {ownership['attributed']} are "
        f"attributed, {ownership['unattributed']} unattributed and {ownership['conflict']} in "
        "conflict. Ownership status is separate from financial review: unattributed and "
        "conflicting requests are not review reasons, and a run that needs no review has not "
        "resolved them. A conflict is never settled by weaker evidence."
    )
    applications = ownership["applications"]
    if applications:
        parts.append(
            _table(
                ("Application", "Product", "Team", "Requests"),
                (
                    (
                        _id(a["application_id"]),
                        ", ".join(_plain(p) for p in a["product_ids"]),
                        ", ".join(_plain(t) for t in a["team_ids"]),
                        str(a["requests"]),
                    )
                    for a in applications
                ),
                right=(3,),
            )
        )
    else:
        parts.append("No request is attributed to an application.")

    if requests:
        parts.append(
            _table(
                (
                    "Request",
                    "Provider request",
                    "Event time",
                    "Model",
                    "Consolidation",
                    "Owner",
                    "Evidence class",
                    "Mappings",
                    "Evaluated at",
                ),
                (
                    (
                        _id(r["label"]),
                        _id(r["provider_request_id"]),
                        _plain(r["event_time"]),
                        _id(r["canonical_model_id"]),
                        _id(r["consolidation"]["status"]),
                        _owner_cell(r["ownership"]),
                        _ids(
                            [r["ownership"]["evidence_class"]]
                            if r["ownership"]["evidence_class"]
                            else []
                        ),
                        _ids(r["ownership"]["mapping_ids"]),
                        _plain(r["ownership"]["evaluated_at"], "Not evaluated"),
                    )
                    for r in requests
                ),
            )
        )
        parts.append("### Ownership Explanations")
        parts.append(
            "\n".join(
                f"- **{_text(r['label'])}**: {_text(r['ownership']['explanation'])}"
                for r in requests
            )
        )
    else:
        parts.append("No request was observed.")
    return "\n\n".join(parts)


# --- 6. Allocation -----------------------------------------------------------------------


def _shares(line: Mapping[str, Any]) -> str:
    return (
        "; ".join(f"{_id(s['owner_id'])} {display_amount(s['amount'])}" for s in line["shares"])
        or "None"
    )


def _allocation(document: Mapping[str, Any]) -> str:
    currency = document["scenario"]["currency"]
    allocation = document["allocation"]
    v2 = document["report_format"] == REPORT_FORMAT_V2
    parts = ["## 6. Allocation"]
    if allocation is None:
        parts.append(
            "Not available: no billing revision is complete, so there is no bill to allocate. "
            "Nothing is shown as allocated or unallocated, because the amounts are unknown."
        )
        return "\n\n".join(parts)

    text = (
        f"The active bill, revision {_id(allocation['revision_id'])} (snapshot "
        f"{_id(allocation['snapshot_id'])}), is divided under policy "
        f"{_id(allocation['allocation_policy_id'])} in whole multiples of "
        f"{_usd(allocation['monetary_unit'], currency)}."
    )
    if allocation["stale"]:
        text += (
            " **This is the stale, older bill.** Later revision(s) "
            + _ids(allocation["stale_because"])
            + " are incomplete, so the newer bill is not allocated."
        )
    parts.append(text)

    lines = allocation["lines"]
    if any(line["kind"] == "usage_weighted" for line in lines):
        policies = _ids(
            sorted({line["weighting_policy_id"] for line in lines if line["weighting_policy_id"]})
        )
        parts.append(
            f"> **Pooled allocation is an accounting policy** ({policies}). Usage-weighted "
            "shares use one set of weights built from the whole period's requests across every "
            "model. A share shows how the policy divides a charge. It is not a measurement of "
            "how much of that model or line an owner actually consumed."
        )

    owners = allocation["by_owner"]
    if owners:
        parts.append(
            _table(
                ("Owner", "Direct", "Usage-weighted", "Total"),
                (
                    (
                        _id(o["owner_id"]),
                        display_amount(o["direct"]),
                        display_amount(o["usage_weighted"]),
                        display_amount(o["total"]),
                    )
                    for o in owners
                ),
                right=(1, 2, 3),
            )
        )
    else:
        parts.append("No amount is allocated to any owner.")
    parts.append(
        _table(
            ("Allocation total", f"Amount ({_text(currency)})"),
            (
                ("Allocated to owners", display_amount(allocation["allocated_total"])),
                ("Unallocated", display_amount(allocation["unallocated_total"])),
                ("Active bill", display_amount(allocation["total_amount"])),
            ),
            right=(1,),
        )
    )
    if allocation["unallocated_total"].startswith("-"):
        parts.append(
            "The unallocated total is negative: the unallocated negative amounts, such as "
            "credits, exceed the unallocated positive amounts. It is reported as it is."
        )

    parts.append("### Allocation by Line")
    parts.append(
        _table(
            (
                "Line",
                "Charge type",
                "Rule",
                "Outcome",
                "Amount",
                "Shares",
                "Unallocated",
                "Reasons",
            ),
            (
                (
                    _label(line["source"], v2),
                    _id(line["charge_type"]),
                    f"{_id(line['policy_method'])} ({_text(line['kind'].replace('_', '-'))})"
                    + (" by default" if line["from_default"] else ""),
                    OUTCOME_TEXT[line["outcome"]],
                    display_amount(line["amount"]),
                    _shares(line),
                    display_amount(line["unallocated_amount"]),
                    _ids(line["unallocated_reasons"]),
                )
                for line in lines
            ),
            right=(4, 6),
        )
    )
    blocked = [line for line in lines if line["outcome"] == "blocked"]
    if blocked:
        parts.append(
            "**Blocked lines were not split.** Their rule is usage-weighted, but no weights "
            "could be built, so their whole amount stays unallocated: "
            + ", ".join(_label(line["source"], v2) for line in blocked)
            + "."
        )

    parts.append("### Unallocated Reasons")
    counts = allocation["unallocated_reason_line_counts"]
    if counts or not document["flags"]["every_line_fully_allocated"]:
        parts.append(
            _table(
                ("Reason", "Lines", "Meaning"),
                (
                    (_id(code), str(n), UNALLOCATED_TEXT.get(code, "Unknown reason"))
                    for code, n in counts.items()
                ),
                right=(1,),
            )
        )
        parts.append(
            "A reason explains why money on a line is unallocated. The report does not divide "
            "a line's unallocated amount between its reasons."
        )
    else:
        parts.append("None. Every line is fully allocated.")
    zero = [line for line in lines if line["ownerless_weight_without_unallocated_amount"]]
    if zero:
        parts.append(
            "On line(s) "
            + ", ".join(_label(line["source"], v2) for line in zero)
            + ", ownerless usage carried weight in the pooled basis, but the largest-remainder "
            "rounding left the line's unallocated amount at 0.00. The reason records that "
            "evidence. It is not an amount."
        )

    for basis in allocation["bases"]:
        parts.append(_basis(basis, currency))

    # Lines that share one explanation, such as every line of a pooled basis, are listed
    # together, so the same text is not repeated for each of them.
    explained: dict[str, list[str]] = {}
    for line in lines:
        explained.setdefault(line["explanation"], []).append(
            f"{line['source']['file']} {line['source']['locator']}"
            if v2
            else line["source"]["locator"]
        )
    parts.append("### Line Explanations")
    parts.append(
        "\n".join(
            f"- **{', '.join(_text(locator) for locator in locators)}**: {_text(explanation)}"
            for explanation, locators in explained.items()
        )
        or "No lines."
    )
    return "\n\n".join(parts)


def _basis(basis: Mapping[str, Any], currency: str) -> str:
    unit = basis["weight_unit"]
    money = unit == currency

    def weight(value: str | None) -> str:
        if value is None:
            return "Unknown"
        return display_amount(value) if money else _plain(value)

    parts = [f"### Pooled Basis: {_id(basis['method'])}"]
    if basis["usable"]:
        parts.append(
            f"Weights in {_text(unit)}, from {len(basis['requests'])} consolidated requests, "
            f"under {_id(basis['weighting_policy_id'])}."
        )
        rows = [
            (_id(w["owner_id"]) if w["owner_id"] is not None else "No owner", weight(w["weight"]))
            for w in basis["weights"]
        ]
        rows += [
            ("Of which unattributed requests", weight(basis["unattributed_weight"])),
            ("Of which requests in ownership conflict", weight(basis["conflict_weight"])),
            ("Total weight", weight(basis["total_weight"])),
        ]
        parts.append(_table(("Weight", f"Amount ({_text(unit)})"), rows, right=(1,)))
    else:
        parts.append(
            "**Blocked.** No weights were built. Blocking reasons: "
            + _ids(basis["blocking_reasons"])
            + ". Every line under this method stays wholly unallocated rather than being "
            "split from partial evidence. The requests found are listed below, without "
            "dividing by them."
        )
    parts.append(
        _table(
            (
                "Request",
                "Consolidation",
                "Ownership",
                "Owner",
                "Estimate",
                f"Contribution ({_text(unit)})",
            ),
            (
                (
                    _id(r["request"]),
                    _id(r["consolidation_status"]),
                    _id(r["ownership_status"]),
                    (
                        _id(r["owner_id"])
                        if r["owner_id"] is not None
                        else (
                            _ids(r["conflicting_owner_ids"])
                            if r["conflicting_owner_ids"]
                            else "None"
                        )
                    ),
                    _ids([r["estimate_status"]] if r["estimate_status"] else [], "Not priced"),
                    weight(r["weight"]),
                )
                for r in basis["requests"]
            ),
            right=(5,),
        )
    )
    return "\n\n".join(parts)
