import copy
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from live_recorder_windows.configuration import validate
from live_recorder_windows.files import checked_local_path, publish_new
from live_recorder_windows.runtime import integrate_shared_control


class SafetyTests(unittest.TestCase):
    def test_settings_reject_unknown_keys_and_bool_as_an_integer(self):
        defaults = tomllib.loads(Path("config.toml").read_text(encoding="utf-8"))
        validate(defaults, defaults)
        for key, value in [("web_port", True), ("web_port", 0), ("secret", "unexpected")]:
            settings = copy.deepcopy(defaults)
            settings["server"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate(settings, defaults)

    def test_shutdown_windows_cannot_overrun_force_boundary(self):
        defaults = tomllib.loads(Path("config.toml").read_text(encoding="utf-8"))
        settings = copy.deepcopy(defaults)
        settings["runtime"]["recording_shutdown_timeout_seconds"] = 26
        with self.assertRaises(ValueError):
            validate(settings, defaults)

    @unittest.skipUnless(os.name == "nt", "Windows non-replacing rename contract")
    def test_publish_preserves_both_files_on_case_insensitive_collision(self):
        with tempfile.TemporaryDirectory() as workspace:
            directory = Path(workspace).resolve()
            temporary = directory / "pending.mp4"
            temporary.write_bytes(b"pending")
            original = directory / "Original.mp4"
            original.write_bytes(b"original")
            with self.assertRaises(FileExistsError):
                publish_new(temporary, directory / "original.mp4")
            self.assertEqual(original.read_bytes(), b"original")
            self.assertEqual(temporary.read_bytes(), b"pending")
            publish_new(temporary, directory / "new.mp4")
            self.assertEqual((directory / "new.mp4").read_bytes(), b"pending")

    def test_checked_local_path_rejects_relative_and_parent_paths(self):
        for path in [Path("relative"), Path.cwd() / ".." / "other"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                checked_local_path(path)

    def test_legacy_shared_directory_moves_into_app_control(self):
        with tempfile.TemporaryDirectory() as workspace:
            local = Path(workspace).resolve()
            app = local / "live-recorder-windows"
            app.mkdir()
            legacy = local / "live-recorder-windows-shared"
            legacy.mkdir()
            (legacy / "owner.json").write_text('{"project_root": "x"}', encoding="utf-8")
            (legacy / "external-budget.sqlite3").write_bytes(b"budget")
            control = integrate_shared_control(local)
            self.assertEqual(control, app / "control")
            self.assertEqual((control / "owner.json").read_text(encoding="utf-8"), '{"project_root": "x"}')
            self.assertEqual((control / "external-budget.sqlite3").read_bytes(), b"budget")
            self.assertFalse(legacy.exists())
            again = integrate_shared_control(local)
            self.assertEqual(again, control)
            self.assertTrue(control.joinpath("owner.json").is_file())

    def test_legacy_shared_and_control_with_contents_stay_untouched(self):
        with tempfile.TemporaryDirectory() as workspace:
            local = Path(workspace).resolve()
            control = local / "live-recorder-windows" / "control"
            control.mkdir(parents=True)
            (control / "owner.json").write_text("new", encoding="utf-8")
            legacy = local / "live-recorder-windows-shared"
            legacy.mkdir()
            (legacy / "owner.json").write_text("old", encoding="utf-8")
            with self.assertRaises(ValueError):
                integrate_shared_control(local)
            self.assertEqual((control / "owner.json").read_text(encoding="utf-8"), "new")
            self.assertEqual((legacy / "owner.json").read_text(encoding="utf-8"), "old")

    def test_locked_legacy_shared_remains_until_it_can_move(self):
        with tempfile.TemporaryDirectory() as workspace:
            local = Path(workspace).resolve()
            app = local / "live-recorder-windows"
            app.mkdir()
            legacy = local / "live-recorder-windows-shared"
            legacy.mkdir()
            (legacy / "owner.json").write_text("old", encoding="utf-8")
            original = Path.rename

            def refuse(self, target):
                if Path(self) == legacy:
                    raise PermissionError("locked")
                return original(self, target)

            with patch.object(Path, "rename", refuse):
                found = integrate_shared_control(local)
            self.assertEqual(found, legacy)
            self.assertFalse((app / "control").exists())
            moved = integrate_shared_control(local)
            self.assertEqual(moved, app / "control")
            self.assertEqual((moved / "owner.json").read_text(encoding="utf-8"), "old")
            self.assertFalse(legacy.exists())
