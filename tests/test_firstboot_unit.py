"""Regression tests for the injected first-boot systemd unit.

systemd builds the boot transaction, including ``Conflicts=`` stop jobs,
before it evaluates ``ConditionPathExists=``.  A unit that conflicts with
``getty@tty1.service`` therefore stops getty on every boot even when its
conditions skip the install.  After a failed install that left the console
showing only the last cloud-init message, with no login prompt.  The script
stops getty itself and restarts it on failure, so the unit must not declare
``Conflicts=``.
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


if __name__ == "__main__":
    unittest.main()
