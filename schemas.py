"""Public response contracts shared across endpoints and Swagger."""

from typing import Literal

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
    distance_m: int | None
    eta_source: str
    dispatch_issue: str | None
    language: str
    stops_before: int | None = None
    answer: str
    intent: str
    intents: list[str]
    evidence: dict[str, dict[str, str | int | float | bool | None]]
    delay_reason: str
    tools: list[str]


class Demo(BaseModel):
    orders: list[str]
    token: str


class Delay(BaseModel):
    order_id: str
    reason: str


class DispatchFault(BaseModel):
    order_id: str
    attempts: int
    kind: str
    failed_at: float
    parked: bool
    next_attempt: float | None


class LostContact(BaseModel):
    order_id: str
    rider_id: str
    last_ping: float
    status: str
    action: str


class Incidents(BaseModel):
    dispatch: list[DispatchFault]
    stale_riders: list[LostContact]


class ServiceStatus(BaseModel):
    recent_offers_ms: list[float]
    parked_jobs: int
    retrying_jobs: int
    queued_jobs: int
    status: str
    alerts: list[str]
    uptime_seconds: int
    sample_count: int
    response_p95_ms: float | None
    server_errors: int
    worker_lag_ms: int
    oldest_due_ms: int
    road_coverage: str
    checkpoint_enabled: bool
    checkpoint_state: Literal["disabled", "pending", "saved", "verified", "error"]


class Checkpoint(BaseModel):
    revision: int
    sqlite_bytes: int
    stored_bytes: int
    verified: bool


class Diagnostics(BaseModel):
    summary: ServiceStatus
    rate_limited_total: int
    server_errors_total: int
    route_p95_ms: dict[str, float]
    first_offer_p95_ms: float | None
    checkpoint_time: float | None
    checkpoint_failures: int
    last_verified_at: float | None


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
    diagnostics: Diagnostics


class RaceStart(BaseModel):
    order_id: str
    rider_id: str
    token: str
    same_order: bool
    unpaid_status: int
    invalid_signature_status: int
    replay_status: int


class RaceResult(BaseModel):
    order_id: str
    assignments: int
    accepted_offers: int
    payments: int
    claimed: bool
    queued: bool
