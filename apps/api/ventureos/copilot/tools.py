"""Registered domain operations for the deterministic RFQ assistant."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import Connection
from pydantic import BaseModel, ConfigDict, ValidationError

from ventureos.business import service as inventory
from ventureos.copilot import intake
from ventureos.identity import service as identity
from ventureos.procurement import service as procurement


class Refusal(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Actor:
    tenant_id: UUID
    user_id: UUID


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Lookup(Arguments):
    buyer_item_id: UUID


class ItemSnapshot(Arguments):
    name: str
    category_code: str
    specs: dict[str, str]
    base_unit: Literal["kg", "L", "unit"]


class ProposalInput(Arguments):
    terms: procurement.RfqCreate
    item: ItemSnapshot


class Draft(Arguments):
    terms: procurement.ResolvedTerms
    item: ItemSnapshot


def extract(conn: Connection, actor: Actor, message: intake.BuyerMessage) -> procurement.RfqCreate | intake.Clarification:
    try:
        parsed = intake.parse(message.text)
    except TimeoutError as exc:
        raise intake.IntakeUnavailable from exc
    return resolve_extraction(conn, actor, ExtractedRequest(result=parsed))


class ExtractedRequest(Arguments):
    result: intake.ParsedRequest | intake.Clarification


def resolve_extraction(conn: Connection, actor: Actor, extraction: ExtractedRequest) -> procurement.RfqCreate | intake.Clarification:
    parsed = extraction.result
    if isinstance(parsed, intake.Clarification):
        return parsed
    matches = inventory.match_active_item_name(conn, actor.tenant_id, parsed.item)
    if len(matches) != 1:
        return intake.Clarification(question="Use the exact name of one active inventory item and resend the full "
                                    "request. If names are duplicated, select the item in the manual RFQ form.")
    item = matches[0]
    if parsed.price_unit and parsed.price_unit != item["base_unit"]:
        return intake.Clarification(question=f"Please resend the full request with the INR budget per {item['base_unit']}.")
    try:
        quantity = inventory.to_base_quantity(parsed.quantity, parsed.unit, base_unit=item["base_unit"], pack_size=None)
    except inventory.InvalidQuantity:
        return intake.Clarification(question=f"Please resend the full request with a valid quantity in {item['base_unit']}.")
    now = datetime.now(UTC)
    try:
        deadline = intake.needed_by(parsed.deadline, ZoneInfo(item["timezone"]), now)
        if deadline <= now:
            raise ValueError("past deadline")
    except ValueError:
        return intake.Clarification(question="Please resend the full request with a valid future deadline.")
    try:
        return procurement.RfqCreate(buyer_item_id=item["id"], quantity=quantity, needed_by=deadline,
                                     budget_unit_price=parsed.price)
    except ValidationError:
        return intake.Clarification(question="Please resend the full request with a positive quantity and, "
                                    "if supplied, a positive unit budget with at most four decimal places.")


def lookup(conn: Connection, actor: Actor, args: Lookup) -> ItemSnapshot:
    try:
        item = inventory.get_item(conn, args.buyer_item_id, lock=True)
    except inventory.ItemNotFound:
        raise Refusal("ITEM_NOT_FOUND") from None
    if item["tenant_id"] != actor.tenant_id:
        raise Refusal("ITEM_NOT_FOUND")
    return ItemSnapshot(**{field: item[field] for field in ItemSnapshot.model_fields})


def prepare(conn: Connection, actor: Actor, draft: ProposalInput) -> Draft:
    try:
        terms = procurement.draft_terms(conn, draft.terms)
    except procurement.InvalidRequestTerms:
        raise Refusal("INVALID_RFQ_TERMS") from None
    return Draft(terms=terms, item=draft.item)


class SavedDraft(Arguments):
    rfq_id: UUID
    status: Literal["draft"]


def save(conn: Connection, actor: Actor, draft: Draft) -> SavedDraft:
    if not identity.has_buyer_access(conn, actor.user_id, actor.tenant_id):
        raise Refusal("TENANT_FORBIDDEN")
    try:
        row = procurement.create_rfq(conn, actor.tenant_id, actor.user_id, draft.terms.model_dump())
    except procurement.InvalidRequestTerms:
        raise Refusal("APPROVAL_STALE") from None
    return SavedDraft(rfq_id=row["id"], status=row["status"])


@dataclass(frozen=True)
class Tool[Input: BaseModel, Output: BaseModel]:
    name: str
    kind: Literal["read", "compute", "mutate"]
    arguments: type[Input]
    run: Callable[[Connection, Actor, Input], Output]


EXTRACT = Tool("rfq.extract_request", "read", intake.BuyerMessage, extract)
RESOLVE = Tool("rfq.resolve_intake", "read", ExtractedRequest, resolve_extraction)
INVENTORY = Tool("inventory.lookup", "read", Lookup, lookup)
PROPOSE = Tool("rfq.propose_draft", "compute", ProposalInput, prepare)
SAVE = Tool("rfq.save_draft", "mutate", Draft, save)
REGISTRY = {tool.name: tool for tool in (EXTRACT, RESOLVE, INVENTORY, PROPOSE, SAVE)}
