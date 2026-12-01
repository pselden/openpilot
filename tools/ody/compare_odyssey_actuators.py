"""Compare the nrdr and Odyssey actuator commands with identical offline inputs.

Pass a recorded Odyssey rlog.zst. With no route, exercise fixed maneuver inputs.
No CAN transport is opened. Only locally returned ACC_CONTROL bytes are decoded.
"""

import argparse
import csv
from pathlib import Path
import sys
import tempfile

import capnp
import zstandard

from opendbc.can import CANParser
from opendbc.car import Bus, gen_empty_fingerprint, structs
from opendbc.car.can_definitions import CanData
from opendbc.car.honda.interface import CarInterface
from opendbc.car.honda.values import CAR, DBC
from opendbc.sunnypilot.car.interfaces import setup_interfaces
from openpilot.cereal import log
from openpilot.common.params import Params
from openpilot.nrdr.params.longitudinal_controller import LongitudinalController
from openpilot.nrdr.ui.honda_pcm import store_controller_choice
from openpilot.selfdrive.car.helpers import convert_carControlSP
from openpilot.sunnypilot.selfdrive.car.opendbc_config import build_sunnypilot_car_config

FINGERPRINT = CAR.HONDA_ODYSSEY_5G_MMR
CONTROLLERS = (LongitudinalController.STANDARD, LongitudinalController.MVL, LongitudinalController.BOSCH_RADAR)


def build(params, fingerprint, firmware, candidate):
  config = build_sunnypilot_car_config(params, start_worker=False)
  cp = CarInterface.get_params(FINGERPRINT, fingerprint, firmware, True, False, False, config)
  sp = CarInterface.get_params_sp(cp, cp.carFingerprint, fingerprint, firmware, True, False, False)
  setup_interfaces(CarInterface, cp, sp, config)
  interface = CarInterface(cp, sp, config)
  interface.update([])
  assert cp.openpilotLongitudinalControl
  assert cp.radarUnavailable != params.get_bool("HondaBoschARadar")
  assert interface.CC.mvl_longitudinal and interface.CC.odyssey_longitudinal is not None
  if not candidate:
    interface.CC.odyssey_longitudinal = None
  decoder = CANParser(DBC[FINGERPRINT][Bus.pt], [("ACC_CONTROL", 50)], interface.CC.CAN.pt)
  return interface, decoder


def decode(controller, decoder, control, control_sp, timestamp):
  _, frames = controller.apply(control, control_sp, timestamp)
  if not any(frame[0] == 479 for frame in frames):
    return None
  decoder.update([(timestamp, frames)])
  values = decoder.vl["ACC_CONTROL"]
  gas = int(values["GAS_COMMAND"])
  accel = round(values["ACCEL_COMMAND"], 2)
  brake = bool(values["BRAKE_REQUEST"])
  assert (gas == -30000 or 0 <= gas <= 2000) and -3.5 <= accel <= 2.0
  assert not (brake and gas != -30000), (timestamp, gas, brake)
  assert control.longActive or (gas, accel, brake) == (-30000, 0.0, False)
  return {"gas": gas, "accel": accel, "brake": brake, "hold": bool(values["STANDSTILL"])}


def compare(pairs, control, control_sp, timestamp, start, scenario):
  first, second = [decode(*pair, control, control_sp, timestamp) for pair in pairs]
  assert (first is None) == (second is None)
  if first is None:
    return None
  state = pairs[1][0].CS
  return {"t": (timestamp - start) / 1e9, "scenario": scenario, "request": control.actuators.accel,
          "speed": state.out.vEgo, "active": control.longActive, "gear": state.odyssey_target_gear,
          "feedback_fresh": 0 <= timestamp - state.odyssey_computer_braking_ts_nanos < 60_000_000,
          **{f"nrdr_{key}": value for key, value in first.items()},
          **{f"ody_{key}": value for key, value in second.items()}}


