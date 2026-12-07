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
import tempfile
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


class FirstbootStartupTest(unittest.TestCase):
    """The first boot must not fight a stale clock or repeat image work."""

    def test_installer_waits_for_a_plausible_clock_before_apt(self) -> None:
        script = IIAB_DEPLOY.FIRSTBOOT_SH
        self.assertLess(
            script.index("Waiting for the clock"),
            script.index("apt-get update"),
        )

    def test_installer_suppresses_apt_listchanges(self) -> None:
        self.assertIn(
            "export APT_LISTCHANGES_FRONTEND=none", IIAB_DEPLOY.FIRSTBOOT_SH
        )

    def test_installer_disables_man_db_rebuilds(self) -> None:
        self.assertIn(
            "rm -f /var/lib/man-db/auto-update", IIAB_DEPLOY.FIRSTBOOT_SH
        )

    def test_installer_stops_periodic_timers_for_the_install(self) -> None:
        script = IIAB_DEPLOY.FIRSTBOOT_SH
        for timer in (
            "apt-daily.timer",
            "apt-daily-upgrade.timer",
            "apt-listchanges.timer",
            "man-db.timer",
            "plocate-updatedb.timer",
            "fstrim.timer",
            "e2scrub_all.timer",
        ):
            with self.subTest(timer=timer):
                self.assertIn(timer, script)

    def test_installer_skips_apt_when_base_packages_are_present(self) -> None:
        self.assertIn(
            'if [ "${#MISSING_PACKAGES[@]}" -eq 0 ]; then',
            IIAB_DEPLOY.FIRSTBOOT_SH,
        )

    def test_installer_skips_ansible_when_the_image_already_has_it(self) -> None:
        script = IIAB_DEPLOY.FIRSTBOOT_SH
        self.assertLess(
            script.index("Ansible and required collections already installed"),
            script.index('section "Installing Ansible"'),
        )


class FirstbootStateTest(unittest.TestCase):
    """kexec-wipe records state; CI owns the expected-state comparison."""

    def test_installer_does_not_compare_ci_expected_state(self) -> None:
        # A deploy layers tiny on top of whatever image the target booted, so
        # CI's exact profile-state check would report the base image's extra
        # apps as a diff.  The expected-state files are for CI image builds.
        script = IIAB_DEPLOY.FIRSTBOOT_SH
        self.assertNotIn("expected_state", script)
        self.assertNotIn("state.diff", script)

    def test_installer_records_the_final_state(self) -> None:
        script = IIAB_DEPLOY.FIRSTBOOT_SH
        self.assertIn('cp /etc/iiab/iiab_state.yml "$LOG_DIR/state.yml"', script)
        self.assertIn(
            '"state_file": os.environ.get("STATE_FILE", "")', script
        )


class UserconfigMaskTest(unittest.TestCase):
    def test_rpi_payload_masks_the_user_dialog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = pathlib.Path(tmp)
            (payload / "etc/systemd/system").mkdir(parents=True)
            IIAB_DEPLOY.mask_rpi_userconfig(payload, "rpi")
            link = payload / "etc/systemd/system/userconfig.service"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.readlink(), pathlib.Path("/dev/null"))

    def test_non_rpi_payload_leaves_the_user_dialog_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = pathlib.Path(tmp)
            (payload / "etc/systemd/system").mkdir(parents=True)
            IIAB_DEPLOY.mask_rpi_userconfig(payload, "ubuntu")
            link = payload / "etc/systemd/system/userconfig.service"
            self.assertFalse(link.exists() or link.is_symlink())


if __name__ == "__main__":
    unittest.main()
