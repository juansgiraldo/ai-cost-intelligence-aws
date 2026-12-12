"""Check that a parsed JSON value is a report document whose parts agree.

`report_structure` checks members, types and codes. This module checks the rest: every
reference must point at something the report holds, identifiers must be unique within their
scope, and where the report states one fact in several places, the statements must agree.

It adds no financial rule and calculates no amount. Amounts the report states twice are
compared, and only records, requests and lines are counted. A report that passes is well
formed. Whether its figures are right, or its evidence genuine, is a different question.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from ai_cost_intelligence.application.runner import BillingState, IncompleteReason, ReviewReason
from ai_cost_intelligence.attribution.allocation_policy import (
    REQUEST_WEIGHT_UNIT,
    AllocationKind,
    AllocationMethod,
)
from ai_cost_intelligence.attribution.ownership import (
    EvidenceClass,
    OwnershipReason,
    OwnershipStatus,
)
from ai_cost_intelligence.contracts.billing import BillingStatus, ChargeType
from ai_cost_intelligence.contracts.pricing import EstimateStatus, RequestEstimateStatus
from ai_cost_intelligence.contracts.reconciliation import ComparisonStatus
from ai_cost_intelligence.contracts.usage import ObservationSource
from ai_cost_intelligence.normalization.parsers import CostBasis
from ai_cost_intelligence.reconciliation.billing_snapshots import SnapshotApplyStatus
from ai_cost_intelligence.reconciliation.consolidation import ConsolidationStatus
from ai_cost_intelligence.reconciliation.period import PeriodStatus
from ai_cost_intelligence.reporting.json_report import (
    CHARGE_KEY_FIELDS,
    REPORT_FORMAT_V2,
    AllocationOutcome,
)
from ai_cost_intelligence.reporting.report_structure import (
    COMPLETENESS_EFFECTS,
    Document,
    parse_structure,
)
from ai_cost_intelligence.scenario.declarations import (
    CUR_DELIVERY_PROFILE,
    LITELLM_PAYLOAD_PROFILE,
    LITELLM_VERSION,
)
from ai_cost_intelligence.scenario.json_input import At

__all__ = ["validate_report"]


# --- References and agreement ------------------------------------------------------------


def _require(condition: bool, at: At, reason: str) -> None:
    if not condition:
        raise at.error(reason)


def _equal(actual: object, expected: object, at: At, where: str) -> None:
    if actual != expected:
        raise at.error(f"does not agree with {where}")


def _same(holder: Document, name: str, expected: object, at: At, where: str) -> None:
    """Require a member to equal what another part of the report implies."""
    _equal(holder[name], expected, at.child(name), where)


def _same_amount(holder: Document, name: str, expected: str | None, at: At, where: str) -> None:
    actual = holder[name]
    if actual is None or expected is None:
        _same(holder, name, expected, at, where)
    else:
        _equal(Decimal(actual), Decimal(expected), at.child(name), where)


def _unique(values: Sequence[object], at: At, what: str) -> None:
    seen: set[object] = set()
    for index, value in enumerate(values):
        key = tuple(sorted(value.items(), key=repr)) if isinstance(value, dict) else value
        if key in seen:
            raise at.item(index).error(f"repeats a {what}")
        seen.add(key)


def _instant(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _decision(row: Document, untimed_reason: OwnershipReason | None) -> Document:
    """The ownership decision that a resolution's listed evidence and mappings give.

    This is the ownership engine's order: the strongest evidence class with a mapping in
    force decides, all of its mappings in force are the deciding ones, and weaker evidence
    cannot settle their disagreement. `untimed_reason` is given when nothing was evaluated.
    """
    decision: Document = {
        "status": OwnershipStatus.UNATTRIBUTED.value,
        "reason": OwnershipReason.NO_MAPPING_IN_FORCE.value,
        "application_id": None,
        "evidence_class": None,
        "mapping_ids": [],
        "conflicting_application_ids": [],
    }
    if untimed_reason is not None:
        return {**decision, "reason": untimed_reason.value}
    if not row["evidence"]:
        return {**decision, "reason": OwnershipReason.NO_OWNERSHIP_EVIDENCE.value}

    in_force = [match for match in row["matched_mappings"] if match["in_force"]]
    for evidence_class in EvidenceClass:
        deciding = [m for m in in_force if m["evidence_class"] == evidence_class.value]
        if not deciding:
            continue
        applications = sorted({match["application_id"] for match in deciding})
        decision["evidence_class"] = evidence_class.value
        decision["mapping_ids"] = sorted({match["mapping_id"] for match in deciding})
        if len(applications) == 1:
            decision["status"] = OwnershipStatus.ATTRIBUTED.value
            decision["reason"] = None
            decision["application_id"] = applications[0]
        else:
            decision["status"] = OwnershipStatus.CONFLICT.value
            decision["reason"] = OwnershipReason.CONFLICTING_MAPPINGS.value
            decision["conflicting_application_ids"] = applications
        break
    return decision


class _Agreement:
    """The cross-checks of one structurally valid document."""

    def __init__(self, document: Document, at: At) -> None:
        self.document = document
        self.at = at
        self.version_2 = document["report_format"] == REPORT_FORMAT_V2
        self.evidence = document["evidence"]
        self.billing = document["billing"]
        self.revisions: list[Document] = self.billing["revisions"]
        self.requests: list[Document] = document["requests"]
        self.mappings: dict[str, tuple[object, ...]] = {}
        self.source_ids = {row["source_id"] for row in self.evidence["usage_sources"]}
        # Every evidence file, by the source or revision that declared it.
        self.files: dict[str, set[str]] = {}

    def check(self) -> None:
        self._identities()
        self._sources()
        self._requests()
        self._ownership()
        self._revisions()
        self._active_bill()
        self._financial()
        self._allocation()
        self._flags_and_review()

    # Identities. A billing line id is unique within its revision only.

    def _identities(self) -> None:
        sources = self.at.child("evidence").child("usage_sources")
        source_ids = [row["source_id"] for row in self.evidence["usage_sources"]]
        _unique(source_ids, sources, "source_id")
        revisions = self.at.child("billing").child("revisions")
        revision_ids = [row["revision_id"] for row in self.revisions]
        _unique(revision_ids, revisions, "revision_id")
        _unique([row["snapshot_id"] for row in self.revisions], revisions, "snapshot_id")
        _unique([row["source_version"] for row in self.revisions], revisions, "source_version")
        for index, value in enumerate(revision_ids):
            _require(
                value not in source_ids,
                revisions.item(index).child("revision_id"),
                "is also a usage source's identifier",
            )

        for row in self.evidence["usage_sources"]:
            self.files[row["source_id"]] = {file["file"] for file in row["files"]}
        for row in self.revisions:
            if self.version_2:
                paths = [file["path"] for file in row["files"]]
                if row["delivery_manifest"] is not None:
                    paths.append(row["delivery_manifest"])
            else:
                paths = [row["file"]]
            self.files[row["revision_id"]] = set(paths)
        everything = [path for paths in self.files.values() for path in sorted(paths)]
        _unique(everything, self.at.child("evidence files"), "declared evidence file")

    def _record_source(self, source: Document, origin: str, at: At) -> None:
        _same(source, "batch_id", origin, at, "the record's origin")
        _require(
            source["file"] in self.files[origin], at.child("file"), f"is not a file of {origin!r}"
        )

    def _usage_record(self, source: Document, at: At) -> None:
        _require(
            source["batch_id"] in self.source_ids, at.child("batch_id"), "names no usage source"
        )
        self._record_source(source, source["batch_id"], at)

    # Usage sources, records and deduplication.

    def _sources(self) -> None:
        evidence = self.evidence
        at = self.at.child("evidence")
        names = ("raw_records", "accepted_observations", "excluded_records", "relevant_rejections")

        listed: dict[str, dict[str, int]] = {origin: {} for origin in self.files}
        kinds = {row["source_id"]: "usage_source" for row in evidence["usage_sources"]}
        kinds.update({row["revision_id"]: "billing_revision" for row in self.revisions})
        for section in ("excluded_records", "relevant_rejections"):
            for index, row in enumerate(evidence[section]):
                row_at = at.child(section).item(index)
                origin = row["origin"]
                _equal(
                    kinds.get(origin["id"]),
                    origin["kind"],
                    row_at.child("origin"),
                    "any declared source or revision",
                )
                self._record_source(row["source"], origin["id"], row_at.child("source"))
                listed[origin["id"]][section] = listed[origin["id"]].get(section, 0) + 1
                if section == "relevant_rejections":
                    _same(
                        row,
                        "completeness_effect",
                        COMPLETENESS_EFFECTS[origin["kind"]],
                        row_at,
                        "its origin",
                    )

        for index, row in enumerate(evidence["usage_sources"]):
            row_at = at.child("usage_sources").item(index)
            _unique([f["file"] for f in row["files"]], row_at.child("files"), "file")
            for name in names:
                total = sum(file[name] for file in row["files"])
                _same(row, name, total, row_at, "the source's files")
            self._record_counts(row, row["accepted_observations"], row_at)
            for section in ("excluded_records", "relevant_rejections"):
                _same(
                    row,
                    section,
                    listed[row["source_id"]].get(section, 0),
                    row_at,
                    f"the listed {section}",
                )
            self._completeness(row, row_at)
            _equal(
                "gateway" in row,
                row["profile"] == LITELLM_PAYLOAD_PROFILE,
                row_at.child("gateway"),
                "the source's profile",
            )
            if "gateway" in row:
                _same(
                    row["gateway"],
                    "litellm_version",
                    LITELLM_VERSION,
                    row_at.child("gateway"),
                    "the version its profile is pinned to",
                )
        for name in names:
            total = sum(row[name] for row in evidence["usage_sources"])
            _same(
                evidence["usage_records"],
                name,
                total,
                at.child("usage_records"),
                "the usage sources",
            )
        _same(
            evidence,
            "usage_complete",
            all(row["complete"] for row in evidence["usage_sources"]),
            at,
            "the usage sources",
        )
        for index, row in enumerate(self.revisions):
            row_at = self.at.child("billing").child("revisions").item(index)
            for section in ("excluded_records", "relevant_rejections"):
                _same(
                    row,
                    section,
                    listed[row["revision_id"]].get(section, 0),
                    row_at,
                    f"the listed {section}",
                )
            self._completeness(row, row_at)

        self._deduplication()

    @staticmethod
    def _record_counts(row: Document, accepted: int, at: At, elsewhere: int = 0) -> None:
        total = accepted + row["excluded_records"] + row["relevant_rejections"] - elsewhere
        _same(row, "raw_records", total, at, "the record counts")

    @staticmethod
    def _completeness(row: Document, at: At) -> None:
        reasons = []
        if not row["declared_complete"]:
            reasons.append(IncompleteReason.DECLARED_INCOMPLETE.value)
        if row["relevant_rejections"]:
            reasons.append(IncompleteReason.RELEVANT_REJECTIONS.value)
        _same(row, "incomplete_reasons", reasons, at, "the declaration and rejections")
        _same(row, "complete", not reasons, at, "the incomplete reasons")

    def _deduplication(self) -> None:
        row = self.evidence["deduplication"]
        at = self.at.child("evidence").child("deduplication")
        accepted = {
            o["usage_observation_id"]: o["source"] for r in self.requests for o in r["observations"]
        }
        expected = {
            "observations_parsed": self.evidence["usage_records"]["accepted_observations"],
            "unique_observations": sum(len(r["observations"]) for r in self.requests),
            "replays": len(row["replay_records"]),
            "conflicting_identities": len(row["conflict_records"]),
            "conflicting_observations": sum(len(c["records"]) for c in row["conflict_records"]),
        }
        for name, value in expected.items():
            _same(row, name, value, at, "the records the report lists")
        parts = ("unique_observations", "replays", "conflicting_observations")
        _same(row, "observations_parsed", sum(row[name] for name in parts), at, "its parts")
        for index, replay in enumerate(row["replay_records"]):
            replay_at = at.child("replay_records").item(index)
            _require(
                replay["usage_observation_id"] in accepted,
                replay_at.child("usage_observation_id"),
                "names no observation of a request",
            )
            _same(
                replay,
                "kept",
                accepted[replay["usage_observation_id"]],
                replay_at,
                "the kept observation",
            )
            self._usage_record(replay["replay"], replay_at.child("replay"))
        _unique(
            [c["usage_observation_id"] for c in row["conflict_records"]],
            at.child("conflict_records"),
            "usage_observation_id",
        )
        for index, conflict in enumerate(row["conflict_records"]):
            conflict_at = at.child("conflict_records").item(index)
            _require(
                conflict["usage_observation_id"] not in accepted,
                conflict_at.child("usage_observation_id"),
                "is also an accepted observation",
            )
            for position, record in enumerate(conflict["records"]):
                self._usage_record(record, conflict_at.child("records").item(position))

    # Requests and consolidation.

    def _requests(self) -> None:
        at = self.at.child("requests")
        _equal(
            [row["label"] for row in self.requests],
            [f"R{n}" for n in range(1, len(self.requests) + 1)],
            at,
            "the labels R1, R2 and so on in order",
        )
        observations = [o["usage_observation_id"] for r in self.requests for o in r["observations"]]
        _unique(observations, at.child("observations"), "usage_observation_id")

        for index, row in enumerate(self.requests):
            row_at = at.item(index)
            own = row["observations"]
            ids = [o["usage_observation_id"] for o in own]
            _same(row, "group_key", sorted(ids), row_at, "its observations")
            for position, observation in enumerate(own):
                self._usage_record(
                    observation["source"],
                    row_at.child("observations").item(position).child("source"),
                )
            primaries = [o["usage_observation_id"] for o in own if o["primary"]]
            stated = row["primary_observation_id"]
            _equal(
                primaries,
                [] if stated is None else [stated],
                row_at.child("primary_observation_id"),
                "its observations",
            )
            group = row["consolidation"]
            group_at = row_at.child("consolidation")
            for name, source in (
                ("provider_records", ObservationSource.CLOUD_INVOCATION_LOG),
                ("gateway_records", ObservationSource.GATEWAY),
            ):
                held = sum(o["observation_source"] == source.value for o in own)
                _same(group, name, held, group_at, "its observations")
            _require(
                set(group["differing_fields"]) <= set(group["compared_fields"]),
                group_at.child("differing_fields"),
                "names a field that was not compared",
            )
            _equal(
                group["status"] == ConsolidationStatus.DISCREPANCY.value,
                bool(group["differing_fields"]),
                group_at.child("status"),
                "its differing fields",
            )
            _equal(
                [d["field"] for d in group["differences"]],
                group["differing_fields"],
                group_at.child("differences"),
                "its differing fields",
            )
            for position, difference in enumerate(group["differences"]):
                _require(
                    difference["primary"] != difference["other"],
                    group_at.child("differences").item(position),
                    "holds two equal values",
                )
                if difference["field"] in row["quantities"]:
                    _same(
                        difference,
                        "primary",
                        row["quantities"][difference["field"]],
                        group_at.child("differences").item(position),
                        "the request's quantities",
                    )
            self._estimate(row, row_at)
            _equal(
                row["event_time"] is None,
                stated is None,
                row_at.child("event_time"),
                "the primary record",
            )
            self._resolution(
                row["ownership"],
                set(ids),
                row_at.child("ownership"),
                subject_time=row["event_time"],
                untimed_reason=OwnershipReason.REQUEST_NOT_CONSOLIDATED,
            )

        self._consolidation()

    def _estimate(self, row: Document, at: At) -> None:
        estimate = row["estimate"]
        _equal(
            row["estimate_unavailable_reason"] is None,
            estimate is not None,
            at.child("estimate_unavailable_reason"),
            "the estimate",
        )
        if estimate is None:
            return
        estimate_at = at.child("estimate")
        _require(
            row["primary_observation_id"] is not None,
            estimate_at,
            "exists although the request has no primary record",
        )
        references = self.document["references"]
        _same(
            estimate, "currency", self.document["scenario"]["currency"], estimate_at, "the scenario"
        )
        _same(
            estimate,
            "pricing_policy_id",
            references["pricing_policy_id"],
            estimate_at,
            "the references",
        )
        for name in ("required_metrics", "contract_version"):
            _same(estimate, name, references["pricing"][name], estimate_at, "the references")
        metrics = [component["metric"] for component in estimate["components"]]
        _unique(metrics, estimate_at.child("components"), "metric")
        _equal(
            sorted(metrics),
            sorted(estimate["required_metrics"]),
            estimate_at.child("components"),
            "the required metrics",
        )
        for index, component in enumerate(estimate["components"]):
            priced = component["status"] == EstimateStatus.PRICED.value
            component_at = estimate_at.child("components").item(index)
            for name in ("amount", "rate_card_id"):
                _equal(component[name] is not None, priced, component_at.child(name), "its status")
            if component["metric"] in row["quantities"]:
                quantity = row["quantities"][component["metric"]]
                _same(component, "quantity", quantity, component_at, "the request's quantities")
            if priced:
                _require(
                    component["quantity"] is not None,
                    component_at.child("quantity"),
                    "is unknown although the component is priced",
                )
                rates = [component["rate_card_id"]]
                _same(component, "candidate_rate_ids", rates, component_at, "the rate used")
        priced = all(c["status"] == EstimateStatus.PRICED.value for c in estimate["components"])
        _equal(
            estimate["status"] == RequestEstimateStatus.PRICED.value,
            priced,
            estimate_at.child("status"),
            "its components",
        )
        _equal(
            estimate["total_amount"] is not None,
            priced,
            estimate_at.child("total_amount"),
            "its status",
        )

    def _consolidation(self) -> None:
        section = self.evidence["consolidation"]
        at = self.at.child("evidence").child("consolidation")
        groups = [row["consolidation"] for row in self.requests]
        counts = {
            "requests": len(groups),
            "requests_with_provider_record": sum(g["provider_records"] > 0 for g in groups),
            "requests_with_primary_record": sum(
                row["primary_observation_id"] is not None for row in self.requests
            ),
        }
        for name, value in counts.items():
            _same(section, name, value, at, "the requests")
        for status in ConsolidationStatus:
            held = sum(g["status"] == status.value for g in groups)
            _same(
                section["status_counts"],
                status.value,
                held,
                at.child("status_counts"),
                "the requests",
            )
        unresolved = [
            {
                "request": row["label"],
                **{
                    name: row["consolidation"][name]
                    for name in ("status", "reason", "provider_records", "gateway_records")
                },
            }
            for row in self.requests
            if row["primary_observation_id"] is None
        ]
        _same(section, "unresolved_requests", unresolved, at, "the requests")
        discrepancies = [
            {"request": row["label"], "differing_fields": row["consolidation"]["differing_fields"]}
            for row in self.requests
            if row["consolidation"]["status"] == ConsolidationStatus.DISCREPANCY.value
        ]
        _same(section, "discrepancies", discrepancies, at, "the requests")
        open_statuses = (ConsolidationStatus.UNRESOLVED.value, ConsolidationStatus.AMBIGUOUS.value)
        _same(
            section,
            "has_unresolved",
            bool(self.evidence["deduplication"]["conflict_records"])
            or any(g["status"] in open_statuses for g in groups),
            at,
            "the requests and conflicts",
        )

    # Ownership.

    def _resolution(
        self,
        row: Document,
        records: set[str],
        at: At,
        *,
        subject_time: str | None,
        untimed_reason: OwnershipReason,
    ) -> None:
        """One ownership resolution, whose evidence must come from the given records.

        It must be evaluated at its subject's time. A subject without one is not evaluated:
        it matches no mapping and gives `untimed_reason`. The decision must follow from the
        matched mappings the report lists. Whether the report lists every mapping that
        matched the original evidence cannot be known from the report.
        """
        moment = _instant(row["evaluated_at"])
        _equal(moment, _instant(subject_time), at.child("evaluated_at"), "its subject's time")
        for section in ("evidence", "matched_mappings"):
            for index, item in enumerate(row[section]):
                _require(
                    item["record_id"] in records,
                    at.child(section).item(index).child("record_id"),
                    "names no record of its subject",
                )
        keys = {
            (e["evidence_class"], e["evidence_key"], e["record_id"], e["source_field"])
            for e in row["evidence"]
        }
        for index, match in enumerate(row["matched_mappings"]):
            match_at = at.child("matched_mappings").item(index)
            key = tuple(
                match[n] for n in ("evidence_class", "evidence_key", "record_id", "source_field")
            )
            _require(key in keys, match_at, "matches no evidence of its subject")
            # A mapping id names one mapping, so every mention must describe the same one.
            definition = (
                match["evidence_class"],
                match["evidence_key"],
                match["application_id"],
                _instant(match["effective_from"]),
                _instant(match["effective_to"]),
            )
            _equal(
                self.mappings.setdefault(match["mapping_id"], definition),
                definition,
                match_at.child("mapping_id"),
                "another mention of the mapping",
            )
            if moment is None:
                raise match_at.error("is matched although the subject has no evaluation time")
            start, end = definition[3], definition[4]
            _same(
                match,
                "in_force",
                start <= moment and (end is None or moment < end),
                match_at,
                "its validity window at the evaluation time",
            )

        no_time = None if moment is not None else untimed_reason
        for name, value in _decision(row, no_time).items():
            _same(row, name, value, at, "the decision its matched mappings give")

    def _ownership(self) -> None:
        section = self.document["ownership"]
        at = self.at.child("ownership")
        rows = [(row["label"], row["ownership"]) for row in self.requests]
        _same(section, "requests", len(rows), at, "the requests")
        for status in OwnershipStatus:
            held = sum(r["status"] == status.value for _, r in rows)
            _same(section, status.value, held, at, "the requests")
        reasons: dict[str, int] = {}
        applications: dict[str, list[Document]] = {}
        for _, row in rows:
            if row["reason"] is not None:
                reasons[row["reason"]] = reasons.get(row["reason"], 0) + 1
            if row["status"] == OwnershipStatus.ATTRIBUTED.value:
                applications.setdefault(row["application_id"], []).append(row)
        _same(section, "reason_counts", reasons, at, "the requests")

        def known_first(values: set[str | None]) -> list[str | None]:
            return sorted(v for v in values if v is not None) + ([None] if None in values else [])

        _same(
            section,
            "applications",
            [
                {
                    "application_id": name,
                    "product_ids": known_first({r["product_id"] for r in held}),
                    "team_ids": known_first({r["team_id"] for r in held}),
                    "requests": len(held),
                }
                for name, held in sorted(applications.items())
            ],
            at,
            "the requests",
        )
        _same(
            section,
            "unattributed_requests",
            [
                {"request": label, "reason": row["reason"]}
                for label, row in rows
                if row["status"] == OwnershipStatus.UNATTRIBUTED.value
            ],
            at,
            "the requests",
        )
        _same(
            section,
            "conflicting_requests",
            [
                {
                    "request": label,
                    **{
                        name: row[name]
                        for name in ("evidence_class", "conflicting_application_ids", "mapping_ids")
                    },
                }
                for label, row in rows
                if row["status"] == OwnershipStatus.CONFLICT.value
            ],
            at,
            "the requests",
        )

    # Billing revisions.

    def _revisions(self) -> None:
        at = self.at.child("billing").child("revisions")
        applied = [row for row in self.revisions if row["applied"]]
        active = applied[-1]["revision_id"] if applied else None
        active_at = None if active is None else self.revisions.index(applied[-1])
        earlier_final = False
        for index, row in enumerate(self.revisions):
            row_at = at.item(index)
            before = [r["revision_id"] for r in self.revisions[:index] if r["applied"]]
            after = [r["revision_id"] for r in self.revisions[index + 1 :] if r["applied"]]
            previous = before[-1] if row["applied"] and before else None
            following = after[0] if after else None
            superseded = None if index == 0 else self.revisions[index - 1]["revision_id"]
            stale = active_at is not None and index > active_at
            invoiced = BillingStatus.ADJUSTED if earlier_final else BillingStatus.FINAL
            expected = {
                "chain_position": index + 1,
                "supersedes": superseded,
                "adjusts_final_revision": earlier_final,
                "invoiced_line_status": invoiced.value,
                "applied": row["complete"],
                "apply_status": SnapshotApplyStatus.APPLIED.value if row["applied"] else None,
                "active": row["revision_id"] == active,
                "makes_active_bill_stale": stale,
                "previous_revision_id": previous,
                "replaced_previous_other_than_declared": previous is not None
                and previous != row["supersedes"],
                "replaced_by_revision_id": following if row["applied"] else None,
                "bypassed_by_revision_id": None if row["applied"] else following,
                "accepted_lines": len(row["lines"]),
            }
            for name, value in expected.items():
                _same(row, name, value, row_at, "the revision chain and its lines")
            earlier_final = earlier_final or row["declared_final"]
            self._lines(row, row_at)
            self._replaced(row, row_at)
            if self.version_2:
                self._delivery(row, row_at)
            else:
                self._record_counts(row, row["accepted_lines"], row_at)

        stale_because = (
            []
            if active_at is None
            else [row["revision_id"] for row in self.revisions[active_at + 1 :]]
        )
        billing_at = self.at.child("billing")
        row = None if active is None else applied[-1]
        state = BillingState.INCOMPLETE
        if row is not None:
            state = BillingState.PROVISIONAL
            if row["declared_final"]:
                state = (
                    BillingState.ADJUSTED if row["adjusts_final_revision"] else BillingState.FINAL
                )
        expected = {
            "active_revision_id": active,
            "active_snapshot_id": None if row is None else row["snapshot_id"],
            "active_line_count": None if row is None else len(row["lines"]),
            "complete": row is not None,
            "is_final": row is not None and row["declared_final"],
            "provisional": row is not None and not row["declared_final"],
            "adjusts_final_revision": row is not None and row["adjusts_final_revision"],
            "stale": bool(stale_because),
            "stale_because": stale_because,
            "state": state.value,
        }
        if self.version_2:
            expected["active_cost_basis"] = None if row is None else row["cost_basis"]
        for name, value in expected.items():
            _same(self.billing, name, value, billing_at, "the revisions")

    def _lines(self, row: Document, at: At) -> None:
        lines_at = at.child("lines")
        _unique([line["billing_line_id"] for line in row["lines"]], lines_at, "billing_line_id")
        statuses: dict[str, int] = {}
        for index, line in enumerate(row["lines"]):
            line_at = lines_at.item(index)
            self._line(line, row, line_at)
            status = line["billing_status"]
            statuses[status] = statuses.get(status, 0) + 1
            invoiced = line["invoice_id"] is not None and bool(line["invoice_id"].strip())
            _equal(
                status,
                row["invoiced_line_status"] if invoiced else BillingStatus.PROVISIONAL.value,
                line_at.child("billing_status"),
                "the line's invoice evidence",
            )
            _require(
                invoiced or not row["declared_final"],
                line_at.child("billing_status"),
                "is provisional in a revision declared final",
            )
        _same(row, "line_statuses", statuses, at, "its lines")

    def _line(self, line: Document, row: Document, at: At) -> None:
        _same(line, "snapshot_id", row["snapshot_id"], at, "its revision")
        _same(line, "currency", self.document["scenario"]["currency"], at, "the scenario")
        self._record_source(line["source"], row["revision_id"], at.child("source"))

    def _line_ref(self, ref: Document, lines: Mapping[str, Document], at: At) -> None:
        line = lines.get(ref["billing_line_id"])
        if line is None:
            raise at.child("billing_line_id").error("names no line of the bill it refers to")
        _same(ref, "file", line["source"]["file"], at, "the line")
        _same(ref, "locator", line["source"]["locator"], at, "the line")
        for name in ("line_item_type", "charge_type"):
            _same(ref, name, line[name], at, "the line")
        _same_amount(ref, "net_amount", line["net_amount"], at, "the line")

    def _by_id(self, revision_id: str | None) -> dict[str, Document]:
        for row in self.revisions:
            if row["revision_id"] == revision_id:
                return {line["billing_line_id"]: line for line in row["lines"]}
        return {}

    def _replaced(self, row: Document, at: At) -> None:
        """The previous bill's lines whose identities this revision does not contain."""
        name = "replaced_source_rows" if self.version_2 else "removed_lines"
        previous = self._by_id(row["previous_revision_id"])
        own = self._by_id(row["revision_id"])
        listed = row[name]
        _unique([line["billing_line_id"] for line in listed], at.child(name), "billing_line_id")
        _equal(
            {line["billing_line_id"] for line in listed},
            set(previous) - set(own),
            at.child(name),
            "the lines of the bill it replaced",
        )
        for index, line in enumerate(listed):
            line_at = at.child(name).item(index)
            if self.version_2:
                self._line_ref(line, previous, line_at)
            else:
                _equal(line, previous[line["billing_line_id"]], line_at, "the replaced line")

    def _delivery(self, row: Document, at: At) -> None:
        delivered = row["profile"] == CUR_DELIVERY_PROFILE
        _same(
            row,
            "line_identity",
            "source_row" if delivered else "charge_grain",
            at,
            "the revision's profile",
        )
        for name in ("delivery", "delivery_manifest"):
            _equal(row[name] is not None, delivered, at.child(name), "the revision's profile")
        if delivered:
            self._delivery_checks(row, at.child("delivery"))
        else:
            _same(row, "cost_basis", None, at, "the revision's profile")
        _require(bool(row["files"]), at.child("files"), "must not be empty")
        _unique([file["path"] for file in row["files"]], at.child("files"), "path")
        for index, file in enumerate(row["files"]):
            _equal(
                file["uri"] is not None,
                delivered,
                at.child("files").item(index).child("uri"),
                "the revision's profile",
            )
        at_manifest = sum(
            rejection["origin"]["id"] == row["revision_id"]
            and rejection["source"]["file"] == row["delivery_manifest"]
            for rejection in self.evidence["relevant_rejections"]
        )
        _same(row, "delivery_rejections", at_manifest, at, "the listed relevant_rejections")
        self._record_counts(row, row["accepted_lines"], at, elsewhere=at_manifest)
        self._charge_comparison(row, at.child("charge_comparison"))

    def _delivery_checks(self, row: Document, at: At) -> None:
        delivery = row["delivery"]
        checks = delivery["checks"]
        _same(delivery, "manifest_file", row["delivery_manifest"], at, "the revision")
        uris = sorted(file["uri"] for file in row["files"])
        passed = {
            "execution_matches": delivery["execution_id"] == row["source_version"],
            "files_match": sorted(delivery["data_files"] or []) == uris,
            "row_count_matches": delivery["counted_rows"] is not None
            and delivery["declared_row_count"] == delivery["counted_rows"],
        }
        for name, holds in passed.items():
            _require(
                checks[name] is not True or holds,
                at.child("checks").child(name),
                "contradicts what the delivery states",
            )
        # A check that failed or could not be made is itself a relevant rejection, so every
        # check of a complete revision has passed. Unknown is not passed.
        for name, value in checks.items():
            _require(
                value is True or not row["complete"],
                at.child("checks").child(name),
                "has not passed although the revision is complete",
            )

    def _charge_comparison(self, row: Document, at: At) -> None:
        comparison = row["charge_comparison"]
        _equal(
            comparison is not None,
            row["previous_revision_id"] is not None,
            at,
            "the revision it replaced",
        )
        if comparison is None:
            return
        _same(comparison, "previous_revision_id", row["previous_revision_id"], at, "the revision")
        _same(comparison, "key_fields", list(CHARGE_KEY_FIELDS), at, "the key")
        charges_at = at.child("charges")
        _unique([charge["key"] for charge in comparison["charges"]], charges_at, "charge key")
        for side, lines in (
            ("previous_lines", self._by_id(row["previous_revision_id"])),
            ("lines", self._by_id(row["revision_id"])),
        ):
            found: list[str] = []
            for index, charge in enumerate(comparison["charges"]):
                for position, ref in enumerate(charge[side]):
                    ref_at = charges_at.item(index).child(side).item(position)
                    self._line_ref(ref, lines, ref_at)
                    found.append(ref["billing_line_id"])
                    self._charge_key(charge["key"], lines[ref["billing_line_id"]], ref_at)
            _equal(sorted(found), sorted(lines), charges_at, "the lines of the two bills")
        for index, charge in enumerate(comparison["charges"]):
            before = [Decimal(ref["net_amount"]) for ref in charge["previous_lines"]]
            after = [Decimal(ref["net_amount"]) for ref in charge["lines"]]
            if before and after:
                status, same = "in_both", sorted(before) == sorted(after)
            else:
                status, same = "only_in_previous" if before else "only_in_this", None
            charge_at = charges_at.item(index)
            _same(charge, "status", status, charge_at, "its lines")
            _same(charge, "same_amounts", same, charge_at, "its lines")

    @staticmethod
    def _charge_key(key: Document, line: Document, at: At) -> None:
        for name in CHARGE_KEY_FIELDS:
            if name in ("usage_start", "usage_end"):
                _equal(_instant(key[name]), _instant(line[name]), at, "its charge key")
            else:
                _equal(key[name], line[name], at, "its charge key")

    # The active bill, the period and the bridge.

    def _active_bill(self) -> None:
        period = self.document["financial"]["period"]
        bridge = self.document["financial"]["bridge"]
        for name, section in (
            ("financial.period", period),
            ("financial.bridge", bridge),
            ("allocation", self.document["allocation"]),
        ):
            _equal(
                section is not None,
                self.billing["complete"],
                At(self.at.file, name),
                "the active bill",
            )

    def _period_status(self, has_usage_charges: bool) -> str:
        """The status the period engine gives this evidence, in its order of precedence."""
        estimates = [row["estimate"] for row in self.requests if row["estimate"] is not None]
        consolidation = self.evidence["consolidation"]
        if not self.evidence["usage_complete"] or consolidation["has_unresolved"]:
            return PeriodStatus.INCOMPLETE_USAGE.value
        if any(row["status"] != RequestEstimateStatus.PRICED.value for row in estimates):
            return PeriodStatus.INCOMPLETE_PRICING.value
        if not estimates and has_usage_charges:
            return PeriodStatus.UNMATCHED_BILLING.value
        if estimates and not has_usage_charges:
            return PeriodStatus.UNMATCHED_USAGE.value
        return PeriodStatus.COMPARED.value

    def _financial(self) -> None:
        section = self.document["financial"]
        at = self.at.child("financial")
        scenario = self.document["scenario"]
        period, bridge = section["period"], section["bridge"]
        _same(section, "currency", scenario["currency"], at, "the scenario")

        if period is None:
            unavailable = "no_complete_bill"
        else:
            unavailable = period["status"] if period["comparison"] is None else None
        _same(section, "comparison_unavailable_reason", unavailable, at, "the period")
        _same(section, "comparison_available", unavailable is None, at, "the period")
        policies = self.document["references"]["policies"]
        policies_at = self.at.child("references").child("policies")
        for name, value in (
            ("reconciliation_policy_id", period and period["reconciliation_policy_id"]),
            ("cost_bridge_policy_id", bridge and bridge["policy_id"]),
        ):
            _same(policies, name, value, policies_at, "the financial section")
        if period is None or bridge is None:
            return

        period_at, bridge_at = at.child("period"), at.child("bridge")
        lines = self._by_id(self.billing["active_revision_id"])
        for name, value in (
            ("snapshot_id", self.billing["active_snapshot_id"]),
            ("usage_complete", self.evidence["usage_complete"]),
            ("is_final", self.billing["is_final"]),
        ):
            _same(period, name, value, period_at, "the active bill and evidence")
        usage = {
            i for i, line in lines.items() if line["charge_type"] == ChargeType.VARIABLE_USAGE.value
        }
        for name, ids in (
            ("usage_charge_line_ids", usage),
            ("other_charge_line_ids", [i for i in lines if i not in usage]),
        ):
            _equal(sorted(period[name]), sorted(ids), period_at.child(name), "the active bill")

        _same(period, "status", self._period_status(bool(usage)), period_at, "the evidence")
        uncompared = period["status"] in (
            PeriodStatus.INCOMPLETE_USAGE.value,
            PeriodStatus.INCOMPLETE_PRICING.value,
        )
        comparison = period["comparison"]
        _equal(comparison is None, uncompared, period_at.child("comparison"), "the period status")
        _same_amount(
            period,
            "estimated_usage_cost",
            None if comparison is None else comparison["estimated_cost"],
            period_at,
            "the comparison",
        )
        if comparison is not None:
            comparison_at = period_at.child("comparison")
            _same_amount(
                comparison,
                "actual_usage_cost",
                period["actual_usage_cost"],
                comparison_at,
                "the period",
            )
            pricing = self.document["references"]["pricing"]
            for name in ("absolute_tolerance", "relative_tolerance"):
                _same_amount(comparison, name, pricing[name], comparison_at, "the references")
            _equal(
                comparison["variance_percent"] is None,
                Decimal(comparison["estimated_cost"]) == 0,
                comparison_at.child("variance_percent"),
                "the estimate",
            )

        for name in ("actual_usage_cost", "actual_total_cost", "estimated_usage_cost"):
            _same_amount(bridge, name, period[name], bridge_at, "the period")
        _same_amount(
            bridge,
            "usage_difference",
            None if comparison is None else comparison["variance_amount"],
            bridge_at,
            "the comparison",
        )
        for name in ("total_difference", "residual_amount", "usage_within_tolerance"):
            _equal(
                bridge[name] is None, comparison is None, bridge_at.child(name), "the comparison"
            )
        if comparison is not None:
            _same(
                bridge,
                "usage_within_tolerance",
                comparison["status"] == ComparisonStatus.MATCHED.value,
                bridge_at,
                "the comparison",
            )
        listed: list[str] = []
        for name in ("identified_charges", "unclassified_charges"):
            for index, ref in enumerate(bridge[name]):
                self._line_ref(ref, lines, bridge_at.child(name).item(index))
                listed.append(ref["billing_line_id"])
        _equal(
            sorted(listed),
            sorted(period["other_charge_line_ids"]),
            bridge_at.child("identified_charges"),
            "the period's other charges",
        )

    # Allocation.

    def _allocation(self) -> None:
        section = self.document["allocation"]
        policies = self.document["references"]["policies"]
        policies_at = self.at.child("references").child("policies")
        bases = [] if section is None else section["bases"]
        rows = [] if section is None else section["lines"]
        for name, values in (
            ("pooled_weighting_policy_ids", {b["weighting_policy_id"] for b in bases}),
            ("allocation_rounding_policy_ids", {r["rounding_policy_id"] for r in rows}),
            ("consolidation_policy_ids", {r["consolidation"]["policy_id"] for r in self.requests}),
            (
                "pricing_arithmetic_policies",
                {r["estimate"]["arithmetic_policy"] for r in self.requests if r["estimate"]},
            ),
        ):
            _same(policies, name, sorted(values), policies_at, "the results")
        _same(
            self.evidence["consolidation"],
            "policy_ids",
            policies["consolidation_policy_ids"],
            self.at.child("evidence").child("consolidation"),
            "the references",
        )
        if section is None:
            return

        at = self.at.child("allocation")
        for name, value in (
            ("allocation_policy_id", self.document["references"]["allocation_policy_id"]),
            ("currency", self.document["scenario"]["currency"]),
            ("revision_id", self.billing["active_revision_id"]),
            ("snapshot_id", self.billing["active_snapshot_id"]),
            ("stale", self.billing["stale"]),
            ("stale_because", self.billing["stale_because"]),
        ):
            _same(section, name, value, at, "the active bill and references")
        _same_amount(
            section,
            "total_amount",
            self.document["financial"]["period"]["actual_total_cost"],
            at,
            "the total bill",
        )
        _unique([row["owner_id"] for row in section["by_owner"]], at.child("by_owner"), "owner_id")
        _unique([row["method"] for row in bases], at.child("bases"), "method")
        for index, basis in enumerate(bases):
            self._basis(basis, at.child("bases").item(index))

        lines = self._by_id(self.billing["active_revision_id"])
        lines_at = at.child("lines")
        _unique([row["billing_line_id"] for row in rows], lines_at, "billing_line_id")
        _equal(
            sorted(row["billing_line_id"] for row in rows),
            sorted(lines),
            lines_at,
            "the active bill",
        )
        for index, row in enumerate(rows):
            self._allocated_line(row, lines[row["billing_line_id"]], section, lines_at.item(index))

        reasons: dict[str, int] = {}
        for row in rows:
            for reason in row["unallocated_reasons"]:
                reasons[reason] = reasons.get(reason, 0) + 1
        _same(section, "unallocated_reason_line_counts", reasons, at, "the lines")
        _same(section, "unallocated_reasons", sorted(reasons), at, "the lines")
        _equal(
            {row["owner_id"] for row in section["by_owner"]},
            {share["owner_id"] for row in rows for share in row["shares"]},
            at.child("by_owner"),
            "the owners of the lines' shares",
        )

    def _basis(self, basis: Document, at: At) -> None:
        _unique([w["owner_id"] for w in basis["weights"]], at.child("weights"), "owner_id")
        _same(basis, "usable", bool(basis["weights"]), at, "the weights")
        _equal(
            bool(basis["blocking_reasons"]),
            not basis["usable"],
            at.child("blocking_reasons"),
            "whether the basis is usable",
        )
        by_cost = basis["method"] == AllocationMethod.POOLED_ESTIMATED_COST_SHARE.value
        unit = self.document["scenario"]["currency"] if by_cost else REQUEST_WEIGHT_UNIT
        _same(basis, "weight_unit", unit, at, "the method")
        requests = {row["label"]: row for row in self.requests}
        _equal(
            [row["request"] for row in basis["requests"]],
            list(requests),
            at.child("requests"),
            "the requests",
        )
        for index, row in enumerate(basis["requests"]):
            request = requests[row["request"]]
            owner = request["ownership"]
            expected = {
                "group_key": request["group_key"],
                "primary_observation_id": request["primary_observation_id"],
                "provider_request_id": request["provider_request_id"],
                "consolidation_status": request["consolidation"]["status"],
                "ownership_status": owner["status"],
                "ownership_reason": owner["reason"],
                "owner_id": owner["application_id"],
                "conflicting_owner_ids": owner["conflicting_application_ids"],
                "estimate_status": request["estimate"] and request["estimate"]["status"],
            }
            row_at = at.child("requests").item(index)
            for name, value in expected.items():
                _same(row, name, value, row_at, "the request")

    def _allocated_line(self, row: Document, line: Document, section: Document, at: At) -> None:
        for name, value in (
            ("snapshot_id", section["snapshot_id"]),
            ("revision_id", section["revision_id"]),
            ("source", line["source"]),
            ("line_item_type", line["line_item_type"]),
            ("charge_type", line["charge_type"]),
        ):
            _same(row, name, value, at, "the billing line")
        _same_amount(row, "amount", line["net_amount"], at, "the billing line")
        _unique([s["owner_id"] for s in row["shares"]], at.child("shares"), "owner_id")
        _unique([w["owner_id"] for w in row["weights"]], at.child("weights"), "owner_id")
        _equal(
            [s["owner_id"] for s in row["shares"]],
            [w["owner_id"] for w in row["weights"] if w["owner_id"] is not None],
            at.child("shares"),
            "the weights",
        )
        method = row["policy_method"]
        pooled = method in (
            AllocationMethod.POOLED_ESTIMATED_COST_SHARE.value,
            AllocationMethod.POOLED_REQUEST_SHARE.value,
        )
        direct = method == AllocationMethod.DIRECT_BY_TAG.value
        kind = AllocationKind.UNALLOCATED
        if pooled or direct:
            kind = AllocationKind.USAGE_WEIGHTED if pooled else AllocationKind.DIRECT
        _same(row, "kind", kind.value, at, "the policy method")
        _same(row, "basis_method", method if pooled else None, at, "the method")
        _equal(row["tag_ownership"] is not None, direct, at.child("tag_ownership"), "the method")

        basis = next((b for b in section["bases"] if b["method"] == method), None)
        if pooled:
            _require(basis is not None, at.child("basis_method"), "names no pooled basis")
        _same(
            row,
            "weighting_policy_id",
            basis["weighting_policy_id"] if pooled and basis else None,
            at,
            "the pooled basis",
        )
        if pooled and basis:
            _same(row, "weights", basis["weights"], at, "the pooled basis")
            _same(
                row,
                "unallocated_reasons",
                basis["ownerless_reasons"] if basis["usable"] else basis["blocking_reasons"],
                at,
                "the pooled basis",
            )
        mapping_ids: list[str] = []
        if direct:
            tags = row["tag_ownership"]
            self._resolution(
                tags,
                {row["billing_line_id"]},
                at.child("tag_ownership"),
                subject_time=line["usage_start"],
                untimed_reason=OwnershipReason.NO_EVALUATION_TIME,
            )
            if tags["status"] == OwnershipStatus.ATTRIBUTED.value:
                mapping_ids = tags["mapping_ids"]
        _same(row, "mapping_ids", mapping_ids, at, "the tag ownership")

        if not row["unallocated_reasons"]:
            outcome = AllocationOutcome.ALLOCATED
            _require(
                Decimal(row["unallocated_amount"]) == 0,
                at.child("unallocated_reasons"),
                "is empty although an amount is unallocated",
            )
        elif pooled and basis:
            outcome = (
                AllocationOutcome.OWNERLESS_SHARE_UNALLOCATED
                if basis["usable"]
                else AllocationOutcome.BLOCKED
            )
        elif direct:
            outcome = AllocationOutcome.OWNER_UNRESOLVED
        else:
            outcome = AllocationOutcome.UNALLOCATED_BY_POLICY
        _same(row, "outcome", outcome, at, "the method and reasons")
        _same(
            row,
            "ownerless_weight_without_unallocated_amount",
            outcome == AllocationOutcome.OWNERLESS_SHARE_UNALLOCATED
            and Decimal(row["unallocated_amount"]) == 0,
            at,
            "the outcome",
        )

    # Flags and review, which restate the sections above.

    def _flags_and_review(self) -> None:
        document = self.document
        billing = self.billing
        financial = document["financial"]
        allocation = document["allocation"]
        review = document["review"]
        flags = document["flags"]
        at = self.at.child("flags")
        consolidation = self.evidence["consolidation"]
        estimates = [row["estimate"] for row in self.requests if row["estimate"] is not None]
        expected = {
            "synthetic": document["scenario"]["synthetic"],
            "requires_review": review["requires_review"],
            "usage_complete": self.evidence["usage_complete"],
            "consolidation_unresolved": consolidation["has_unresolved"],
            "pricing_complete": all(
                e["status"] == RequestEstimateStatus.PRICED.value for e in estimates
            ),
            "billing_complete": billing["complete"],
            "billing_final": billing["is_final"],
            "provisional_billing": billing["provisional"],
            "adjusts_final_revision": billing["adjusts_final_revision"],
            "stale_active_revision": billing["stale"],
            "compared": financial["comparison_available"],
            "every_request_attributed": all(
                row["ownership"]["status"] == OwnershipStatus.ATTRIBUTED.value
                for row in self.requests
            ),
            "allocation_available": allocation is not None,
            "every_line_fully_allocated": None
            if allocation is None
            else all(
                not row["unallocated_reasons"] and Decimal(row["unallocated_amount"]) == 0
                for row in allocation["lines"]
            ),
        }
        for name, value in expected.items():
            _same(flags, name, value, at, "the sections it restates")

        period, bridge = financial["period"], financial["bridge"]
        comparison = period and period["comparison"]
        unmatched = (PeriodStatus.UNMATCHED_USAGE.value, PeriodStatus.UNMATCHED_BILLING.value)
        conditions = {
            ReviewReason.USAGE_INCOMPLETE: not flags["usage_complete"],
            ReviewReason.CONSOLIDATION_UNRESOLVED: flags["consolidation_unresolved"],
            ReviewReason.CONSOLIDATION_DISCREPANCY: bool(consolidation["discrepancies"]),
            ReviewReason.PRICING_INCOMPLETE: not flags["pricing_complete"],
            ReviewReason.BILLING_INCOMPLETE: not billing["complete"],
            ReviewReason.STALE_ACTIVE_REVISION: billing["stale"],
            ReviewReason.PERIOD_NOT_COMPARED: period is not None and period["status"] in unmatched,
            ReviewReason.USAGE_VARIANCE_OUTSIDE_TOLERANCE: comparison is not None
            and comparison["status"] == ComparisonStatus.VARIANCE.value,
            ReviewReason.UNCLASSIFIED_CHARGES: bridge is not None
            and any(Decimal(ref["net_amount"]) != 0 for ref in bridge["unclassified_charges"]),
            ReviewReason.UNBLENDED_COST_BASIS: billing.get("active_cost_basis")
            == CostBasis.UNBLENDED_COST.value,
        }
        review_at = self.at.child("review")
        _same(
            review,
            "reasons",
            sorted(reason.value for reason, holds in conditions.items() if holds),
            review_at,
            "the sections it summarizes",
        )
        _same(review, "requires_review", bool(review["reasons"]), review_at, "the review reasons")
        if bridge is not None:
            own = (
                ReviewReason.PERIOD_NOT_COMPARED,
                ReviewReason.USAGE_VARIANCE_OUTSIDE_TOLERANCE,
                ReviewReason.UNCLASSIFIED_CHARGES,
                ReviewReason.CONSOLIDATION_DISCREPANCY,
            )
            _same(
                bridge,
                "requires_review",
                comparison is None or any(conditions[reason] for reason in own),
                self.at.child("financial").child("bridge"),
                "the conditions it summarizes",
            )


# --- Entry point -------------------------------------------------------------------------


def validate_report(value: object, file: str) -> Document:
    """The report document in a parsed JSON value, with only its documented members.

    Raises InputError, naming the file and the field, for the first problem found.
    """
    at = At(file)
    document = parse_structure(value, at)
    _Agreement(document, at).check()
    return document
