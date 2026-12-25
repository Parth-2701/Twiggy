from __future__ import annotations

from pydantic import BaseModel, Field


class DeliveryAddressInput(BaseModel):
    address: str = Field(min_length=3, max_length=300)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    label: str = Field(default="Home", max_length=80)


class SignupRequest(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    diet: str = Field(default="veg")
    allergens: list[str] = Field(default_factory=list)
    city: str
    budget: int | None = Field(default=None, gt=0)
    delivery_address: DeliveryAddressInput


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class ProfilePatchRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    diet: str | None = None
    allergens: list[str] | None = None
    city: str | None = None
    budget: int | None = Field(default=None, gt=0)
    clear_budget: bool = False
    delivery_address: DeliveryAddressInput | None = None


class EvalTokenRequest(BaseModel):
    diet: str
    allergens: list[str] = Field(default_factory=list)
    city: str
    budget: int | None = Field(default=None, gt=0)


class EvalTokenResponse(BaseModel):
    token: str


class CartAddRequest(BaseModel):
    dish_id: str = Field(min_length=1, max_length=16)
    quantity: int = Field(default=1, ge=1, le=50)
    jain_only: bool = False
    max_total: int | None = Field(default=None, gt=0)


class CartUpdateRequest(BaseModel):
    quantity: int = Field(ge=0, le=50)
    max_total: int | None = Field(default=None, gt=0)


class CartBudgetRequest(BaseModel):
    active_budget: int | None = Field(default=None, gt=0)
    clear_budget: bool = False


class PlaceOrderRequest(BaseModel):
    confirmation_id: str = Field(min_length=1, max_length=64)
