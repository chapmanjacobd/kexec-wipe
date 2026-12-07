"""Regression tests for the injected first-boot systemd unit.

An install that fails must leave its output on the console instead of starting
a getty over it, and a boot that skips the install must still show a login
prompt.  getty is therefore held back by a ``ConditionPathExists=`` drop-in
while the ``pending`` marker exists, not by ``Conflicts=``: systemd builds the
boot transaction (including ``Conflicts=`` stop jobs) before it evaluates
conditions, so ``Conflicts=`` would stop getty even on boots that skip the
unit.  Only tty1 is held back so tty2 stays available for a login prompt.
"""

import importlib.util
import pathlib
import unittest

MODULE_PATH = pathlib.Path(__file__).resolve().parents[1] / "iiab_deploy.py"
SPEC = importlib.util.spec_from_file_location("iiab_deploy", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
IIAB_DEPLOY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(IIAB_DEPLOY)


class FirstbootUnitTest(unittest.TestCase):
    def test_unit_does_not_conflict_with_getty(self) -> None:
        # Comments may mention Conflicts= to explain why it is forbidden.
        self.assertNotRegex(
            IIAB_DEPLOY.FIRSTBOOT_UNIT, r"(?m)^Conflicts="
        )

    def test_unit_does_not_retry_after_failure(self) -> None:
        for marker in ("attempted", "done", "failed"):
            self.assertIn(
                f"ConditionPathExists=!/var/lib/iiab-deploy/{marker}",
                IIAB_DEPLOY.FIRSTBOOT_UNIT,
            )


class FirstbootConsoleTest(unittest.TestCase):
    def test_getty_waits_for_the_pending_marker(self) -> None:
        self.assertIn(
            "ConditionPathExists=!/var/lib/iiab-deploy/pending",
            IIAB_DEPLOY.FIRSTBOOT_GETTY_DROPIN,
        )

    def test_tty1_is_held_back_but_other_vts_are_not(self) -> None:
        # A condition on getty@.service would also block tty2, removing the
        # only login prompt available right after a failed install.
        self.assertIn(
            "getty@tty1.service", IIAB_DEPLOY.FIRSTBOOT_GETTY_DROPIN_UNITS
        )
        self.assertNotIn(
            "getty@.service", IIAB_DEPLOY.FIRSTBOOT_GETTY_DROPIN_UNITS
        )

    def test_installer_claims_the_pending_marker(self) -> None:
        # The rename must happen, or getty would stay disabled on later boots.
        self.assertIn(
            'mv -f "$STATE_DIR/pending" "$STATE_DIR/attempted"',
            IIAB_DEPLOY.FIRSTBOOT_SH,
        )


if __name__ == "__main__":
    unittest.main()
