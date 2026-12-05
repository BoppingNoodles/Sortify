"""Pure ASGI request telemetry logging middleware.

Log line format from the implementation plan:
``[METHOD] /path - Client IP - Status Code - Elapsed Time (ms)``
"""

import logging
import time
from typing import Any

logger = logging.getLogger("sortify.api")


class TelemetryMiddleware:
    """Zero-stream-buffering ASGI middleware for HTTP request latency logging."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        client = scope.get("client")
        client_ip = client[0] if client else "unknown"
        method = scope.get("method", "GET")
        path = scope.get("path", "/")
        raw_query = scope.get("query_string") or b""
        if raw_query:
            path = f"{path}?{raw_query.decode('latin-1')}"

        status_code = 500

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            self._log(method, path, client_ip, status_code, _elapsed_ms(start))
            raise
        self._log(method, path, client_ip, status_code, _elapsed_ms(start))

    @staticmethod
    def _log(
        method: str, path: str, client_ip: str, status_code: int, elapsed_ms: float
    ) -> None:
        try:
            logger.info(
                "[%s] %s - %s - %s - %.1fms",
                method,
                path,
                client_ip,
                status_code,
                elapsed_ms,
            )
        except Exception:
            logger.exception("request log failed")


def _elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000
