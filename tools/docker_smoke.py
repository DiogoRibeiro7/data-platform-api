"""Exercise the built container's local API without external network access."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


def main() -> int:
    """Start the packaged server and verify liveness and authentication boundaries."""
    if os.getuid() == 0:
        raise RuntimeError("The smoke test must run as a non-root user.")

    token = secrets.token_urlsafe(32)
    port = 8080
    base = f"http://127.0.0.1:{port}"
    opener = build_opener(ProxyHandler({}))
    env = {
        **os.environ,
        "PORT": str(port),
        "DPL_API_TOKEN": token,
        "DATA_PLATFORM_CACHE_DIR": "/data/cache",
    }

    def request(path: str, *, authenticated: bool = False) -> tuple[int, bytes]:
        headers = {"Authorization": f"Bearer {token}"} if authenticated else {}
        try:
            with opener.open(Request(base + path, headers=headers), timeout=3) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read()

    with subprocess.Popen(
        [sys.executable, "-m", "data_platform_api.runtime"], env=env
    ) as server:
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if server.poll() is not None:
                    raise RuntimeError("The packaged API exited during startup.")
                try:
                    status, payload = request("/health/live")
                    if status == 200 and json.loads(payload) == {"status": "ok"}:
                        break
                except (URLError, OSError):
                    pass
                time.sleep(0.5)
            else:
                raise RuntimeError("The packaged API did not become healthy.")

            status, _ = request("/v1/datasets")
            if status != 401:
                raise RuntimeError(f"Unauthenticated catalogue request returned {status}.")

            status, payload = request("/v1/datasets", authenticated=True)
            if status != 200:
                raise RuntimeError(f"Authenticated catalogue request returned {status}.")
            if json.loads(payload).get("nodes") != []:
                raise RuntimeError("The empty-cache catalogue response was unexpected.")

            graph_request = Request(
                base + "/graphql",
                data=b'{"query":"{ datasets { nodes { datasetId } } }"}',
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with opener.open(graph_request, timeout=5) as response:
                result = json.load(response)
            if result != {"data": {"datasets": {"nodes": []}}}:
                raise RuntimeError("The empty-cache GraphQL response was unexpected.")

            print("Container smoke test passed: non-root, liveness, REST, GraphQL and auth.")
            return 0
        finally:
            server.terminate()
            try:
                server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    raise SystemExit(main())
