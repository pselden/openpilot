import pytest

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.lead_boost_taper import LeadBoostTaper


def feed(taper, time, distance, relative_speed, *, ego_speed=31.0, present=True):
  lead = log.RadarState.LeadData.new_message(dRel=distance, vRel=relative_speed, present=present, modelProb=0.99)
  return taper.update(time, lead.as_reader(), ego_speed, log.LongitudinalPersonality.standard, active=True)


def test_restore_boost_for_established_opening_lead():
  taper = LeadBoostTaper()

  for frame in range(41):
    time = frame * 0.05
    scale = feed(taper, time, 52.0 + time, 1.0)
    if frame < 17:
      assert scale == 0.0

  assert scale == 1.0


@pytest.mark.parametrize('lost_track', [False, True])
def test_cut_in_blocks_false_opening_then_allows_fresh_evidence(lost_track):
  taper = LeadBoostTaper()
  for frame in range(41):
    time = frame * 0.05
    scale = feed(taper, time, 52.0 + time, 1.0)
  assert scale == 1.0

  # A cut-in followed by a misleading rebound must not restore the old latch.
  assert feed(taper, 2.05, 32.0, -1.0, present=not lost_track) == 0.0
  for frame in range(42, 131):
    time = frame * 0.05
    assert feed(taper, time, min(32.0 + 18.0 * (time - 2.05), 62.0), 4.0) == 0.0

  for frame in range(131, 241):
    time = frame * 0.05
    scale = feed(taper, time, 62.0 + (time - 6.5), 1.0)
  assert scale == 1.0


def test_gradual_unexplained_range_loss_blocks_boost():
  taper = LeadBoostTaper()
  for frame in range(41):
    time = frame * 0.05
    scale = feed(taper, time, 82.0 + time, 1.0)
  assert scale == 1.0

  # A lead switch can span several updates without an abrupt single-frame jump.
  for frame in range(41, 61):
    time = frame * 0.05
    scale = feed(taper, time, 84.0 - 20.0 * (time - 2.0), 1.0)
  assert scale == 0.0
  assert feed(taper, 3.05, 64.5, 4.0) == 0.0


@pytest.mark.parametrize(('boosted', 'model', 'scale', 'expected'), [
  (-0.3, -0.55, 0.0, -0.3),
  (0.2, -0.05, 0.0, 0.0),
  (0.35, 0.10, 0.0, 0.10),
  (0.2, -0.05, 1.0, 0.2),
])
def test_taper_only_reduces_positive_acceleration(boosted, model, scale, expected):
  assert LeadBoostTaper.taper_target(boosted, model, scale) == pytest.approx(expected)
