"""Prepare and validate a locked API image locally; never publish or deploy it."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "docker.io/library/python:3.13-slim"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
FROM = re.compile(
    r"(?m)^(FROM )(?:(?:docker\.io/library/)?python:3\.13-slim)"
    r"(?:@(sha256:[0-9a-f]{64}))?( AS (?:builder|runtime))$"
)


def pin_base_images(dockerfile: str, digest: str) -> str:
    """Replace exactly the two expected base references with the same immutable digest."""
    if DIGEST.fullmatch(digest) is None:
        raise ValueError("Invalid image digest.")
    matches = list(FROM.finditer(dockerfile))
    if len(matches) != 2 or [match[3] for match in matches] != [" AS builder", " AS runtime"]:
        raise ValueError("Unexpected Dockerfile base stages.")
    if len(re.findall(r"(?im)^\s*FROM\s+", dockerfile)) != 2:
        raise ValueError("Unexpected additional Dockerfile stages.")
    return FROM.sub(lambda match: f"{match[1]}{BASE}@{digest}{match[3]}", dockerfile)


def parse_manifest_digest(payload: str) -> str:
    """Read the registry's manifest descriptor; never manufacture a digest."""
    document = json.loads(payload)
    digest = document.get("digest") if isinstance(document, dict) else None
    if not isinstance(digest, str) or DIGEST.fullmatch(digest) is None:
        raise ValueError("Registry returned no valid image digest.")
    return digest


def run(
    command: Sequence[str], root: Path, *, payload: bytes | None = None
) -> None:
    """Run one checked command; diagnostics are streamed to the invoking terminal."""
    print(f"==> {' '.join(command)}", flush=True)
    subprocess.run(list(command), cwd=root, input=payload, check=True)


def capture(command: Sequence[str], root: Path) -> str:
    """Read bounded command metadata, not arbitrary credential values."""
    return subprocess.check_output(list(command), cwd=root, text=True, timeout=120).strip()


def prepare(root: Path) -> None:
    """Generate the lock and pin the image, then execute quality and container checks."""
    if capture(["git", "status", "--porcelain"], root):
        raise ValueError("Start from a clean, trusted API checkout.")
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    matches = list(FROM.finditer(original))
    existing = {match[2] for match in matches}
    if len(existing) == 1 and None not in existing:
        digest = next(iter(existing))
        if digest is None:
            raise ValueError("Missing image digest.")
    else:
        if existing != {None}:
            raise ValueError("Inconsistent Docker base pins.")
        manifest = capture(
            ["docker", "buildx", "imagetools", "inspect", BASE, "--format", "{{json .Manifest}}"],
            root,
        )
        digest = parse_manifest_digest(manifest)
    pinned = pin_base_images(original, digest)
    dockerfile.write_text(pinned, encoding="utf-8", newline="\n")

    # Preserve an existing reviewed lock; generate one only when it is absent.
    lock = root / "poetry.lock"
    if not lock.is_file():
        run(["poetry", "lock", "--no-interaction"], root)
    run(["poetry", "check", "--lock"], root)
    lock_hash = hashlib.sha256(lock.read_bytes()).hexdigest()
    run(["poetry", "sync", "--all-extras", "--no-interaction"], root)
    run(["poetry", "run", "ruff", "check", "."], root)
    run(["poetry", "run", "mypy", "src", "tests"], root)
    run(["poetry", "run", "pytest", "-q"], root)
    run(["poetry", "build", "--no-interaction"], root)

    # Build exactly the locked source. Use a unique local tag and never push it.
    image = f"data-platform-api:release-candidate-{uuid.uuid4().hex[:12]}"
    try:
        run(["docker", "build", "--tag", image, "."], root)
        run(
            [
                "docker", "run", "--rm", "-i", "--network", "none", "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "--memory", "768m",
                "--cpus", "1", "--pids-limit", "128", "--entrypoint", "python", image, "-",
            ],
            root,
            payload=(root / "tools" / "docker_smoke.py").read_bytes(),
        )
    finally:
        subprocess.run(["docker", "image", "rm", image], cwd=root, check=False)

    if hashlib.sha256(lock.read_bytes()).hexdigest() != lock_hash:
        raise ValueError("The reviewed lock changed during validation.")
    if dockerfile.read_text(encoding="utf-8") != pinned:
        raise ValueError("The Dockerfile changed during validation.")
    print("Release candidate validated. Review and commit only poetry.lock and Dockerfile.")
    print(f"Base image: {BASE}@{digest}")
    print(f"Lock SHA-256: {lock_hash}")


def main() -> int:
    """Run the local release candidate workflow with a nonzero exit on failure."""
    try:
        prepare(ROOT)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Release validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
