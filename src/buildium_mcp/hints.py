"""What Buildium enforces but its OpenAPI document does not say.

Every entry was found by calling the API and reading what it refused.
describe_endpoint reports them before a call, and the error translation in
client.py repeats them after one.
"""

from __future__ import annotations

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


def date_range_advice(days: int) -> str:
    return (f"Buildium accepts at most {days} days between the start and end dates "
            "here. For a longer period, make one call per window and combine them.")


def notes_for(method: str, path: str) -> list[str]:
    """What to know before calling this endpoint. `path` is the spec's template."""
    if method.upper() != "GET":
        return []
    notes = []
    if path in KNOWN_REQUIRED_HINTS:
        notes.append(f"This endpoint {KNOWN_REQUIRED_HINTS[path]}.")
    if path in DATE_RANGE_CAPS:
        notes.append(date_range_advice(DATE_RANGE_CAPS[path]))
    return notes
