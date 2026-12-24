"""Pure response-shaping helpers.

Kept separate from server.py so they can be tested without a configuration.
"""

from __future__ import annotations

from typing import Any


def project(data: Any, fields: list[str] | None) -> Any:
    """Narrow records to the requested fields.

    Buildium returns fat objects — an owner record carries tax IDs, fax numbers
    and mailing addresses even when the caller only wanted PropertyIds. Left
    unfiltered that burns context and needlessly surfaces PII.

    A dot reaches into a nested object or a list of them:
    "AccountDetails.Rent", "Tenants.Id". The nesting is kept in the result.
    """
    if not fields:
        return data

    # {"Id": None, "AccountDetails": {"Rent": None}}; None keeps the whole value.
    wanted: dict[str, Any] = {}
    for name in fields:
        *parents, leaf = name.split(".")
        node = wanted
        for part in parents:
            node = node.setdefault(part, {})
            if node is None:  # the whole parent was asked for already
                break
        else:
            node[leaf] = None

    def pick(value: Any, tree: dict[str, Any] | None) -> Any:
        if tree is None:
            return value
        if isinstance(value, list):
            return [pick(item, tree) for item in value]
        if isinstance(value, dict):
            return {k: pick(v, tree[k]) for k, v in value.items() if k in tree}
        return value

    return pick(data, wanted)


def _has_field(value: Any, parts: list[str]) -> bool | None:
    """Whether `value` has this field, or None if it cannot show either way,
    because something on the way there is null or an empty list."""
    if not parts:
        return True
    if value is None:
        return None
    if isinstance(value, list):
        answers = {_has_field(item, parts) for item in value}
        return True if True in answers else False if False in answers else None
    if not isinstance(value, dict) or parts[0] not in value:
        return False
    return _has_field(value[parts[0]], parts[1:])


def with_data(out: dict[str, Any], data: Any, fields: list[str] | None) -> dict[str, Any]:
    """Add `data`, narrowed to `fields`, to a result.

    A requested field that no record has is named in `fields_not_found`.
    Dropped silently, a misspelled one reads as "these records have no rent".
    """
    out["data"] = project(data, fields)
    missing = [f for f in fields or [] if _has_field(data, f.split(".")) is False]
    if missing:
        out["fields_not_found"] = missing
    return out


# The fields Buildium uses for a record's human-readable label. A superset of
# guards.NAME_FIELDS: whatever made a create identifiable as a fixture must
# identify it on the way back out.
NAME_FIELDS = ("Name", "Title", "Subject", "CategoryName", "CompanyName",
               "FirstName", "UnitNumber", "Memo")


def is_fixture(record: Any, prefix: str) -> bool:
    """Whether a record was created by test tooling rather than by real use.

    Test fixtures cannot be deleted from most Buildium collections — only 14 of
    462 operations support DELETE — so any sandbox that has been exercised
    accumulates them permanently. That makes every count ambiguous unless the
    ambiguity is surfaced: a model asked "how many leases have co-tenants" has
    no way to know some of the answer is test data unless something says so.
    """
    if not isinstance(record, dict) or not prefix:
        return False
    for key in NAME_FIELDS:
        value = record.get(key)
        if isinstance(value, str) and value.startswith(prefix):
            return True
    return False


def split_fixtures(records: list[Any], prefix: str) -> tuple[list[Any], list[Any]]:
    """Partition into (real, fixture)."""
    real, fixtures = [], []
    for record in records:
        (fixtures if is_fixture(record, prefix) else real).append(record)
    return real, fixtures


def list_result(
    data: Any, limit: int, offset: int, fields: list[str] | None = None,
    fixture_prefix: str = "", exclude_fixtures: bool = False,
    total: int | None = None,
) -> dict[str, Any]:
    """Wrap a list response with pagination metadata.

    `total` is what Buildium's X-Total-Count said, and makes `has_more` exact.
    Without it `has_more` is inferred: a full page implies there may be
    another, so a collection whose size is an exact multiple of `limit`
    reports has_more on its last page.
    """
    items = data if isinstance(data, list) else [data]
    end = offset + len(items)
    if total is not None and items and total < end:
        total = None  # contradicted by the records already here
    # An empty page has nothing after it, whatever a total says: it gives no
    # offset to go on from but its own, and a caller would loop.
    has_more = bool(items) and (end < total if total is not None else len(items) == limit)
    real, fixtures = split_fixtures(items, fixture_prefix)
    kept = real if exclude_fixtures else items

    out: dict[str, Any] = {
        "ok": True,
        "count": len(kept),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": end if has_more else None,
    }
    # Buildium's total includes fixtures, so beside a count without them it
    # would mislead.
    if total is not None and not exclude_fixtures:
        out["total_count"] = total
    if total is not None and not items and end < total and limit > 0:
        out["truncation_note"] = (f"Buildium sent an empty page but says {total} records "
                                  "match. Try again before concluding there are none.")
    with_data(out, kept, fields)
    # Only mentioned when there is something to mention, so the common case
    # stays uncluttered.
    if fixtures:
        out["fixture_count"] = len(fixtures)
        out["fixtures_excluded"] = exclude_fixtures
        if not exclude_fixtures:
            out["fixture_note"] = (
                f"{len(fixtures)} of these {len(items)} records are test "
                f"fixtures (name starts with {fixture_prefix!r}). They are real "
                "records in this account and most cannot be deleted. Pass "
                "exclude_fixtures=true to count only genuine data."
            )
    return out
