"""Deterministic step-aware proration of a partially covered pool."""
from decimal import Decimal


RULE_VERSION = "largest-remainder-v1"


def allocate(commitments: list[dict], quoted: Decimal, step: Decimal) -> dict | None:
    total = sum(row["desired_qty"] for row in commitments)
    if not commitments or not 0 < quoted <= total or step <= 0 or quoted % step:
        return None

    # Compute exact remainders in step units with a common denominator.
    units = int(quoted / step)
    shares = {}
    candidates = []
    for row in commitments:
        numerator = units * row["desired_qty"]
        whole, remainder = divmod(numerator, total)
        shares[row["id"]] = whole * step
        if shares[row["id"]] + step <= row["desired_qty"]:
            candidates.append((-remainder, row["created_at"], row["id"]))

    extra = units - int(sum(shares.values()) / step)
    if extra > len(candidates):
        return None
    for _, _, commitment_id in sorted(candidates)[:extra]:
        shares[commitment_id] += step
    if any(shares[row["id"]] < row["min_qty"] for row in commitments):
        return None
    return shares
