import pytest
from pydantic import ValidationError

from app.domain.chaos import ChaosControl, ChaosMode, ChaosSetting


def test_control_starts_off_and_changes_per_provider():
    control = ChaosControl(["groq", "other"])

    assert control.providers == ["groq", "other"]
    assert control.get("groq").mode is ChaosMode.OFF
    control.set("groq", ChaosSetting(mode=ChaosMode.DOWN))

    assert control.get("groq").mode is ChaosMode.DOWN
    assert control.get("other").mode is ChaosMode.OFF
    assert control.get("unknown").mode is ChaosMode.OFF
    assert control.snapshot()["groq"].mode is ChaosMode.DOWN

    control.reset()
    assert all(s.mode is ChaosMode.OFF for s in control.snapshot().values())


def test_unknown_provider_cannot_be_set():
    with pytest.raises(KeyError):
        ChaosControl(["groq"]).set("nope", ChaosSetting())


@pytest.mark.parametrize(
    "data", [{"failure_rate": 1.5}, {"latency_ms": -1}, {"mode": "explode"}, {"extra": 1}]
)
def test_setting_validation(data):
    with pytest.raises(ValidationError):
        ChaosSetting.model_validate(data)


def test_applies_to_respects_mode_and_model_filter():
    assert ChaosSetting().applies_to("m") is False
    assert ChaosSetting(mode=ChaosMode.DOWN).applies_to("m") is True
    only_big = ChaosSetting(mode=ChaosMode.DOWN, models=["big"])
    assert only_big.applies_to("big") is True
    assert only_big.applies_to("small") is False
