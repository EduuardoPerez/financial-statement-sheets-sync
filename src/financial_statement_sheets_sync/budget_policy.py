"""Consume processor-owned scoped decisions without changing source identity."""

from datetime import date, datetime
from typing import Any

from .historical import _digest
from .package import ReconciliationPackage


def unpack_choices(
    package: ReconciliationPackage, document: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    if document.get("artifact_kind") != "budget_policy_choices":
        return document, {}
    if document.get("schema_version") != "1.0":
        raise ValueError("unsupported budget policy choices version")
    choices = document["choices"]
    context = document["decision_context"]
    artifact = document["source_decisions"]
    if (
        not isinstance(choices, dict)
        or context.get("schema_version") != "1.0"
        or artifact.get("schema_version") != "1.0"
        or artifact.get("artifact_kind") != "source_decisions"
        or artifact.get("owner") != "processor"
        or artifact.get("as_of") != context.get("as_of")
        or artifact.get("context_sha256") != _digest(context)
        or artifact.get("payload_sha256")
        != _digest(
            {key: value for key, value in artifact.items() if key != "payload_sha256"}
        )
    ):
        raise ValueError("invalid source decision artifact or context")
    observations = {item["observation_id"]: item for item in package.observations}
    evidence = {item["id"]: item["sha256"] for item in context["evidence"]}
    subjects = {item["observation_id"]: item for item in context["subjects"]}
    outcomes = {item["observation_id"]: item for item in artifact["outcomes"]}
    revisions = {item["revision_id"]: item for item in artifact["revisions"]}
    if (
        len(evidence) != len(context["evidence"])
        or len(subjects) != len(context["subjects"])
        or len(outcomes) != len(artifact["outcomes"])
        or len(revisions) != len(artifact["revisions"])
        or subjects.keys() != outcomes.keys()
    ):
        raise ValueError("ambiguous source decision artifact")
    as_of = datetime.fromisoformat(context["as_of"])
    if as_of.tzinfo is None:
        raise ValueError("source decision timestamp requires timezone")
    bound = {}
    for oid, subject in subjects.items():
        outcome = outcomes[oid]
        if oid not in observations or evidence.get(oid) != _digest(observations[oid]):
            raise ValueError("source decision observation drift")
        if outcome["state"] not in {"confirmed", "policy_applied", "unresolved"}:
            raise ValueError("invalid source decision state")
        selected = [revisions[rid] for rid in outcome["revision_ids"]]
        day = date.fromisoformat(subject["effective_date"])
        attrs = subject["attributes"]
        for field, actual in (
            ("system", observations[oid]["source"]["system"]),
            ("currency", observations[oid]["parsed"]["currency"]),
        ):
            if field in attrs and attrs[field] != actual:
                raise ValueError("source decision attribute drift")

        if outcome["state"] != "unresolved" and (
            not selected
            or not isinstance(outcome["category"], str)
            or not outcome["category"].strip()
            or any(
                revision["category"] != outcome["category"]
                or revision["provenance"] != "owner_confirmed"
                or revision["policy_version"] != subject["policy_version"]
                or revision["action"] != "set"
                or datetime.fromisoformat(revision["decided_at"]) > as_of
                or date.fromisoformat(revision["effective_from"]) > day
                or (
                    revision["effective_until"] is not None
                    and date.fromisoformat(revision["effective_until"]) < day
                )
                or any(
                    evidence.get(ref["id"]) != ref["sha256"]
                    for ref in revision["evidence"]
                )
                or not _matches_scope(revision["scope"], outcome["state"], oid, attrs)
                for revision in selected
            )
        ):
            raise ValueError("invalid source decision category")
        bound[oid] = {
            **outcome,
            "effective_date": subject["effective_date"],
            "policy_version": subject["policy_version"],
        }
    return choices, bound


def _matches_scope(
    scope: dict[str, Any], state: str, oid: str, attrs: dict[str, Any]
) -> bool:
    kind = scope["kind"]
    if state == "confirmed":
        return kind in {"transaction", "finite_set"} and oid in scope["observation_ids"]
    return (
        kind in {"rule", "policy"}
        and bool(scope["match"])
        and all(attrs.get(key) == value for key, value in scope["match"].items())
    )


def scoped_category(
    historical: dict[str, Any], choice: dict[str, Any], decisions: dict[str, Any]
) -> tuple[dict[str, Any], str | None, list[dict[str, Any]]]:
    outcomes = [
        decisions[oid] for oid in historical["observation_ids"] if oid in decisions
    ]
    if not outcomes:
        return choice, None, []
    if len(outcomes) != len(historical["observation_ids"]) or any(
        item["effective_date"] != historical["budget_date"] for item in outcomes
    ):
        return choice, "source_decision_scope_mismatch", outcomes
    if any(
        item["state"] == "unresolved" and item["reason"] != "no_confirmed_decision"
        for item in outcomes
    ):
        return choice, "unresolved_source_decision", outcomes
    resolved = [item for item in outcomes if item["state"] != "unresolved"]
    if not resolved:
        return choice, None, outcomes
    categories = {item["category"] for item in resolved}
    if len(categories) != 1 or len(resolved) != len(outcomes):
        return choice, "conflicting_source_categories", outcomes
    category = categories.pop()
    if "category" in choice or "category_allocations" in choice:
        if any(item["state"] == "confirmed" for item in resolved) and (
            choice.get("category") != category or "category_allocations" in choice
        ):
            return choice, "conflicting_owner_override", outcomes
        return choice, None, outcomes
    return {**choice, "category": category}, None, outcomes
