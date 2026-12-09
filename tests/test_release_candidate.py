"""Pure tests for release metadata; no Docker, registry, or Poetry invocation."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "tools" / "release_candidate.py"
SPEC = importlib.util.spec_from_file_location("release_candidate", PATH)
assert SPEC is not None and SPEC.loader is not None
release = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = release
SPEC.loader.exec_module(release)

DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
DOCKERFILE = "FROM python:3.13-slim AS builder\nFROM python:3.13-slim AS runtime\n"


def test_pin_both_stages() -> None:
    pinned = release.pin_base_images(DOCKERFILE, DIGEST)
    assert pinned.count(f"docker.io/library/python:3.13-slim@{DIGEST}") == 2
    assert release.pin_base_images(pinned, DIGEST) == pinned
    assert pinned.count("FROM ") == 2


def test_repin_explicit_digest() -> None:
    pinned = release.pin_base_images(DOCKERFILE, DIGEST)
    assert release.pin_base_images(pinned, OTHER).count(OTHER) == 2


@pytest.mark.parametrize("value", ["", "latest", "sha256:ABC", "sha256:" + "1" * 63])
def test_bad_digest(value: str) -> None:
    with pytest.raises(ValueError, match="digest"):
        release.pin_base_images(DOCKERFILE, value)


def test_unexpected_stages() -> None:
    with pytest.raises(ValueError, match="stages"):
        release.pin_base_images(DOCKERFILE + "FROM alpine AS extra\n", DIGEST)
    with pytest.raises(ValueError, match="stages"):
        release.pin_base_images("FROM python:3.13-slim AS runtime\n", DIGEST)


def test_manifest_descriptor() -> None:
    assert release.parse_manifest_digest('{"digest":"' + DIGEST + '"}') == DIGEST
    with pytest.raises(ValueError, match="digest"):
        release.parse_manifest_digest('{"digest":"latest"}')
    with pytest.raises(ValueError, match="digest"):
        release.parse_manifest_digest("[]")
