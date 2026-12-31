"""Shared pytest fixtures for agy-gemini-notebook-plugin."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from agy_gemini_notebook.config import clear_adc_token_cache, clear_gcloud_token_cache


@pytest.fixture(autouse=True)
def _reset_token_caches() -> Iterator[None]:
    """Ensure in-memory OAuth token caches never leak between tests."""
    clear_adc_token_cache()
    clear_gcloud_token_cache()
    yield
    clear_adc_token_cache()
    clear_gcloud_token_cache()