def route_rows(path, params):
  with zstandard.open(path, "rb") as stream:
    events = list(log.Event.read_multiple_bytes(stream.read()))
  relevant = []
  fingerprint = gen_empty_fingerprint()
  for event in events:
    try:
      kind = event.which()
    except capnp.KjException:
      continue
    if kind in ("can", "carControl", "carControlSP", "carParams", "carState"):
      relevant.append((event.logMonoTime, kind, event))
    if kind == "can":
      for frame in event.can:
        if frame.src in fingerprint:
          fingerprint[frame.src][frame.address] = len(frame.dat)

  original = next(event.carParams for _, kind, event in relevant if kind == "carParams")
  assert original.carFingerprint == FINGERPRINT and original.openpilotLongitudinalControl
  pairs = [build(params, fingerprint, list(original.carFw), candidate) for candidate in (False, True)]
  start = min(timestamp for timestamp, _, _ in relevant)
  pending = []
  car_state = None
  control_sp = structs.CarControlSP()
  for timestamp, kind, event in sorted(relevant, key=lambda row: row[0]):
    if kind == "can":
      pending.append((timestamp, [CanData(frame.address, bytes(frame.dat), frame.src) for frame in event.can]))
    elif kind == "carState":
      car_state = event.carState
    elif kind == "carControlSP":
      control_sp = convert_carControlSP(event.carControlSP)
    elif kind == "carControl" and car_state is not None:
      for interface, _ in pairs:
        interface.update(pending)
        # Both controllers see the same recorded ego speed, acceleration, and driver inputs.
        interface.CS.out = car_state
      pending.clear()
      row = compare(pairs, event.carControl, control_sp, timestamp, start, path.stem)
      if row is not None:
        yield row


def maneuver_rows(params):
  samples = (
    ("flat acceleration", 16, 0.7, 0.4, 0.0, 4, False, True, "pid"),
    ("uphill acceleration", 16, 0.7, 0.4, 0.055, 4, False, True, "pid"),
    ("upshift", 17, 0.7, 0.25, 0.055, 5, False, True, "pid"),
    ("downhill coast", 23, -0.14, -0.10, -0.035, 5, False, True, "pid"),
    ("braking", 20, -0.65, -0.7, 0.0, 4, True, True, "pid"),
    ("brake feedback still active", 19, 0.4, -0.25, 0.0, 4, True, True, "pid"),
    ("brake feedback released", 19, 0.4, 0.0, 0.0, 4, False, True, "pid"),
    ("stop and go", 0.7, -0.2, -0.1, 0.0, 1, True, True, "stopping"),
    ("disengaged", 0.7, 0.5, -0.1, 0.0, 1, False, False, "off"),
  )
  pairs = [build(params, gen_empty_fingerprint(), [], enabled) for enabled in (False, True)]
  control_sp = structs.CarControlSP()
  for index, (label, speed, target, actual, pitch, gear, brake, active, state) in enumerate(samples):
    control = structs.CarControl.new_message(enabled=active, longActive=active, orientationNED=[0, pitch, 0])
    control.actuators.accel = target
    control.actuators.longControlState = state
    for tick in range(100):
      timestamp = (index * 100 + tick + 1) * 10_000_000
      for interface, _ in pairs:
        cs = interface.CS
        cs.out.vEgo, cs.out.aEgo, cs.out.canValid = speed, actual, True
        cs.out.cruiseState.available, cs.out.cruiseState.speed = True, 30.0
        cs.odyssey_car_gas, cs.odyssey_target_gear = 0.0, gear
        cs.odyssey_shift_activity = int(label == "upshift" and tick < 20)
        cs.odyssey_computer_braking, cs.odyssey_user_brake = brake, 0.0
        cs.odyssey_target_gear_ts_nanos = cs.odyssey_computer_braking_ts_nanos = cs.odyssey_engine_torque_ts_nanos = timestamp
      row = compare(pairs, control.as_reader(), control_sp, timestamp, 0, label)
      if row is None:
        continue
      if label == "brake feedback still active":
        assert row["ody_gas"] == -30000
      if label == "brake feedback released":
        assert row["ody_gas"] > 0
      if label == "stop and go":
        assert row["ody_brake"] and row["ody_hold"] and row["ody_gas"] == -30000
      yield row


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("rlog", type=Path, nargs="?")
  parser.add_argument("--radar-off", action="store_true", help="Replay MVL with Bosch-A radar disabled")
  args = parser.parse_args()
  # Replay scripts should never change the user's saved controller or learned state.
  with tempfile.TemporaryDirectory(prefix="ody-nrdr-actuators-") as param_root:
    params = Params(param_root)
    params.put_bool("IsOffroad", True, block=True)
    initial = LongitudinalController.STANDARD if args.radar_off else LongitudinalController.BOSCH_RADAR
    assert store_controller_choice(params, initial, CONTROLLERS)
    assert store_controller_choice(params, LongitudinalController.MVL, CONTROLLERS)
    assert params.get_bool("HondaBoschARadar") != args.radar_off
    rows = list(route_rows(args.rlog, params) if args.rlog else maneuver_rows(params))
  if not rows:
    raise SystemExit("No ACC_CONTROL frames produced")
  writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]))
  writer.writeheader()
  writer.writerows(rows)


if __name__ == "__main__":
  main()
