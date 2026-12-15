"""Node-scoped API. Deploy behind a TLS endpoint; no public administrative routes."""

import os
from typing import Annotated
from uuid import UUID

from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import create_engine

from tudasudavpn.control_store import ControlStore, RevisionConflict, Unauthorized
from tudasudavpn.node_metrics import NodeMetrics

bearer = HTTPBearer(auto_error=False)


class Ack(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


def token_of(auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
    if auth is None or len(auth.credentials) != 43 or not auth.credentials.isascii():
        raise HTTPException(401, "Unauthorized")
    return auth.credentials


def create_app(store: ControlStore) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/v1/nodes/{node_id}/desired", response_model=None)
    def desired(node_id: UUID, token: Annotated[str, Depends(token_of)]):
        try:
            snapshot = store.fetch(node_id, token)
        except Unauthorized:
            raise HTTPException(401, "Unauthorized") from None
        headers = {"Cache-Control": "no-store"}
        if snapshot is None:
            return Response(status_code=204, headers=headers)
        from fastapi.responses import JSONResponse

        return JSONResponse({
            "revision": snapshot.revision,
            "credentials": [
                {"key_id": str(c.key_id), "secret": str(c.secret), "expires_at": c.expires_at}
                for c in snapshot.credentials
            ],
        }, headers=headers)

    @app.post("/v1/nodes/{node_id}/ack", status_code=204, response_class=Response)
    def ack(node_id: UUID, body: Ack, token: Annotated[str, Depends(token_of)]) -> Response:
        try:
            store.acknowledge(node_id, token, body.revision)
        except Unauthorized:
            raise HTTPException(401, "Unauthorized") from None
        except RevisionConflict:
            raise HTTPException(409, "Unknown revision") from None
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.post("/v1/nodes/{node_id}/metrics", status_code=204, response_class=Response)
    def metrics(node_id: UUID, body: NodeMetrics, token: Annotated[str, Depends(token_of)]):
        try:
            store.record_metrics(node_id, token, body)
        except Unauthorized:
            raise HTTPException(401, "Unauthorized") from None
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return app


def app_factory() -> FastAPI:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True, hide_parameters=True)
    return create_app(ControlStore(engine, Fernet(os.environ["CONTROL_ENCRYPTION_KEY"])))
