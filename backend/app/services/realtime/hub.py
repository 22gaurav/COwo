"""In-memory WebSocket hub scoped by workspace.

Single process by design. To scale out, keep this interface and fan `broadcast` out through Postgres
LISTEN/NOTIFY or Redis. Events carry ids and small facts only, never message content.
"""

import asyncio
import contextlib
import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from fastapi import WebSocket

from app.models import Branch

logger = logging.getLogger(__name__)
SEND_TIMEOUT_SECONDS = 5


class Connection:
    def __init__(self, websocket: WebSocket, user_id: uuid.UUID):
        self.websocket = websocket
        self.user_id = user_id


class RealtimeHub:
    def __init__(self) -> None:
        self._rooms: dict[uuid.UUID, set[Connection]] = defaultdict(set)

    async def join(self, workspace_id: uuid.UUID, connection: Connection) -> None:
        self._rooms[workspace_id].add(connection)
        await self._send_presence(workspace_id)

    async def leave(self, workspace_id: uuid.UUID, connection: Connection) -> None:
        room = self._rooms.get(workspace_id)
        if room is None or connection not in room:
            return
        room.discard(connection)
        if not room:
            del self._rooms[workspace_id]
            return
        await self._send_presence(workspace_id)

    def online_users(self, workspace_id: uuid.UUID) -> list[str]:
        return sorted({str(c.user_id) for c in self._rooms.get(workspace_id, ())})

    async def _send_presence(self, workspace_id: uuid.UUID) -> None:
        await self.broadcast(workspace_id, "presence", {"online": self.online_users(workspace_id)})

    async def broadcast(
        self,
        workspace_id: uuid.UUID,
        event: str,
        data: dict[str, Any],
        *,
        audience: Iterable[uuid.UUID] | None = None,
    ) -> None:
        """audience=None reaches every member online; otherwise only the listed users."""
        allowed = None if audience is None else set(audience)
        targets = [c for c in self._rooms.get(workspace_id, ()) if allowed is None or c.user_id in allowed]
        if targets:
            message = {"type": event, "data": data}
            await asyncio.gather(*(self._send(workspace_id, c, message) for c in targets))

    async def branch_event(self, branch: Branch, event: str, data: dict[str, Any] | None = None) -> None:
        """The only way to announce a branch: private branches reach their owner and nobody else."""
        await self.broadcast(
            branch.workspace_id,
            event,
            {"branch_id": str(branch.id), **(data or {})},
            audience={branch.owner_id} if branch.visibility == "private" else None,
        )

    async def _send(self, workspace_id: uuid.UUID, connection: Connection, message: dict[str, Any]) -> None:
        try:
            await asyncio.wait_for(connection.websocket.send_json(message), SEND_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.info("dropping websocket: %s", type(exc).__name__)
            if room := self._rooms.get(workspace_id):
                room.discard(connection)

    async def disconnect_user(self, workspace_id: uuid.UUID, user_id: uuid.UUID) -> None:
        for connection in [c for c in self._rooms.get(workspace_id, ()) if c.user_id == user_id]:
            with contextlib.suppress(Exception):
                await connection.websocket.close(code=4403, reason="Access revoked")
            await self.leave(workspace_id, connection)


hub = RealtimeHub()
