import pytest

from opendbc.can import CANParser
from opendbc.car import Bus, structs
from opendbc.car.honda.odyssey import ODYSSEY_RESPONSE_DELAY_FRAMES, odyssey_brake_release
from opendbc.car.honda.tests.test_mvl_priority import build
from opendbc.car.honda.values import CAR, DBC


@pytest.mark.parametrize("actual,braking,settled,expected", [
  (-0.32, False, True, True),
  (-0.32, True, True, False),
  (-0.12, False, True, False),
  (-0.32, False, False, False),
])
def test_brake_to_coast_handoff(actual, braking, settled, expected):
  assert odyssey_brake_release(1_000_000_000, -0.35, actual, braking, 990_000_000, 0.0, 9, True,
                               passive_accel=-0.25, coast_from_brake=settled) is expected


@pytest.mark.parametrize("passive,reported_gas,should_coast", [
  (-0.38, 0.0, True),
  (-0.80, 0.0, False),
  (-0.38, 1.0, False),
])
def test_settled_zero_gas_yields_to_closer_coast(passive, reported_gas, should_coast):
  car = CAR.HONDA_ODYSSEY_5G_MMR
  ci, _, _ = build(car, mvl=True)
  cs = ci.CS
  cs.out.vEgo = 24.0
  cs.odyssey_target_gear, cs.odyssey_shift_activity = 7, 119
  cs.odyssey_computer_braking, cs.odyssey_user_brake = False, 0.0
  decoder = CANParser(DBC[car][Bus.pt], [("ACC_CONTROL", 50)], ci.CC.CAN.pt)
  control_sp = structs.CarControlSP()
  now = 1_000_000_000

  def drive(frames, accel, actual, gas_feedback, active):
    nonlocal now
    control = structs.CarControl.new_message(enabled=active, longActive=active, orientationNED=[0, 0.02, 0])
    control.actuators.accel = accel
    control.actuators.longControlState = "pid"
    cs.out.aEgo, cs.odyssey_car_gas = actual, gas_feedback
    messages = []
    for _ in range(frames):
      now += 10_000_000
      cs.odyssey_target_gear_ts_nanos = cs.odyssey_computer_braking_ts_nanos = cs.odyssey_engine_torque_ts_nanos = now
      _, frames_out = ci.apply(control.as_reader(), control_sp, now)
      if any(address == 0x1DF for address, _, _ in frames_out):
        decoder.update([(now, frames_out)])
        values = decoder.vl["ACC_CONTROL"]
        messages.append((values["GAS_COMMAND"], values["BRAKE_REQUEST"], values["ACCEL_COMMAND"]))
    return messages

  drive(80, 0.0, passive, 0.0, False)  # Learn passive response.
  drive(2, 0.10, 0.0, 0.0, True)  # Enter the gas domain before lowering the request.
  commands = drive(70, -0.32, -0.18, reported_gas, True)
  first_settled = ODYSSEY_RESPONSE_DELAY_FRAMES + 2
  assert all(gas == 0 for gas, _, _ in commands[:first_settled])
  assert all(not brake and accel == pytest.approx(-0.32) for _, brake, accel in commands)
  assert commands[first_settled][0] == (-30000 if should_coast else 0)
  assert commands[-1][0] == (-30000 if should_coast else 0)
