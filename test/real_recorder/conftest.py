"""Fixtures for tests that run against a real recorder database."""

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Enable custom integrations, setting up the recorder before ``hass``.

    The recorder fixtures must be set up before the ``hass`` fixture, which the
    shared autouse fixture would otherwise request first.
    """
    yield
