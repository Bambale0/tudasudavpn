"""Webhook delivery is a hint; authoritative state is fetched from YooKassa."""

from uuid import UUID

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel

from tudasudavpn.payments import Billing, PaymentError, billing_from_env


class NotificationObject(BaseModel):
    id: UUID


class Notification(BaseModel):
    type: str
    event: str
    object: NotificationObject


def create_app(billing: Billing) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/v1/webhooks/yookassa", response_class=Response)
    def notify(payload: Notification) -> Response:
        if payload.type != "notification":
            raise HTTPException(400, "Invalid notification")
        if payload.event not in {"payment.succeeded", "payment.canceled",
                                 "payment.waiting_for_capture", "refund.succeeded"}:
            return Response(status_code=200)
        try:
            if payload.event == "refund.succeeded":
                billing.verify_refund_notification(payload.object.id)
            else:
                billing.verify_notification(payload.object.id)
        except PaymentError:
            raise HTTPException(503, "Payment verification unavailable") from None
        return Response(status_code=200)

    return app


def app_factory() -> FastAPI:
    return create_app(billing_from_env())
