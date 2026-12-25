"""What Buildium enforces but its OpenAPI document does not say.

Every entry was found by calling the API and reading what it refused.
describe_endpoint reports them before a call, and the error translation in
client.py repeats them after one.
"""

from __future__ import annotations

from typing import Any

# Query params Buildium requires. The spec lists them, but marks only
# esignaturestatuses required.
KNOWN_REQUIRED_HINTS: dict[str, str] = {
    "/v1/bills": "requires BOTH 'frompaiddate' and 'topaiddate' — the default "
                 "PaidStatus filter returns paid bills, and those need a paid-date "
                 "window. Neither is marked required in the spec",
    "/v1/inventoryassets": "requires 'entitytype' (Rental or Association) and "
                           "'entityid'; neither is marked required in the spec",
    "/v1/inventorystorages": "requires 'entitytype' (Rental or Association) and "
                             "'entityid'; neither is marked required in the spec",
    "/v1/leases/renewals": "requires 'esignaturestatuses' with at least one value",
}

# The widest date range each endpoint accepts, in days. Measured, because it
# differs: most collections have no cap at all, /v1/leases/{leaseId}/transactions
# among them. An endpoint missing here has none, or could not be measured; the
# error message covers those.
DATE_RANGE_CAPS: dict[str, int] = {
    "/v1/associations/ownershipaccounts/recurringtransactions": 365,
    "/v1/bankaccounts/{bankAccountId}/checks": 365,
    "/v1/bankaccounts/{bankAccountId}/deposits": 365,
    "/v1/bankaccounts/{bankAccountId}/quickdeposits": 365,
    "/v1/bankaccounts/{bankAccountId}/transactions": 365,
    "/v1/bankaccounts/{bankAccountId}/transfers": 365,
    "/v1/bankaccounts/{bankAccountId}/withdrawals": 365,
    "/v1/bills": 365,
    "/v1/communications/emails": 90,
    "/v1/creditcardaccounts/{creditCardAccountId}/transactions": 365,
    "/v1/generalledger": 365,
    "/v1/leases/recurringtransactions": 365,
    "/v1/leases/renewalhistory": 365,
    "/v1/leases/rent": 365,
    "/v1/rentals/{propertyId}/meterreadings": 365,
    "/v1/vendors/{vendorId}/transactions": 365,
}


BILLS_NOTE = (
    "Only bills PAID between those dates are here, whenever they are dated. Unpaid ones "
    "need a second call, with paidstatus=Unpaid and no dates. For everything a vendor "
    "billed in a period, use /v1/vendors/{vendorId}/transactions with "
    "transactiontypes=Bill."
)
LEASE_DATES_NOTE = (
    "leasedatefrom is the earliest START date and leasedateto the latest END date, so "
    "together they mean leases that begin and end between them. For leases ending in a "
    "period, pass only leasedateto and keep the rows whose LeaseToDate falls in it; "
    "leases with no end date come back too. For leases starting in one, pass only "
    "leasedatefrom and look at LeaseFromDate the same way."
)


PATCH_NOTE = (
    "Give only the fields to change, as an object. It is sent as the JSON Patch that "
    "Buildium takes; the object the schema shows is refused by Buildium itself."
)


def query_note(method: str, path: str, query: dict[str, Any]) -> str | None:
    """What this particular query means, where that is not what it looks like.

    In the result rather than only in describe_endpoint, because someone who
    thinks they know what a filter means does not look it up.
    """
    if method.upper() != "GET":
        return None
    if path == "/v1/leases" and {"leasedatefrom", "leasedateto"} <= query.keys():
        return LEASE_DATES_NOTE
    if path == "/v1/bills" and query.get("paidstatus", "Paid") == "Paid":
        return BILLS_NOTE
    return None


def date_range_advice(days: int) -> str:
    return (f"Buildium accepts at most {days} days between the start and end dates "
            "here. For a longer period, make one call per window and combine them.")


def notes_for(method: str, path: str) -> list[str]:
    """What to know before calling this endpoint. `path` is the spec's template."""
    if method.upper() == "PATCH":
        return [PATCH_NOTE]
    if method.upper() != "GET":
        return []
    notes = []
    if path in KNOWN_REQUIRED_HINTS:
        notes.append(f"This endpoint {KNOWN_REQUIRED_HINTS[path]}.")
    if path == "/v1/bills":
        notes.append(BILLS_NOTE)
    if path == "/v1/leases":
        notes.append(LEASE_DATES_NOTE)
    if path in DATE_RANGE_CAPS:
        notes.append(date_range_advice(DATE_RANGE_CAPS[path]))
    return notes
