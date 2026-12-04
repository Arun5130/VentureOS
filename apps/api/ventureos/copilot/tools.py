"""Registered domain operations for the deterministic RFQ assistant."""
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from psycopg import Connection
from pydantic import BaseModel, ConfigDict

from ventureos.business import service as inventory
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


INVENTORY = Tool("inventory.lookup", "read", Lookup, lookup)
PROPOSE = Tool("rfq.propose_draft", "compute", ProposalInput, prepare)
SAVE = Tool("rfq.save_draft", "mutate", Draft, save)
REGISTRY = {tool.name: tool for tool in (INVENTORY, PROPOSE, SAVE)}
