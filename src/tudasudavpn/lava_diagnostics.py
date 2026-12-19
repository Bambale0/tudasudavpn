"""Log only local order references and controlled payment diagnostics."""

import logging
from uuid import UUID

import httpx

log = logging.getLogger(__name__)


def event(order_id: UUID | None, stage: str, reason: str, *, warning: bool = False,
          http_status: int | None = None) -> None:
    log.log(
        logging.WARNING if warning else logging.INFO,
        "lava_payment order_id=%s stage=%s reason=%s http_status=%s",
        order_id if isinstance(order_id, UUID) else "-", stage, reason,
        http_status if type(http_status) is int and 100 <= http_status <= 599 else "-",
    )


def upstream_failure(order_id: UUID | None, stage: str, error: Exception,
                     *, validation_reason: str = "invalid_response") -> None:
    if isinstance(error, httpx.HTTPStatusError):
        event(order_id, stage, "http_rejected", warning=True,
              http_status=error.response.status_code)
    elif isinstance(error, httpx.TimeoutException):
        event(order_id, stage, "timeout", warning=True)
    elif isinstance(error, httpx.HTTPError):
        event(order_id, stage, "transport_error", warning=True)
    else:
        event(order_id, stage, validation_reason, warning=True)
