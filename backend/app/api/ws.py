import asyncio
import time
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.auth import authenticate
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.rbac import require_member
from app.db.session import session_scope
from app.services.realtime.hub import Connection, hub

router = APIRouter()
AUTH_TIMEOUT_SECONDS = 10
UNAUTHENTICATED, FORBIDDEN = 4401, 4403


@router.websocket("/ws/workspaces/{workspace_id}")
async def workspace_events(websocket: WebSocket, workspace_id: uuid.UUID) -> None:
    """The first client message must be {"type": "auth", "token" | "dev_user": "..."}: a token in the URL
    would end up in access logs."""
    origin = websocket.headers.get("origin")
    if origin and origin.rstrip("/") not in get_settings().cors_origins:
        await websocket.close(code=FORBIDDEN)
        return
    await websocket.accept()
    try:
        hello = await asyncio.wait_for(websocket.receive_json(), AUTH_TIMEOUT_SECONDS)
        if not isinstance(hello, dict) or hello.get("type") != "auth":
            raise ValueError("expected auth message")
        async with session_scope() as db:
            identity = await authenticate(db, dev_user=hello.get("dev_user"), bearer=hello.get("token"))
            await require_member(db, workspace_id, identity.user.id)
    except WebSocketDisconnect:
        return
    except AppError as exc:
        await websocket.close(code=FORBIDDEN if exc.status == 403 else UNAUTHENTICATED, reason=exc.code)
        return
    except (TimeoutError, ValueError, KeyError, AttributeError):
        await websocket.close(code=UNAUTHENTICATED, reason="AUTH_REQUIRED")
        return

    connection = Connection(websocket, identity.user.id)
    await hub.join(workspace_id, connection)
    try:
        # Checked again after joining: a removal between the first check and the join would be missed.
        async with session_scope() as db:
            await require_member(db, workspace_id, identity.user.id)
        await websocket.send_json({"type": "ready", "data": {"online": hub.online_users(workspace_id)}})
        while True:
            # The socket lives no longer than the session token. Clerk tokens last a minute, so the client
            # sends a new auth message before then instead of reconnecting.
            remaining = None if identity.expires_at is None else max(0.0, identity.expires_at - time.time())
            renewal = await asyncio.wait_for(websocket.receive_json(), remaining)
            if not isinstance(renewal, dict) or renewal.get("type") != "auth":
                continue
            async with session_scope() as db:
                renewed = await authenticate(
                    db, dev_user=renewal.get("dev_user"), bearer=renewal.get("token")
                )
            if renewed.user.id != identity.user.id:
                raise AppError(403, "FORBIDDEN", "This connection belongs to someone else")
            identity = renewed
    except (WebSocketDisconnect, RuntimeError):
        pass
    except (ValueError, KeyError):
        await websocket.close(code=UNAUTHENTICATED, reason="BAD_MESSAGE")
    except TimeoutError:
        await websocket.close(code=UNAUTHENTICATED, reason="TOKEN_EXPIRED")
    except AppError as exc:
        await websocket.close(code=FORBIDDEN if exc.status == 403 else UNAUTHENTICATED, reason=exc.code)
    finally:
        await hub.leave(workspace_id, connection)
