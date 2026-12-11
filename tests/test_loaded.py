"""
Unit tests for freeing a model when its block ends.
"""

import pytest

from core.provider import UnloadFailed, loaded


class _Provider:
    """Answers each attempt to unload with the next scripted result."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def unload(self, model):
        self.calls.append(model)
        return self.results.pop(0) if self.results else True


def test_a_model_is_freed_once_when_the_block_ends():
    provider = _Provider()

    with loaded(provider, "m"):
        pass

    assert provider.calls == ["m"]


def test_an_unload_that_fails_once_is_tried_again():
    provider = _Provider(False, True)

    with loaded(provider, "m"):
        pass

    assert provider.calls == ["m", "m"]


def test_a_model_that_stays_in_memory_is_an_error_of_the_run():
    provider = _Provider(False, False)

    with pytest.raises(UnloadFailed, match="'m'"):
        with loaded(provider, "m"):
            pass

    assert provider.calls == ["m", "m"]


def test_after_an_error_the_unload_is_one_try_and_the_error_stays():
    provider = _Provider(False)

    with pytest.raises(ValueError, match="boom"):
        with loaded(provider, "m"):
            raise ValueError("boom")

    assert provider.calls == ["m"]
