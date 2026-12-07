import asyncio
import json
import logging
import os
from typing import Annotated, Any

logger = logging.getLogger('notifications_app')

from fastapi import FastAPI, HTTPException, Path, Request
from pydantic import BaseModel


class Notification(BaseModel):
    """Encapsulates default push notification data."""

    event: dict[str, Any]
    #: The task the payload names, which the notification is stored under.
    task_id: str | None = None
    token: str | None = None
    headers: dict[str, str] = {}
    #: What the payload is: the name of its one member for A2A 1.x, such as
    #: `statusUpdate`, or its `kind` for A2A 0.3, such as `status-update`.
    kind: str | None = None
    #: The task generation the payload carries, from A2A 1.1. `None` when it
    #: carries none, such as a message, an A2A 1.0 payload or an A2A 0.3 one.
    generation: int | None = None


#: Where a payload of each kind names its task. An A2A 1.x payload is a
#: StreamResponse: one member, named for the kind. `messageUpdate` is the kind
#: A2A 1.1 added. A `message` is stored under the task it names; one that
#: names no task is refused, as any payload that names none is.
_TASK_ID_FIELD_V1 = {
    'task': 'id',
    'statusUpdate': 'taskId',
    'artifactUpdate': 'taskId',
    'messageUpdate': 'taskId',
    'message': 'taskId',
}


def _kind_v1(data: dict) -> str | None:
    """The kind of an A2A 1.x payload: the name of its one member."""
    for kind in _TASK_ID_FIELD_V1:
        if isinstance(data.get(kind), dict):
            return kind
    return None


def _extract_task_id_v1(data: dict) -> str | None:
    # Handles A2A 1.x payloads
    kind = _kind_v1(data)
    if kind is None:
        return None
    task_id = data[kind].get(_TASK_ID_FIELD_V1[kind])
    # Notifications are stored and read by the id as a string.
    return task_id if isinstance(task_id, str) else None


def _generation_v1(data: dict) -> int | None:
    """The task generation an A2A 1.x payload carries, if it carries one.

    A generation is a 64-bit integer, which JSON writes as a string. A value
    that is not one is recorded as no generation: the receiver only records
    it, and a delivery is not refused for it.
    """
    kind = _kind_v1(data)
    if kind is None:
        return None
    generation = data[kind].get('generation')
    if isinstance(generation, str):
        if not (generation.isascii() and generation.isdigit() and len(generation) <= 19):
            return None
        generation = int(generation)
    if isinstance(generation, int) and not isinstance(generation, bool):
        return generation if 0 <= generation < 2**63 else None
    return None


def _extract_task_id_v03(data: dict) -> str | None:
    # Handles v0.3 task messages
    if data.get('kind') == 'task' and 'id' in data:
        return data['id']
    if data.get('kind') in {'status-update', 'artifact-update'}:
        task_id = data.get('taskId')
        if isinstance(task_id, str) and task_id:
            return task_id
    return None


def create_notifications_app() -> FastAPI:
    """Creates a simple push notification ingesting HTTP+REST application."""
    app = FastAPI()

    log_level = os.environ.get('ITK_LOG_LEVEL', 'INFO').upper()
    logger.setLevel(log_level)
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    store_lock = asyncio.Lock()
    store: dict[str, list[Notification]] = {}

    @app.post('/notifications')
    async def add_notification(request: Request):
        """Endpoint for ingesting notifications from agents. It receives a JSON
        payload and stores it in-memory.
        """
        # Token is optional for SDK-agnostic server
        token = request.headers.get('x-a2a-notification-token')
        try:
            try:
                json_data = await request.json()
                logger.debug(
                    'Received notification payload: %s', json.dumps(json_data)
                )
            except Exception as e:
                raise HTTPException(
                    status_code=400, detail=f'Invalid JSON: {e}'
                )

            task_id = None
            event_to_store = json_data

            if not isinstance(json_data, dict):
                logger.error(
                    'Notification payload is not a dictionary: %s',
                    json.dumps(json_data),
                )
                raise HTTPException(
                    status_code=400,
                    detail='Notification payload must be a dictionary.',
                )

            task_id = _extract_task_id_v1(json_data)
            kind = _kind_v1(json_data)
            generation = _generation_v1(json_data)
            if not task_id:
                task_id = _extract_task_id_v03(json_data)
                kind = json_data.get('kind') if task_id else None
                generation = None

            if not task_id:
                logger.error(
                    'Failed to extract task_id from payload: %s',
                    json.dumps(json_data),
                )
                raise HTTPException(
                    status_code=400,
                    detail='Missing "task_id" in push notification.',
                )

        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

        async with store_lock:
            if task_id not in store:
                store[task_id] = []
            store[task_id].append(
                Notification(
                    event=event_to_store,
                    task_id=task_id,
                    token=token,
                    headers={k.lower(): v for k, v in request.headers.items()},
                    kind=kind,
                    generation=generation,
                )
            )
        return {
            'status': 'received',
        }

    @app.get('/notifications')
    async def list_all_notifications():
        """Helper endpoint for retrieving all ingested notifications."""
        result = []
        async with store_lock:
            for task_notifications in store.values():
                result.extend(task_notifications)
        return {'notifications': result}

    @app.get('/{task_id}/notifications')
    async def list_notifications_by_task(
        task_id: Annotated[
            str, Path(title='The ID of the task to list the notifications for.')
        ],
    ):
        """Helper endpoint for retrieving ingested notifications for a given task."""
        async with store_lock:
            notifications = store.get(task_id, [])
        return {'notifications': notifications}

    @app.get('/health')
    def health_check():
        """Helper endpoint for checking if the server is up."""
        return {'status': 'ok'}

    return app
