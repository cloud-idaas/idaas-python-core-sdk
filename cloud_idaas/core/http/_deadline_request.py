"""Enforce a wall-clock budget on a single urllib3 request."""

import socket
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager, suppress
from contextvars import ContextVar, copy_context
from typing import Callable, Optional, TypeVar

import urllib3

T = TypeVar("T")
_cancel: ContextVar[Optional[threading.Event]] = ContextVar("idaas_request_cancellation", default=None)


@contextmanager
def cancel_requests_on(event: threading.Event) -> Iterator[None]:
    binding = _cancel.set(event)
    try:
        yield
    finally:
        _cancel.reset(binding)


def cancellation_event() -> Optional[threading.Event]:
    return _cancel.get()


def _wait(future: Future[T], deadline: Optional[float], cancelled: Optional[threading.Event]) -> T:
    while True:
        if cancelled is not None and cancelled.is_set():
            raise urllib3.exceptions.TimeoutError("Request cancelled")
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise urllib3.exceptions.TimeoutError("Request deadline exceeded")
        timeout = remaining
        if cancelled is not None:
            timeout = 0.05 if remaining is None else min(0.05, remaining)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            if future.done():
                return future.result()


def interruptible_send(send: Callable[[], T], seconds: Optional[float], cancelled: threading.Event) -> T:
    """Stop waiting for a caller-owned synchronous transport when the session closes."""
    deadline = None if seconds is None else time.monotonic() + seconds
    result: Future[T] = Future()
    context = copy_context()
    if cancelled.is_set():
        raise urllib3.exceptions.TimeoutError("Request cancelled")
    worker = threading.Thread(target=_complete, args=(result, lambda: context.run(send)), daemon=True)
    worker.start()
    return _wait(result, deadline, cancelled)


def _complete(result: Future[T], send: Callable[[], T]) -> None:
    try:
        result.set_result(send())
    except BaseException as exc:
        result.set_exception(exc)


def request_with_deadline(pool_options, seconds, method, url, *, manager_factory=None, **options):
    deadline = time.monotonic() + seconds
    cancelled = cancellation_event()
    lock = threading.Lock()
    result = Future()
    connection_socket = None

    def check():
        if cancelled is not None and cancelled.is_set():
            raise urllib3.exceptions.TimeoutError("Request cancelled")
        if time.monotonic() >= deadline:
            raise urllib3.exceptions.ReadTimeoutError(None, None, "Request deadline exceeded")

    def send():
        # A timed-out socket must never be returned to another caller's pool.
        manager = manager_factory() if manager_factory is not None else urllib3.PoolManager(**pool_options)
        with manager:
            pool = manager.connection_from_url(url)

            class DeadlineConnection(pool.ConnectionCls):
                def connect(self):
                    nonlocal connection_socket
                    check()
                    super().connect()
                    with lock:
                        try:
                            check()
                        except urllib3.exceptions.TimeoutError:
                            self.close()
                            raise
                        connection_socket = self.sock

            pool.ConnectionCls = DeadlineConnection
            with pool:
                response = manager.request(method, url, **options)
                check()
                return response

    # DNS resolution can block outside Python socket timeouts. Once it returns,
    # connect() checks the deadline before sending any application data.
    threading.Thread(target=_complete, args=(result, send), name="idaas-device-http", daemon=True).start()
    try:
        return _wait(result, deadline, cancelled)
    except urllib3.exceptions.TimeoutError:
        with lock:
            if connection_socket is not None:
                with suppress(OSError):
                    connection_socket.shutdown(socket.SHUT_RDWR)
        raise
