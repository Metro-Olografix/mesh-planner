import asyncio
import json


class SSEManager:
    """Broadcast server-sent events to connected clients."""

    def __init__(self) -> None:
        self._subscribers: dict[asyncio.Queue, str | None] = {}

    def connect(self, user_sub: str | None = None) -> asyncio.Queue:
        """Register a client. user_sub is None for unauthenticated clients."""
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers[q] = user_sub or None  # '' is never a valid subject
        return q

    def disconnect(self, q: asyncio.Queue) -> None:
        self._subscribers.pop(q, None)

    async def broadcast(
        self,
        event_type: str,
        data: dict,
        visible_to: str | None = None,
        exclude: str | None = None,
    ) -> None:
        """Send an event to everyone, or only to visible_to when it is set.

        Clients of the user given in exclude never receive it.
        """
        payload = json.dumps({"type": event_type, "data": data})
        for q, user_sub in list(self._subscribers.items()):
            if exclude is not None and user_sub == exclude:
                continue
            if visible_to is None or user_sub == visible_to:
                await q.put(payload)


sse_manager = SSEManager()
