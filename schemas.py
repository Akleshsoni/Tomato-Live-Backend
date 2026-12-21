"""Public response contracts shared across endpoints and Swagger."""

from pydantic import BaseModel


class ErrorDetail(BaseModel):
    code: int
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class Order(BaseModel):
    id: str
    customer_id: str
    restaurant_id: str
    status: str
    total: int
    paid: bool
    rider_id: str | None


class Login(BaseModel):
    id: str
    token: str


class Rider(Login):
    capacity: int


class Actors(BaseModel):
    riders: list[Rider]
    customers: list[Login]
    restaurants: list[Login]


class Offer(BaseModel):
    offer_id: str
    order_id: str
    expires_at: float


class Offers(BaseModel):
    offers: list[Offer]


class Coordinates(BaseModel):
    lat: float
    lng: float


class Stop(BaseModel):
    order_id: str
    status: str
    position: int
    destination: Coordinates


class Route(BaseModel):
    route_id: str
    restaurant_id: str
    pickup: Coordinates
    stops: list[Stop]
    batched: bool


class Plan(BaseModel):
    routes: list[Route]


class Milestone(BaseModel):
    event: str
    at: float
    detail: str | None


class Timeline(BaseModel):
    events: list[Milestone]


class SupportReply(BaseModel):
    id: str
    status: str
    rider_id: str | None
    location: Coordinates | None
    eta_seconds: int | None
    stops_before: int | None = None
    answer: str
    intent: str
    delay_reason: str
    tools: list[str]


class Demo(BaseModel):
    orders: list[str]
    token: str


class Delay(BaseModel):
    order_id: str
    reason: str


class Metrics(BaseModel):
    orders: dict[str, int]
    online_riders: int
    due_jobs: int
    open_offers: int
    batched_routes: int
    surge_offers: int
    streams: int
    worker_failures: int
    worker_lag_seconds: float
