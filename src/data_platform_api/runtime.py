"""Portable single-worker container entry point and local liveness probe."""

from __future__ import annotations

import argparse
import os
import re
from collections.abc import Mapping, Sequence
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import uvicorn

DEFAULT_PORT = 8080


def runtime_port(environ: Mapping[str, str]) -> int:
    """Validate the platform-provided PORT before opening a listener."""
    raw = environ.get("PORT", str(DEFAULT_PORT))
    if re.fullmatch(r"[0-9]{1,5}", raw) is None:
        raise ValueError("PORT must be an integer between 1 and 65535.")
    port = int(raw)
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be an integer between 1 and 65535.")
    return port


def healthcheck(port: int) -> int:
    """Probe only the local server, ignoring any environment HTTP proxy."""
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health/live", timeout=3) as response:
            return 0 if response.status == 200 and response.read(64) == b'{"status":"ok"}' else 1
    except (OSError, URLError):
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run one bounded ASGI worker or its independent liveness check."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args(argv)
    port = runtime_port(os.environ)
    if args.healthcheck:
        return healthcheck(port)

    # The container listens on all interfaces; Compose publishes only on loopback.
    # A hosted ingress must enforce TLS and authenticated access separately.
    uvicorn.run(
        "data_platform_api.app:create_app",
        factory=True,
        host="0.0.0.0",
        port=port,
        workers=1,
        limit_concurrency=8,
        backlog=32,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=15,
        proxy_headers=False,
        server_header=False,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
