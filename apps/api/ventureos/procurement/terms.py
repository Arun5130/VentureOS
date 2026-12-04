"""Validated terms shared by manual and assisted RFQ drafting."""
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from ventureos.procurement import scoring

Quantity = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
Money = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=4)]
ScoringWeight = Annotated[Decimal, Field(ge=0, le=1, max_digits=7, decimal_places=6)]


class RfqCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    buyer_item_id: UUID
    quantity: Quantity
    budget_unit_price: Money | None = None
    needed_by: AwareDatetime
    scoring_weights: dict[str, ScoringWeight] | None = None

    @model_validator(mode="after")
    def validate_scoring_weights(self):
        if self.scoring_weights is not None:
            scoring.validate_weights(self.scoring_weights)
        return self


class ResolvedTerms(RfqCreate):
    scoring_weights: dict[str, ScoringWeight]
