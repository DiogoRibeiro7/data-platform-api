"""Canonical archive configuration refuses implicit access and broad credentials."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from data_platform_api.app import create_app
from data_platform_api.canonical import MAX_PINS, CanonicalArchive, _pins, _r2_location

PIN = {"dataset_id": "example.observations", "version": "a" * 64}


@pytest.mark.parametrize(
    "value",
    [
        "",
        "[]",
        "{}",
        "[null]",
        json.dumps([{**PIN, "version": "latest"}]),
        json.dumps([{**PIN, "dataset_id": "../example"}]),
        json.dumps([{**PIN, "provider": "unapproved"}]),
        json.dumps([PIN, PIN]),
        json.dumps([{"dataset_id": f"example.table{i}", "version": "a" * 64}
                    for i in range(MAX_PINS + 1)]),
    ],
)
def test_invalid_pins(value: str) -> None:
    with pytest.raises(ValueError, match="DPL_API_PINS"):
        _pins(value)


def test_publisher_pair_is_not_accepted() -> None:
    with pytest.raises(ValueError, match="reader role"):
        _r2_location({
            "DPL_CURATED_BUCKET": "example-bucket",
            "R2_ACCOUNT_ID": "1" * 32,
            "DPL_CURATED_ACCESS_KEY_ID": "2" * 32,
            "DPL_CURATED_SECRET_ACCESS_KEY": "3" * 64,
        })


def test_r2_configuration_allowlists_reader_settings() -> None:
    settings = {
        "DPL_CURATED_BUCKET": "example-bucket",
        "R2_ACCOUNT_ID": "1" * 32,
        "DPL_CURATED_READ_ACCESS_KEY_ID": "2" * 32,
        "DPL_CURATED_READ_SECRET_ACCESS_KEY": "3" * 64,
    }
    location = _r2_location({
        **settings,
        "DPL_CURATED_SECRET_ACCESS_KEY": "ignored",
        "AWS_SECRET_ACCESS_KEY": "ignored",
    })
    assert location.kind == "r2"
    assert location.settings == settings


def test_bad_r2_endpoint() -> None:
    with pytest.raises(ValueError, match="DPL_CURATED_ENDPOINT"):
        _r2_location({
            "DPL_CURATED_BUCKET": "example-bucket",
            "DPL_CURATED_ENDPOINT": "http://example.invalid",
            "DPL_CURATED_READ_ACCESS_KEY_ID": "2" * 32,
            "DPL_CURATED_READ_SECRET_ACCESS_KEY": "3" * 64,
        })


def test_overlapping_cache_and_archive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="separate directories"):
        CanonicalArchive.from_env({
            "DPL_API_PINS": json.dumps([PIN]),
            "DPL_API_ARCHIVE": "local",
            "DPL_API_LOCAL_ARCHIVE": str(tmp_path),
            "DATA_PLATFORM_CACHE_DIR": str(tmp_path / "cache"),
        })


def test_unknown_mode_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DPL_API_MODE", "preferred")
    with pytest.raises(ValueError, match="DPL_API_MODE"):
        create_app(token="a" * 40)


def test_canonical_requires_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DPL_API_MODE", "canonical")
    monkeypatch.delenv("DPL_API_PINS", raising=False)
    with pytest.raises(ValueError, match="DPL_API_PINS"):
        create_app(token="a" * 40)
