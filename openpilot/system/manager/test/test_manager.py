#!/usr/bin/env python3

import os
import unittest

from openpilot.common.test import OpenpilotTestCase
from openpilot.common.params import Params
from openpilot.common.settings_profile import load_profile
import openpilot.system.manager.manager as manager
from openpilot.system.manager.process_config import managed_processes, procs
from openpilot.common.hardware import HARDWARE

os.environ['FAKEUPLOAD'] = "1"


class TestManager(OpenpilotTestCase):
  def setup_method(self):
    HARDWARE.set_power_save(False)

    # ensure clean CarParams
    params = Params()
    params.clear_all()

  def teardown_method(self):
    manager.manager_cleanup()

  def test_duplicate_procs(self):
    assert len(procs) == len(managed_processes), "Duplicate process names"

  def test_set_params_with_default_value(self):
    params = Params()
    params.clear_all()

    os.environ['PREPAREONLY'] = '1'
    manager.main()
    # OdyPilot: settings_profile.json deliberately overrides some defaults on a fresh install
    profile = (load_profile() or {}).get("params", {})
    for k in params.all_keys():
      key = k.decode() if isinstance(k, bytes) else k
      if key in profile:
        assert params.get(k) == profile[key], key
        continue
      default_value = params.get_default_value(k)
      if default_value is not None:
        assert params.get(k) == default_value
    assert params.get("OpenpilotEnabledToggle")
    assert params.get("RouteCount") == 0


if __name__ == "__main__":
  unittest.main()
