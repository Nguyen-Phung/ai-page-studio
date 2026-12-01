"""Shared test setup: the Streamlit app must never reach the network while tests drive it."""
import pytest


@pytest.fixture(autouse=True)
def no_startup_collection(monkeypatch):
    monkeypatch.setenv("AUTOMATIONFACE_NO_AUTO_COLLECT", "1")
