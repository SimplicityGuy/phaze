"""The mocked-Essentia fixture must preserve real-classifier release timing."""

from __future__ import annotations

from unittest.mock import MagicMock
import weakref

import pytest

from phaze.services import analysis as analysis_mod


def test_real_classifier_is_released_before_production_collection(monkeypatch: pytest.MonkeyPatch) -> None:
    class Classifier:
        pass

    key = "fixture-lifetime-probe"
    analysis_mod._classifier_cache[key] = Classifier()
    reference = weakref.ref(analysis_mod._classifier_cache[key])
    released_at_collection: list[bool] = []
    monkeypatch.setattr(analysis_mod.gc, "collect", lambda: released_at_collection.append(reference() is None))

    analysis_mod._release_classifier(key)

    assert key not in analysis_mod._classifier_cache
    assert reference() is None
    assert released_at_collection == [True]


@pytest.mark.parametrize(("mocked_essentia", "mocked_classifier"), [(False, False), (False, True), (True, False), (True, True)])
def test_collection_is_omitted_only_for_a_mock_under_mocked_essentia(
    monkeypatch: pytest.MonkeyPatch, mocked_essentia: bool, mocked_classifier: bool
) -> None:
    key = "fixture-cleanup-route-probe"
    if mocked_essentia:
        monkeypatch.setattr(analysis_mod, "es", MagicMock())
    analysis_mod._classifier_cache[key] = MagicMock() if mocked_classifier else object()
    collect = MagicMock()
    monkeypatch.setattr(analysis_mod.gc, "collect", collect)

    analysis_mod._release_classifier(key)

    assert key not in analysis_mod._classifier_cache
    assert collect.call_count == (0 if mocked_essentia and mocked_classifier else 1)
