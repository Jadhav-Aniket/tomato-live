from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import AliasChoices, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.orders.state_machine import Status
from app.schemas import Point


class Item(BaseModel):
    menu_item_id: str | None = Field(
        None, max_length=80, validation_alias=AliasChoices("menu_item_id", "item_id", "id")
    )
    name: str | None = Field(None, min_length=1, max_length=120)
    quantity: int = Field(1, ge=1, le=100, validation_alias=AliasChoices("quantity", "qty"))
    price: Decimal | None = Field(
        None,
        gt=0,
        le=1_000_000,
        decimal_places=2,
        validation_alias=AliasChoices("price", "unit_price"),
        description="Used only in eval mode, for items that are not on the menu",
    )

    @model_validator(mode="after")
    def identified(self):
        if not (self.menu_item_id or self.name):
            raise ValueError("send menu_item_id or name")
        return self


class CreateOrder(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "restaurant_id": "res_...",
                "items": [{"name": "Paneer Biryani", "quantity": 2, "price": 249}],
                "dropoff": {"lat": 12.9716, "lng": 77.5946},
                "address": "12 MG Road",
            }
        }
    )

    restaurant_id: str = Field(min_length=1, max_length=80)
    items: list[Item] = Field(min_length=1, max_length=50)
    dropoff: Point | None = Field(
        None,
        description="Defaults to the customer's saved location",
        validation_alias=AliasChoices("dropoff", "drop", "drop_off", "delivery_location", "delivery", "location"),
    )
    address: str | None = Field(None, max_length=300)


class ChangeStatus(BaseModel):
    status: Annotated[Status, BeforeValidator(lambda v: v.strip().upper() if isinstance(v, str) else v)]
    reason: str | None = Field(None, max_length=300)


class RiderOut(BaseModel):
    id: str
    name: str
    location: Point | None
    location_at: datetime | None = None
    online: bool


class OrderOut(BaseModel):
    id: str
    status: Status
    total: float
    currency: str
    payment_status: str
    items: list[dict[str, Any]]
    customer_id: str
    restaurant_id: str
    rider_id: str | None
    pickup: dict[str, float]
    dropoff: dict[str, Any]
    rider: RiderOut | None
    eta_seconds: int | None
    batched: bool
    placed_at: datetime
    accepted_at: datetime | None
    promised_at: datetime | None
    ready_at: datetime | None
    assigned_at: datetime | None
    picked_up_at: datetime | None
    delivered_at: datetime | None
    cancelled_at: datetime | None
    cancel_reason: str | None
