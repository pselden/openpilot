import pytest

from opendbc.car import structs
from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.accel_boost import AccelBoost


def _messages(plan_speed, personality="standard"):
  return {
    "carState": structs.CarState(vEgo=25.0),
    "selfdriveState": log.SelfdriveState.new_message(personality=personality),
    "modelV2": log.ModelDataV2.new_message(position={"x": [plan_speed * 10.0], "t": [10.0]}),
  }


@pytest.mark.parametrize(("plan_speed", "personality", "curve_offset", "expected"), [
  (24.0, "standard", 0.0, 1.0),
  (28.0, "relaxed", 0.0, 1.0),
  (28.0, "standard", -0.1, 1.0),
  (28.0, "standard", 0.0, 1.25),
  (28.0, "aggressive", 0.0, 1.5),
])
def test_boost_follows_model_and_personality(plan_speed, personality, curve_offset, expected):
  boost = AccelBoost()
  sm = _messages(plan_speed, personality)
  for _ in range(300):
    acceleration = boost.update(sm, 1.0, curve_offset)
  assert acceleration == pytest.approx(expected, abs=1e-5)
