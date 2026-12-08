"""The local-write confirmation must name the disk and its size.

A bare device path is easy to retype without checking, and ``/dev/sdm`` looks
like its neighbours.  The token forces the operator to read both the kernel
name and the measured capacity before the disk is written.
"""

import importlib.util
import pathlib
import unittest

MODULE_PATH = (
    pathlib.Path(__file__).resolve().parents[1] / "iiab" / "iiab_flash.py"
)
SPEC = importlib.util.spec_from_file_location("iiab_flash", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
IIAB_FLASH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(IIAB_FLASH)


class DeviceConfirmTokenTest(unittest.TestCase):
    def test_token_pairs_the_kernel_name_with_the_size(self) -> None:
        # 64 GB cards report about 59.6 GiB; round to whole binary units.
        cases = (
            ("/dev/sdm", 64_000_000_000, "sdm 60g"),
            ("/dev/sda", 32 * 1024**3, "sda 32g"),
            ("/dev/sdb", 512 * 1024**2, "sdb 512m"),
            ("/dev/nvme0n1", 2 * 1024**4, "nvme0n1 2t"),
        )
        for device, size, expected in cases:
            with self.subTest(device=device, size=size):
                self.assertEqual(
                    IIAB_FLASH.device_confirm_token(
                        device, {"SIZE": str(size)}
                    ),
                    expected,
                )

    def test_token_refuses_an_unknown_size(self) -> None:
        with self.assertRaises(SystemExit):
            IIAB_FLASH.device_confirm_token("/dev/sdm", {})
