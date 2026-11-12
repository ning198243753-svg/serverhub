
from pydantic import BaseModel, Field

from app.schemas.common import LocalDatetime


class ProxyNodeItem(BaseModel):
    id: int
    tag: str
    name: str
    scheme: str
    host: str
    port: int
    exit_ip: str | None = None
    country: str | None = None
    latency_ms: int | None = None
    success_count: int = 0
    fail_count: int = 0
    healthy: bool = False
    last_checked_at: LocalDatetime | None = None
    last_error: str | None = None


class ProxyStatusResponse(BaseModel):
    enabled: bool
    required: bool
    refreshing: bool
    last_refresh_at: LocalDatetime | None = None
    last_error: str | None = None
    active_nodes: int = 0
    manager: dict = Field(default_factory=dict)


class ProxyRefreshResponse(BaseModel):
    started: bool
    message: str
    status: ProxyStatusResponse
