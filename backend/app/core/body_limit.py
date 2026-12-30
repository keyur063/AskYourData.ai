"""
Bounded request-body ASGI middleware (P0-5).

Enforces strict maximum request-body limits BEFORE FastAPI/Starlette multipart
or JSON body parsing runs — covering BOTH:
  1. Requests with a `Content-Length` header (fast-fail before reading body).
  2. Requests without `Content-Length` (e.g. chunked transfer encoding) or with
     a misreported `Content-Length`, by counting actual streamed bytes through
     a wrapped ASGI `receive` callable.

Upload routes (`POST /workspaces/{id}/files`) allow `MAX_FILE_SIZE_MB` plus
`UPLOAD_MULTIPART_OVERHEAD_BYTES` (default 5 MiB + 256 KiB). Other routes
enforce a bounded JSON/control-plane cap (1 MiB).
"""
from __future__ import annotations

import json
import re
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_UPLOAD_PATH_RE = re.compile(r"^/workspaces/[^/]+/files/?$")
_DEFAULT_NON_UPLOAD_MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB


class _RequestBodyTooLargeError(Exception):
    """Internal sentinel raised when streamed request bytes exceed the cap."""


def _max_body_bytes_for_request(method: str, path: str) -> int:
    if method.upper() == "POST" and _UPLOAD_PATH_RE.match(path):
        return (
            settings.max_file_size_mb * 1024 * 1024
            + settings.upload_multipart_overhead_bytes
        )
    return _DEFAULT_NON_UPLOAD_MAX_BODY_BYTES


async def _send_json_error(
    send: Send,
    *,
    status_code: int,
    detail: str,
) -> None:
    payload = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ],
        }
    )
    await send(
        {
            "type": "http.response.body",
            "body": payload,
            "more_body": False,
        }
    )


class RequestBodyLimitMiddleware:
    """Pure ASGI middleware that bounds request body size pre-parsing."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        if method in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        max_bytes = _max_body_bytes_for_request(method, path)
        is_upload = bool(method == "POST" and _UPLOAD_PATH_RE.match(path))

        # 1. Fast-fail on Content-Length header when present.
        headers = scope.get("headers") or []
        content_length_raw: bytes | None = None
        for key, value in headers:
            if key.lower() == b"content-length":
                content_length_raw = value
                break

        if content_length_raw is not None:
            try:
                declared_length = int(content_length_raw.decode("ascii").strip())
                if declared_length < 0:
                    raise ValueError("negative content-length")
            except (UnicodeDecodeError, ValueError):
                logger.warning("Rejected request with invalid Content-Length header path=%s", path)
                await _send_json_error(
                    send,
                    status_code=400,
                    detail="Invalid Content-Length header.",
                )
                return

            if declared_length > max_bytes:
                logger.warning(
                    "Rejected oversized request via Content-Length path=%s limit=%d",
                    path, max_bytes,
                )
                detail = (
                    f"Upload request body too large (maximum file size is "
                    f"{settings.max_file_size_mb} MB)."
                    if is_upload
                    else "Request body too large."
                )
                await _send_json_error(send, status_code=413, detail=detail)
                return

        # 2. Wrap receive() to enforce the exact same byte cap on streamed /
        #    chunked bodies (including requests without Content-Length).
        bytes_received = 0
        exceeded = False
        response_started = False

        async def bounded_receive() -> Message:
            nonlocal bytes_received, exceeded
            message = await receive()
            if message.get("type") == "http.request":
                body_chunk = message.get("body") or b""
                bytes_received += len(body_chunk)
                if bytes_received > max_bytes:
                    exceeded = True
                    raise _RequestBodyTooLargeError()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            # If the body limit was already exceeded, suppress any inner
            # framework 400/500 error (e.g. MultiPartParser catching the
            # receive exception) so our deterministic 413 response is sent.
            if exceeded:
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, bounded_receive, tracking_send)
        except _RequestBodyTooLargeError:
            exceeded = True

        if exceeded:
            logger.warning(
                "Rejected oversized streamed request path=%s limit=%d",
                path, max_bytes,
            )
            if not response_started:
                detail = (
                    f"Upload request body too large (maximum file size is "
                    f"{settings.max_file_size_mb} MB)."
                    if is_upload
                    else "Request body too large."
                )
                await _send_json_error(send, status_code=413, detail=detail)
            return
