"""JobQueue: the seam for background work.

Payloads are plain strings, so a job can move to Arq, Celery or RQ unchanged: implement `enqueue` there and
call `run_job` from the worker process.
"""

import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from fastapi import BackgroundTasks

logger = logging.getLogger(__name__)
Handler = Callable[..., Awaitable[None]]
_handlers: dict[str, Handler] = {}


def job(name: str) -> Callable[[Handler], Handler]:
    def register(handler: Handler) -> Handler:
        _handlers[name] = handler
        return handler

    return register


async def run_job(name: str, payload: dict[str, str]) -> None:
    try:
        await _handlers[name](**payload)
    except Exception:
        logger.exception("job %s failed", name)


class JobQueue(ABC):
    @abstractmethod
    def enqueue(self, name: str, **payload: str) -> None:
        """Call after committing: the job may start at once and must be able to see your data."""


class InProcessJobQueue(JobQueue):
    """Runs jobs in this process, after the response has been sent."""

    def __init__(self, background: BackgroundTasks):
        self._background = background

    def enqueue(self, name: str, **payload: str) -> None:
        if name not in _handlers:
            raise ValueError(f"unknown job {name}")
        self._background.add_task(run_job, name, payload)


def get_job_queue(background: BackgroundTasks) -> JobQueue:
    return InProcessJobQueue(background)
