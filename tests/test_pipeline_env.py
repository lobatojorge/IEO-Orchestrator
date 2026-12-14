"""Resolución del alcance del pipeline (IEO_PIPELINE_RADIAL)."""

from __future__ import annotations

import pytest

from ieo.pipelines.env import (
    PIPELINE_RADIAL_ENV,
    resolve_pipeline_scope,
)


@pytest.fixture
def clear_pipeline_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PIPELINE_RADIAL_ENV, raising=False)


def test_resolve_default_all(clear_pipeline_env: None) -> None:
    scope, warns, err = resolve_pipeline_scope()
    assert scope is None
    assert err is None
    assert isinstance(warns, list)


def test_resolve_pipeline_radial_gijon(clear_pipeline_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PIPELINE_RADIAL_ENV, "gijon")
    scope, _warns, err = resolve_pipeline_scope()
    assert scope == "gijon"
    assert err is None


def test_resolve_invalid_radial(clear_pipeline_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PIPELINE_RADIAL_ENV, "marsella")
    scope, _warns, err = resolve_pipeline_scope()
    assert scope is None
    assert err is not None
    assert "marsella" in err
