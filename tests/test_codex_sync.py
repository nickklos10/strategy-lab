import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import codex_mcp


class CodexSyncTest(unittest.TestCase):
    def test_restart_selects_new_main_and_retains_working_version_on_failure(self):
        args = ["mcp", "--catalog", "/catalog.json"]
        first, second, broken = (character * 40 for character in "abc")
        with tempfile.TemporaryDirectory() as root:
            runtime = Path(root)
            with patch.object(codex_mcp, "git_main", side_effect=[first, second, broken, None]), patch.object(
                codex_mcp, "check_server", side_effect=[True, True, False, True, True],
            ) as check:
                for expected in (first, second, second, second):
                    command = codex_mcp.latest_verified_command("uv", runtime, args)
                    self.assertEqual(command, codex_mcp.release_command("uv", runtime, expected, offline=True))
                    self.assertEqual((runtime / "verified-commit").read_text(), f"{expected}\n")
                self.assertIn(broken, " ".join(check.call_args_list[2].args[0]))
                self.assertNotIn("--offline", check.call_args_list[2].args[0])
                self.assertIn("--offline", check.call_args_list[3].args[0])

    def test_unavailable_cache_can_be_rebuilt_for_current_main(self):
        revision = "a" * 40
        with tempfile.TemporaryDirectory() as root:
            runtime = Path(root)
            (runtime / "verified-commit").write_text(f"{revision}\n", encoding="ascii")
            with patch.object(codex_mcp, "git_main", return_value=revision), patch.object(
                codex_mcp, "check_server", side_effect=[False, True],
            ) as check:
                command = codex_mcp.latest_verified_command("uv", runtime, ["mcp"])
                self.assertIsNotNone(command)
                self.assertIn("--offline", check.call_args_list[0].args[0])
                self.assertNotIn("--offline", check.call_args_list[1].args[0])

    def test_first_start_falls_back_to_checkout_if_main_is_incompatible(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = Path(root)
            with patch.object(codex_mcp, "git_main", return_value="a" * 40), patch.object(
                codex_mcp, "check_server", return_value=False,
            ):
                self.assertIsNone(codex_mcp.latest_verified_command("uv", runtime, ["mcp"]))
            self.assertFalse((runtime / "verified-commit").exists())
