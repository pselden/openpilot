from collections import deque
from statistics import median

import capnp
import numpy as np
from capnp.lib.capnp import _DynamicEnum

from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import STOP_DISTANCE, get_T_FOLLOW

MIN_SPEED = 15.0  # m/s; this taper is for highway following
CUT_IN_HOLD = 6.5  # s; allow time for the new lead estimate to settle
RANGE_LOSS_THRESHOLD = 9.0  # m beyond the closure reported by the lead speed


class LeadBoostTaper:
  def __init__(self):
    self.track: deque[tuple[float, float, float, float]] = deque()
    self.previous: tuple[float, float, float, float] | None = None
    self.reset()

  def reset(self) -> None:
    self.track.clear()
    self.previous = None
    self.relative_travel = 0.0
    self.hold_until = 0.0
    self.opening = False
    self.restore = 0.0

  def update(self, time: float, lead: capnp._DynamicStructReader, ego_speed: float,
             personality: _DynamicEnum, active: bool) -> float:
    if not active or ego_speed < MIN_SPEED:
      self.reset()
      return 1.0
    if not lead.present:
      if self.previous is not None:
        # A disappearing lead can be the first frame of a track switch.
        self.reset()
        self.hold_until = time + CUT_IN_HOLD
      return float(time >= self.hold_until)

    extra_gap = (lead.dRel - STOP_DISTANCE) / ego_speed - get_T_FOLLOW(personality)
    base = float(min(np.interp(extra_gap, [0.25, 1.25], [0.0, 1.0]),
                     np.interp(lead.vRel, [-1.0, 0.5], [0.0, 1.0])))

    dt = DT_MDL
    if self.previous is not None:
      last_time, last_range, last_speed, last_y = self.previous
      dt = time - last_time
      if dt == 0.0:
        return 0.0 if time < self.hold_until else max(base, self.restore)
      if not 0.0 < dt <= 0.2 or abs(lead.yRel - last_y) > 0.65:
        self.reset()
        self.hold_until = time + CUT_IN_HOLD
        dt = DT_MDL
      else:
        self.relative_travel += (last_speed + lead.vRel) * dt / 2
        if lead.dRel < last_range + last_speed * dt - RANGE_LOSS_THRESHOLD:
          self.hold_until = time + CUT_IN_HOLD

    self.previous = (time, lead.dRel, lead.vRel, lead.yRel)
    residual = lead.dRel - self.relative_travel
    while self.track and time - self.track[0][0] > 1.05:
      self.track.popleft()
    if self.track and max(sample[1] for sample in self.track) - residual > RANGE_LOSS_THRESHOLD:
      self.hold_until = time + CUT_IN_HOLD
    if extra_gap < -0.35:
      self.hold_until = time + CUT_IN_HOLD

    if time < self.hold_until or lead.modelProb < 0.85 or lead.vRel < -1.5 or lead.aLeadK < -0.35:
      self.track.clear()
      self.opening = False
      self.restore = 0.0
      return 0.0 if time < self.hold_until else base

    self.track.append((time, residual, lead.dRel, lead.vRel))
    if self.opening:
      self.opening = extra_gap > 0.02 or lead.vRel > 0.15
    elif extra_gap > 0.03 and lead.vRel > 0.25 and time - self.track[0][0] >= 0.85:
      early = [sample[2] for sample in self.track if time - sample[0] > 0.7]
      late = [sample[2] for sample in self.track if time - sample[0] < 0.3]
      self.opening = median(late) - median(early) > 0.20 and median(sample[3] for sample in self.track) > 0.30

    self.restore = min(1.0, self.restore + dt / 0.5) if self.opening else max(0.0, self.restore - dt / 0.3)
    return max(base, self.restore)

  @staticmethod
  def taper_target(boosted: float, model: float, scale: float) -> float:
    # Trim positive acceleration while retaining braking from the original candidate.
    return min(boosted, max(0.0, model + (boosted - model) * scale))
