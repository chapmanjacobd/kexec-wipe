"""The two standalone deploy scripts intentionally duplicate shared code.

``iiab/iiab_deploy.py`` and ``iiab/iiab_flash.py`` are separate executables so
either can be run without importing the other.  Everything they have in common
(PR resolution, cloud-init handling, stage building helpers, and utilities) is
therefore copied into both files.  This test fails when a shared definition
drifts apart; edit both copies together.

Only the CLI and the stage builder are allowed to differ, because they expose
different flags and write different stage contents.
"""

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "iiab" / "iiab_deploy.py"
FLASH = ROOT / "iiab" / "iiab_flash.py"

INTENTIONALLY_DIFFERENT = {"main", "make_stage", "parse_args"}


def top_level_definitions(path: pathlib.Path) -> dict[str, str]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    definitions: dict[str, str] = {}
    for node in tree.body:
        names: list[str] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
        for name in names:
            segment = ast.get_source_segment(source, node)
            assert segment is not None
            definitions[name] = segment
    return definitions


class SharedCodeTest(unittest.TestCase):
    def test_shared_definitions_stay_in_sync(self) -> None:
        deploy = top_level_definitions(DEPLOY)
        flash = top_level_definitions(FLASH)
        shared = sorted(
            (set(deploy) & set(flash)) - INTENTIONALLY_DIFFERENT
        )
        self.assertIn("resolve_pr", shared)
        self.assertIn("make_tar_gz", shared)
        for name in shared:
            with self.subTest(name=name):
                self.assertEqual(deploy[name], flash[name])

    def test_firstboot_assets_exist(self) -> None:
        for name in (
            "firstboot.sh",
            "iiab-deploy-firstboot.service",
            "getty-dropin.conf",
        ):
            with self.subTest(name=name):
                path = ROOT / "iiab" / "firstboot" / name
                self.assertTrue(path.is_file())
                self.assertTrue(path.read_text(encoding="utf-8").strip())


if __name__ == "__main__":
    unittest.main()
