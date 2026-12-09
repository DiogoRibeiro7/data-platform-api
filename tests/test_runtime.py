"""Validate runtime configuration without starting a network listener."""

from __future__ import annotations

import pytest

from data_platform_api.runtime import DEFAULT_PORT, runtime_port


def test_default_and_platform_port() -> None:
    assert runtime_port({}) == DEFAULT_PORT
    assert runtime_port({"PORT": "9123"}) == 9123
    assert runtime_port({"PORT": "65535"}) == 65535


@pytest.mark.parametrize("value", ["", "0", "65536", "-1", "abc", " 8000", "123456"])
def test_invalid_port(value: str) -> None:
    with pytest.raises(ValueError, match="PORT"):
        runtime_port({"PORT": value})
