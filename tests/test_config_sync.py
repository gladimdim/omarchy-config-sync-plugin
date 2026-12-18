#!/usr/bin/env python3
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import config_sync as cs  # noqa: E402

OMARCHY_CONFIG = Path("/home/gladimdim/Github/omarchy-config")

# Programs that act on the running desktop. Apply calls `hyprctl reload` and
# `omarchy-shell shell reloadConfig`, which reload the live session the tests
# run in: the bar blinks and typing is interrupted. The helper finds each one
# with shutil.which, so the suite hides them. Tests that check a launch patch
# the launcher itself.
DESKTOP_PROGRAMS = {
    "hyprctl",
    "omarchy",
    "omarchy-shell",
    cs.PLUGIN_TERMINAL_LAUNCHER,
    "uwsm-app",
    "xdg-terminal-exec",
    "xdg-open",
    "dbus-send",
    "nautilus",
    "thunar",
    "dolphin",
    "nemo",
    "pcmanfm",
    "alacritty",
    "kitty",
    "ghostty",
    "foot",
}
_real_which = shutil.which
_desktop_guard = patch.object(
    cs.shutil, "which", side_effect=lambda name, *a, **kw: None if name in DESKTOP_PROGRAMS else _real_which(name, *a, **kw)
)


def setUpModule() -> None:
    _desktop_guard.start()


def tearDownModule() -> None:
    _desktop_guard.stop()


def git_test_env() -> dict[str, str]:
    """Isolate test git from the host's global config and hooksPath.

    A machine-wide pre-push hook (or init.defaultBranch, user identity, …)
    must not make clone/commit/push of these throwaway repos fail.
    """
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        env=git_test_env(),
    )


def init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        check=True,
        capture_output=True,
        env=git_test_env(),
    )
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def make_config_repo(root: Path, *, with_monitor: bool = True) -> Path:
    init_repo(root)
    write(
        root / "hypr" / "bindings.lua",
        '-- header\n'
        'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")\n'
        'o.bind("CTRL + 9", "English layout", "hyprctl switchxkblayout all 0")\n'
        'hl.unbind("SUPER + 6")\n',
    )
    write(root / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 8 })\n")
    if with_monitor:
        write(root / "hypr" / "monitors.lua", 'hl.monitor({ output = "eDP-1" })\n')
    write(
        root / "omarchy" / "shell.json",
        json.dumps(
            {
                "version": 1,
                "idle": {"lock": 600, "screensaver": 300},
                "bar": {
                    "position": "bottom",
                    "layout": {
                        "left": [{"id": "omarchy.menu"}],
                        "center": [{"id": "omarchy.clock"}],
                        "right": [{"id": "omarchy.audio"}],
                    },
                },
                "plugins": [],
            },
            indent=2,
        )
        + "\n",
    )
    write(
        root / "plugins" / "demo.widget" / "manifest.json",
        json.dumps(
            {
                "schemaVersion": 1,
                "id": "demo.widget",
                "name": "Demo Widget",
                "version": "1.2.4",
                "description": "A demo bar widget",
                "kinds": ["bar-widget"],
                "entryPoints": {"barWidget": "Main.qml"},
            }
        ),
    )
    write(root / "plugins" / "demo.widget" / "Main.qml", "import QtQuick\nItem {}\n")
    write(root / "apply.sh", "#!/usr/bin/env bash\necho apply\n")
    write(root / "bin" / "useful-tool", "#!/usr/bin/env bash\necho hi\n")
    write(root / "terminals" / "kitty.conf", "font_size 12\n")
    write(root / "omarchy" / "hooks" / "post-update.d" / "setup-agent.hook", "#!/bin/bash\ntrue\n")
    commit_all(root, "initial omarchy config")
    return root


class TempHome:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.data = self.home / ".local" / "share"
        self.data.mkdir(parents=True)
        self.ctx = cs.Context(home=self.home, state_dir=self.data / "omarchy-config-sync", default_clone=self.data / "omarchy-config-sync" / "repo")

    def close(self) -> None:
        self._tmp.cleanup()

    def __enter__(self) -> "TempHome":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def attach_plugin(env: TempHome) -> Path:
    plugin = env.home / ".config" / "omarchy" / "plugins" / cs.PLUGIN_ID
    plugin.mkdir(parents=True, exist_ok=True)
    env.ctx.plugin_root = plugin
    return plugin


class NormalizeTests(unittest.TestCase):
    def test_https(self) -> None:
        self.assertEqual(cs.normalize_source("https://github.com/a/b.git"), ("url", "https://github.com/a/b.git"))

    def test_ssh(self) -> None:
        self.assertEqual(cs.normalize_source("git@github.com:a/b.git"), ("url", "git@github.com:a/b.git"))

    def test_bare_github(self) -> None:
        self.assertEqual(cs.normalize_source("github.com/a/b"), ("url", "https://github.com/a/b"))

    def test_owner_repo_shorthand(self) -> None:
        self.assertEqual(cs.normalize_source("gladimdim/omarchy-config"), ("url", "https://github.com/gladimdim/omarchy-config.git"))

    def test_empty(self) -> None:
        with self.assertRaises(cs.SyncError):
            cs.normalize_source("  ")

    def test_local_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "repo"
            path.mkdir()
            kind, value = cs.normalize_source(str(path))
            self.assertEqual(kind, "path")
            self.assertEqual(value, str(path.resolve()))


class ValidateTests(unittest.TestCase):
    def test_real_omarchy_config(self) -> None:
        if not OMARCHY_CONFIG.is_dir():
            self.skipTest("omarchy-config fixture missing")
        result = cs.validate_repo(OMARCHY_CONFIG)
        self.assertTrue(result["valid"], result)
        self.assertGreaterEqual(result["score"], 5)
        self.assertTrue(result["has_shell"])
        self.assertIn("gladimdim.hardware.info", result["plugin_ids"])

    def test_empty_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = cs.validate_repo(Path(tmp))
            self.assertFalse(result["valid"])
            self.assertTrue(cs.is_seedable_empty(Path(tmp)))

    def test_readme_only_is_seedable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "README.md", "# mine\n")
            write(root / "LICENSE", "MIT\n")
            self.assertTrue(cs.is_seedable_empty(root))
            self.assertFalse(cs.validate_repo(root)["valid"])

    def test_random_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / "README.md", "hello")
            write(Path(tmp) / "src" / "main.py", "print(1)\n")
            self.assertFalse(cs.validate_repo(Path(tmp))["valid"])

    def test_marker_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / cs.MARKER_NAME, json.dumps({"format": cs.MARKER_FORMAT, "version": 1}))
            result = cs.validate_repo(Path(tmp))
            self.assertTrue(result["valid"])

    def test_mini_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_config_repo(Path(tmp) / "cfg")
            result = cs.validate_repo(repo)
            self.assertTrue(result["valid"], result)


class ShortcutTests(unittest.TestCase):
    def test_rebind_overrides_earlier_bind_and_can_be_unbound(self) -> None:
        text = (
            'o.bind("SUPER + DOWN", "Focus down", "old")\n'
            'o.rebind("SUPER + DOWN", "Copy", "copy")\n'
            '-- o.rebind("SUPER + UP", "Ignored", "ignored")\n'
        )
        self.assertEqual(cs.parse_shortcuts(text), [
            {"keys": "SUPER + DOWN", "label": "Copy", "kind": "bind"},
        ])
        self.assertEqual(cs.parse_shortcuts(text + 'hl.unbind("SUPER + DOWN")\n'), [
            {"keys": "SUPER + DOWN", "label": "Unbound default", "kind": "unbind"},
        ])

    def test_new_rebinds_are_outgoing_and_publish_preserves_rebind(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_apply(env.ctx, argparse_ns())
            bindings = env.ctx.config_hypr / "bindings.lua"
            original = bindings.read_text(encoding="utf-8")
            copy = 'o.rebind("SUPER + DOWN", "Copy", "copy")\n'
            paste = 'o.rebind("SUPER + UP", "Paste", "paste")\n'
            write(bindings, original + copy + paste)

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            rows = {r["keys"]: r for r in snap["diff"]["shortcuts"]}
            for key in ("SUPER + DOWN", "SUPER + UP"):
                self.assertEqual(rows[key]["status"], "added-local")
                self.assertTrue(rows[key]["default_publish"])
            file = next(f for f in snap["diff"]["files"] if f["path"] == "hypr/bindings.lua")
            self.assertEqual(file["status"], "local")

            result = cs.cmd_publish(env.ctx, argparse_ns(
                explicit=True, files="", shortcut=["SUPER + DOWN"],
            ))
            self.assertTrue(result["ok"], result)
            published = (repo / "hypr" / "bindings.lua").read_text(encoding="utf-8")
            self.assertIn(copy, published)
            self.assertNotIn(paste, published)
            remaining = cs.cmd_snapshot(env.ctx, argparse_ns())["diff"]["shortcuts"]
            self.assertEqual([r["keys"] for r in remaining], ["SUPER + UP"])

    def test_parse_dedupes_and_labels(self) -> None:
        text = (
            'o.bind("SUPER + SHIFT + R", "Region screen recording", "x")\n'
            'o.bind("SUPER + SHIFT + R", "dup", "x")\n'
            'hl.unbind("SUPER + 6")\n'
            'o.bind("CTRL + 9", nil, "hyprctl")\n'
        )
        rows = cs.parse_shortcuts(text)
        keys = [r["keys"] for r in rows]
        self.assertEqual(len(keys), len(set(keys)))
        labels = {r["keys"]: r["label"] for r in rows}
        self.assertEqual(labels["SUPER + SHIFT + R"], "dup")
        self.assertEqual(labels["CTRL + 9"], "Custom binding")

    def test_unbind_then_bind_keeps_the_bind(self) -> None:
        rows = cs.extract_bind_statements(
            'hl.unbind("XF86MonBrightnessUp")\n'
            'o.bind("XF86MonBrightnessUp", "Brightness up", "up")\n'
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "bind")
        self.assertEqual(rows[0]["label"], "Brightness up")
        self.assertIn("o.bind", rows[0]["raw"])

    def test_unbind_without_bind(self) -> None:
        rows = cs.parse_shortcuts('hl.unbind("SUPER + SHIFT + B")\n')
        self.assertEqual(rows, [{"keys": "SUPER + SHIFT + B", "label": "Unbound default", "kind": "unbind"}])

    def test_rebind_vs_unbind_only_is_a_shortcut_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.lua"
            repo = Path(tmp) / "repo.lua"
            write(
                local,
                'hl.unbind("XF86MonBrightnessUp")\n'
                'o.bind("XF86MonBrightnessUp", "Brightness up", "up")\n',
            )
            write(repo, 'hl.unbind("XF86MonBrightnessUp")\n')
            stored = cs.file_hash(local, "hypr/bindings.lua")
            rows = {r["keys"]: r for r in cs.shortcut_diff(local, repo, stored)}
            self.assertIn("XF86MonBrightnessUp", rows)
            self.assertEqual(rows["XF86MonBrightnessUp"]["status"], "repo")
            self.assertEqual(rows["XF86MonBrightnessUp"]["repo_label"], "Unbound default")
            self.assertEqual(rows["XF86MonBrightnessUp"]["local_label"], "Brightness up")

    def test_comment_only_bindings_file_has_no_shortcut_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.lua"
            repo = Path(tmp) / "repo.lua"
            write(local, '-- local note\no.bind("SUPER + A", "Alpha", "a")\n')
            write(repo, '-- repo note\no.bind("SUPER + A", "Alpha", "a")\n')
            stored = cs.file_hash(local, "hypr/bindings.lua")
            self.assertEqual(cs.shortcut_diff(local, repo, stored), [])
            self.assertNotEqual(cs.file_hash(local, "hypr/bindings.lua"), cs.file_hash(repo, "hypr/bindings.lua"))

    def test_comment_only_bindings_does_not_report_incoming(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            applied = cs.cmd_apply(env.ctx, argparse_ns())
            self.assertTrue(applied["ok"], applied)
            # Plugins/hooks/bin run code, so they need a separate explicit opt-in apply.
            bundle_applied = cs.cmd_apply(
                env.ctx,
                argparse_ns(
                    explicit=True,
                    files="bin/useful-tool,omarchy/hooks/post-update.d/setup-agent.hook",
                    plugin=["demo.widget"],
                ),
            )
            self.assertTrue(bundle_applied["ok"], bundle_applied)
            original = (repo / "hypr" / "bindings.lua").read_text(encoding="utf-8")
            write(repo / "hypr" / "bindings.lua", "-- only a comment changed\n" + original)
            commit_all(repo, "comment-only bindings")
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertEqual(snap["sync_state"], "in-sync", snap["status"].get("counts"))
            bindings = next(f for f in snap["diff"]["files"] if f["path"] == "hypr/bindings.lua")
            # The text still differs, so the file keeps its diff as a view-only
            # row. It is not a pick and does not make the badge pending.
            self.assertNotEqual(bindings["status"], "identical")
            self.assertTrue(bindings["shortcuts_match"])
            self.assertIn("+-- only a comment changed", bindings["preview"])
            self.assertFalse(bindings["default_apply"])
            self.assertFalse(bindings["default_publish"])
            self.assertEqual(snap["diff"]["shortcuts"], [])
            self.assertEqual(snap["status"]["repo_changes"], 0)

    def test_incoming_changed_and_added_are_not_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.lua"
            repo = Path(tmp) / "repo.lua"
            write(
                local,
                'o.bind("SUPER + A", "Alpha", "a")\n'
                'o.bind("SUPER + B", "Beta", "b")\n'
                'o.bind("SUPER + C", "Gamma", "c")\n',
            )
            write(
                repo,
                'o.bind("SUPER + A", "Alpha 2", "a2")\n'
                'o.bind("SUPER + B", "Beta", "b")\n'
                'o.bind("SUPER + C", "Gamma 2", "c2")\n'
                'o.bind("SUPER + D", "Delta", "d")\n'
                'o.bind("SUPER + E", "Epsilon", "e")\n',
            )
            stored = cs.file_hash(local, "hypr/bindings.lua")
            rows = {r["keys"]: r for r in cs.shortcut_diff(local, repo, stored)}
            self.assertEqual(rows["SUPER + A"]["status"], "repo")
            self.assertEqual(rows["SUPER + A"]["change"], "changed")
            self.assertNotIn("SUPER + B", rows)
            self.assertEqual(rows["SUPER + C"]["status"], "repo")
            self.assertEqual(rows["SUPER + D"]["status"], "added-repo")
            self.assertEqual(rows["SUPER + E"]["status"], "added-repo")
            self.assertEqual(rows["SUPER + D"]["change"], "added")

    def test_apply_cherry_picks_incoming_shortcuts(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(
                env.ctx.config_hypr / "bindings.lua",
                'o.bind("SUPER + A", "Alpha", "a")\n'
                'o.bind("SUPER + C", "Gamma", "c")\n',
            )
            write(
                repo / "hypr" / "bindings.lua",
                'o.bind("SUPER + A", "Alpha 2", "a2")\n'
                'o.bind("SUPER + C", "Gamma", "c")\n'
                'o.bind("SUPER + D", "Delta", "d")\n'
                'o.bind("SUPER + E", "Epsilon", "e")\n',
            )
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            applied = cs.cmd_apply(
                env.ctx,
                argparse_ns(explicit=True, files="", shortcut=["SUPER + A", "SUPER + D"]),
            )
            self.assertTrue(applied["ok"], applied)
            text = (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8")
            self.assertIn("Alpha 2", text)
            self.assertIn("Delta", text)
            self.assertNotIn("Epsilon", text)
            self.assertIn("Gamma", text)

    def test_upsert_keeps_other_binds(self) -> None:
        dest = (
            'o.bind("SUPER + A", "Alpha", "a")\n'
            'o.bind("SUPER + B", "Beta", "b")\n'
        )
        src = extract_map(
            'o.bind("SUPER + B", "Beta 2", "b2")\n'
            'o.bind("SUPER + C", "Gamma", "c")\n'
        )
        merged = cs.upsert_shortcut_lines(dest, src, ["SUPER + B", "SUPER + C"])
        self.assertIn('o.bind("SUPER + A", "Alpha", "a")', merged)
        self.assertIn('o.bind("SUPER + B", "Beta 2", "b2")', merged)
        self.assertIn('o.bind("SUPER + C", "Gamma", "c")', merged)
        self.assertNotIn('o.bind("SUPER + B", "Beta", "b")', merged)

    def test_upsert_keeps_unbind_when_replacing_bind(self) -> None:
        dest = (
            'hl.unbind("SUPER + SHIFT + C")\n'
            'o.bind("SUPER + SHIFT + C", "Screenshot", "old")\n'
        )
        src = extract_map('o.bind("SUPER + SHIFT + C", "Screenshot", "new")\n')
        merged = cs.upsert_shortcut_lines(dest, src, ["SUPER + SHIFT + C"])
        self.assertIn('hl.unbind("SUPER + SHIFT + C")', merged)
        self.assertIn('o.bind("SUPER + SHIFT + C", "Screenshot", "new")', merged)
        self.assertNotIn('"old"', merged)

    def test_path_local_bind_is_portable_after_inline(self) -> None:
        text = (
            'local quarter_snap = os.getenv("HOME") .. "/.local/bin/quarter-snap"\n'
            'o.bind("SUPER + CTRL + ALT + DOWN", "Snap window: bottom-right", quarter_snap .. " br")\n'
        )
        rows = cs.extract_bind_statements(text)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["portable"])
        self.assertIn('os.getenv("HOME")', rows[0]["sync_raw"])
        self.assertNotIn("quarter_snap", rows[0]["sync_raw"])

    def test_path_local_bind_with_options_table_is_portable(self) -> None:
        text = (
            'local voxclaude = os.getenv("HOME") .. "/.local/bin/voxclaude"\n'
            'o.bind("SUPER + D", "Talk to Claude (release)", voxclaude .. " stop", { release = true })\n'
        )
        rows = cs.extract_bind_statements(text)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["portable"])
        self.assertIn("{ release = true }", rows[0]["sync_raw"])
        self.assertIn('os.getenv("HOME")', rows[0]["sync_raw"])
        self.assertNotIn("voxclaude ..", rows[0]["sync_raw"])

    def test_function_bind_is_not_portable(self) -> None:
        text = (
            "local function send_shortcut_once(mods, key)\n"
            "  return function() end\n"
            "end\n"
            'o.bind("SUPER + X", "Cut", send_shortcut_once("CTRL", "X"))\n'
        )
        rows = cs.extract_bind_statements(text)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["portable"])
        self.assertIn("local", rows[0]["skip_reason"])

    def test_apply_function_bind_when_destination_has_the_helper(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            helper = (
                "local function send_shortcut_once(mods, key)\n"
                "  return function() end\n"
                "end\n"
            )
            write(
                repo / "hypr" / "bindings.lua",
                helper + 'o.bind("SUPER + Cyrillic_ES", "Universal copy", send_shortcut_once("CTRL", "C"))\n',
            )
            write(env.ctx.config_hypr / "bindings.lua", helper)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            row = next(r for r in snap["diff"]["shortcuts"] if r["keys"] == "SUPER + Cyrillic_ES")
            self.assertTrue(row["repo_portable"])
            self.assertTrue(row["default_apply"])

            applied = cs.cmd_apply(
                env.ctx,
                argparse_ns(explicit=True, files="", shortcut=["SUPER + Cyrillic_ES"]),
            )
            self.assertTrue(applied["ok"], applied)
            self.assertFalse(applied.get("skipped_shortcuts"), applied)
            text = (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8")
            self.assertIn('o.bind("SUPER + Cyrillic_ES"', text)

    def test_poisoned_repo_bind_is_not_applied(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(
                repo / "hypr" / "bindings.lua",
                'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")\n'
                'o.bind("SUPER + Q", "Snap window: bottom-right", quarter_snap .. " br")\n',
            )
            write(
                env.ctx.config_hypr / "bindings.lua",
                'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")\n',
            )
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            rows = {r["keys"]: r for r in snap["diff"]["shortcuts"]}
            self.assertIn("SUPER + Q", rows)
            self.assertFalse(rows["SUPER + Q"]["default_apply"])
            self.assertIn("skipped", rows["SUPER + Q"]["detail"])
            applied = cs.cmd_apply(
                env.ctx,
                argparse_ns(explicit=True, files="", shortcut=["SUPER + Q"]),
            )
            self.assertTrue(applied["ok"], applied)
            self.assertTrue(applied.get("skipped_shortcuts"))
            text = (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8")
            self.assertNotIn("quarter_snap", text)

    def test_default_apply_does_not_copy_unloadable_binds(self) -> None:
        """Whole-file Apply used to bypass cherry-pick and still break Hyprland."""
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(
                repo / "hypr" / "bindings.lua",
                'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")\n'
                'o.bind("SUPER + Q", "Snap window: bottom-right", quarter_snap .. " br")\n',
            )
            write(
                env.ctx.config_hypr / "bindings.lua",
                'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")\n',
            )
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            applied = cs.cmd_apply(env.ctx, argparse_ns())
            self.assertTrue(applied["ok"], applied)
            text = (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8")
            self.assertNotIn("quarter_snap", text)
            self.assertTrue(applied.get("skipped_shortcuts"))
            self.assertIn("SUPER + SHIFT + R", text)

    def test_resync_does_not_copy_unloadable_binds(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(
                repo / "hypr" / "bindings.lua",
                'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")\n'
                'o.bind("SUPER + Q", "Snap", quarter_snap .. " br")\n',
            )
            write(
                env.ctx.config_hypr / "bindings.lua",
                'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")\n',
            )
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            with patch.object(cs, "fetch_repo", wraps=cs.fetch_repo) as fetch:
                result = cs.cmd_resync(env.ctx, argparse_ns(side="repo"))
            fetch.assert_called_once_with(repo)
            self.assertTrue(result["ok"], result)
            text = (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8")
            self.assertNotIn("quarter_snap", text)

    def test_publish_inlines_path_local_and_does_not_rediff(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_apply(env.ctx, argparse_ns())
            bindings = env.ctx.config_hypr / "bindings.lua"
            original = bindings.read_text(encoding="utf-8")
            write(
                bindings,
                original
                + 'local quarter_snap = os.getenv("HOME") .. "/.local/bin/quarter-snap"\n'
                + 'o.bind("SUPER + Q", "Snap window: bottom-right", quarter_snap .. " br")\n',
            )
            published = cs.cmd_publish(
                env.ctx,
                argparse_ns(explicit=True, files="", shortcut=["SUPER + Q"]),
            )
            self.assertTrue(published["ok"], published)
            repo_text = (repo / "hypr" / "bindings.lua").read_text(encoding="utf-8")
            self.assertIn('os.getenv("HOME")', repo_text)
            self.assertNotIn("quarter_snap ..", repo_text)
            remaining = {r["keys"] for r in cs.cmd_snapshot(env.ctx, argparse_ns())["diff"]["shortcuts"]}
            self.assertNotIn("SUPER + Q", remaining)


SCREENSHOT_PAIR = (
    'hl.unbind("SUPER + SHIFT + C")\n'
    'o.bind("SUPER + SHIFT + C", "Screenshot", "omarchy-capture-screenshot")\n'
)


class ShortcutMergeTests(unittest.TestCase):
    """Three-way shortcut merge: a bind deleted on one side must not bounce back."""

    def _linked(self, env: TempHome, extra: str = "") -> tuple[Path, Path]:
        repo = make_config_repo(env.home / "cfg")
        if extra:
            bindings = repo / "hypr" / "bindings.lua"
            write(bindings, bindings.read_text(encoding="utf-8") + extra)
            commit_all(repo, "more bindings")
        cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
        applied = cs.cmd_apply(env.ctx, argparse_ns())
        self.assertTrue(applied["ok"], applied)
        self.assertIn("shortcut_baseline", cs.load_state(env.ctx))
        return repo, env.ctx.config_hypr / "bindings.lua"

    def _rows(self, env: TempHome) -> dict[str, dict]:
        snap = cs.cmd_snapshot(env.ctx, argparse_ns())
        self.assertTrue(snap["ok"], snap)
        return {r["keys"]: r for r in snap["diff"]["shortcuts"]}

    def _drop(self, path: Path, needle: str) -> None:
        text = path.read_text(encoding="utf-8")
        write(path, "".join(line for line in text.splitlines(keepends=True) if needle not in line))

    def test_bind_deleted_here_is_an_outgoing_removal_not_new_in_repo(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            self._drop(local, '"CTRL + 9"')
            row = self._rows(env)["CTRL + 9"]
            self.assertEqual(row["status"], "local")
            self.assertTrue(row["removal"])
            self.assertEqual(row["change"], "removed")
            self.assertFalse(row["default_apply"])
            # A delete is never ticked for you.
            self.assertFalse(row["default_publish"])

    def test_publishing_a_removal_deletes_the_unbind_and_bind_from_the_repo(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env, SCREENSHOT_PAIR)
            self._drop(local, '"SUPER + SHIFT + C"')
            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", shortcut=["SUPER + SHIFT + C"]))
            self.assertTrue(pub["ok"], pub)
            repo_text = (repo / "hypr" / "bindings.lua").read_text(encoding="utf-8")
            self.assertNotIn("SUPER + SHIFT + C", repo_text)
            self.assertIn('"CTRL + 9"', repo_text)
            self.assertNotIn("SUPER + SHIFT + C", self._rows(env))

    def test_applying_a_repo_removal_deletes_it_here(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env, SCREENSHOT_PAIR)
            self._drop(repo / "hypr" / "bindings.lua", '"SUPER + SHIFT + C"')
            commit_all(repo, "Other machine dropped the screenshot bind")
            row = self._rows(env)["SUPER + SHIFT + C"]
            self.assertEqual(row["status"], "repo")
            self.assertTrue(row["removal"])
            self.assertFalse(row["default_apply"])

            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="", shortcut=["SUPER + SHIFT + C"]))
            self.assertTrue(ap["ok"], ap)
            self.assertNotIn("SUPER + SHIFT + C", local.read_text(encoding="utf-8"))
            backup = Path(ap["backup_dir"]) / "hypr" / "bindings.lua"
            self.assertIn("SUPER + SHIFT + C", backup.read_text(encoding="utf-8"))
            self.assertNotIn("SUPER + SHIFT + C", self._rows(env))

    def test_unticked_removal_keeps_its_direction_after_another_apply(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            self._drop(local, '"CTRL + 9"')
            bindings = repo / "hypr" / "bindings.lua"
            write(bindings, bindings.read_text(encoding="utf-8") + 'o.bind("SUPER + D", "Delta", "d")\n')
            commit_all(repo, "Other machine added SUPER + D")
            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="", shortcut=["SUPER + D"]))
            self.assertTrue(ap["ok"], ap)
            rows = self._rows(env)
            self.assertNotIn("SUPER + D", rows)
            self.assertEqual(rows["CTRL + 9"]["status"], "local")
            self.assertTrue(rows["CTRL + 9"]["removal"])
            baseline = cs.load_state(env.ctx)["shortcut_baseline"]
            self.assertEqual(baseline["SUPER + D"], ['o.bind("SUPER + D", "Delta", "d")'])
            self.assertEqual(baseline["CTRL + 9"], ['o.bind("CTRL + 9", "English layout", "hyprctl switchxkblayout all 0")'])

    def test_state_without_a_shortcut_baseline_recovers_it_from_git_history(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            state = cs.load_state(env.ctx)
            state.pop("shortcut_baseline")
            cs.save_state(env.ctx, state)
            # The repo moves on after this machine's last sync.
            bindings = repo / "hypr" / "bindings.lua"
            write(bindings, bindings.read_text(encoding="utf-8") + 'o.bind("SUPER + D", "Delta", "d")\n')
            commit_all(repo, "Other machine added SUPER + D")
            self._drop(local, '"CTRL + 9"')
            rows = self._rows(env)
            self.assertEqual(rows["CTRL + 9"]["status"], "local")
            self.assertTrue(rows["CTRL + 9"]["removal"])
            self.assertEqual(rows["SUPER + D"]["status"], "added-repo")

    def test_without_any_base_a_repo_only_bind_is_still_incoming(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            state = cs.load_state(env.ctx)
            state.pop("shortcut_baseline")
            state["file_hashes"]["hypr/bindings.lua"] = "0" * 64
            cs.save_state(env.ctx, state)
            self._drop(local, '"CTRL + 9"')
            self.assertEqual(self._rows(env)["CTRL + 9"]["status"], "added-repo")

    def test_next_baseline_keeps_old_base_where_the_sides_disagree(self) -> None:
        bind_a = 'o.bind("SUPER + A", "Alpha", "a")'
        local = bind_a + '\no.bind("SUPER + B", "Beta", "b")\n'
        repo = bind_a + '\no.bind("SUPER + C", "Gamma", "c")\n'
        base = cs.next_shortcut_baseline(local, repo, {"SUPER + B": ['o.bind("SUPER + B", "Beta", "b")']})
        self.assertEqual(base["SUPER + A"], [bind_a])
        self.assertEqual(base["SUPER + B"], ['o.bind("SUPER + B", "Beta", "b")'])
        # Absent from the old base, so still known absent: an incoming addition.
        self.assertNotIn("SUPER + C", base)
        # With no old base at all, keys the sides disagree on are unknown and
        # fall back to the two-way rule.
        fresh = cs.next_shortcut_baseline(local, repo, None)
        self.assertEqual(fresh["SUPER + A"], [bind_a])
        self.assertIsNone(fresh["SUPER + B"])
        self.assertIsNone(fresh["SUPER + C"])

    def test_both_sides_removing_a_bind_drops_it_from_the_baseline(self) -> None:
        base = cs.next_shortcut_baseline("", "", {"SUPER + A": ['o.bind("SUPER + A", "Alpha", "a")']})
        self.assertEqual(base, {})

    def test_removal_and_change_on_the_other_side_is_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.lua"
            repo = Path(tmp) / "repo.lua"
            write(local, "")
            write(repo, 'o.bind("SUPER + A", "Alpha 2", "a2")\n')
            rows = cs.shortcut_diff(local, repo, baseline={"SUPER + A": ['o.bind("SUPER + A", "Alpha", "a")']})
            self.assertEqual(rows[0]["status"], "both")
            self.assertFalse(rows[0]["removal"])
            self.assertIn("this machine: removed", rows[0]["detail"])

    def test_multi_line_bind_is_not_removed_line_by_line(self) -> None:
        dest = (
            'o.bind("SUPER + F", "Fancy", function()\n'
            '  hl.dispatch(hl.dsp.exec_cmd("fancy"))\n'
            'end)\n'
            'o.bind("SUPER + A", "Alpha", "a")\n'
        )
        self.assertEqual(cs.upsert_shortcut_lines(dest, {}, ["SUPER + F"]), dest)
        kept, skipped = cs.filter_portable_shortcuts("", ["SUPER + F", "SUPER + A"], dest)
        self.assertEqual(kept, ["SUPER + A"])
        self.assertEqual(skipped[0]["keys"], "SUPER + F")
        self.assertIn("several lines", skipped[0]["reason"])
        self.assertEqual(
            cs.upsert_shortcut_lines(dest, {}, ["SUPER + A"]),
            dest.replace('o.bind("SUPER + A", "Alpha", "a")\n', ""),
        )


LOOK = "".join(f"setting_{n} = {n}\n" for n in range(1, 13))


class FileMergeTests(unittest.TestCase):
    """A file both machines edited merges instead of forcing one side to lose."""

    def _linked(self, env: TempHome) -> tuple[Path, Path]:
        repo = make_config_repo(env.home / "cfg")
        write(repo / "hypr" / "looknfeel.lua", LOOK)
        commit_all(repo, "longer looknfeel")
        cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
        applied = cs.cmd_apply(env.ctx, argparse_ns())
        self.assertTrue(applied["ok"], applied)
        return repo, env.ctx.config_hypr / "looknfeel.lua"

    def _edit(self, path: Path, old: str, new: str) -> None:
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        write(path, text.replace(old, new))

    def _file(self, env: TempHome, rel: str) -> dict:
        snap = cs.cmd_snapshot(env.ctx, argparse_ns())
        self.assertTrue(snap["ok"], snap)
        return next(f for f in snap["diff"]["files"] if f["path"] == rel)

    def test_edits_to_different_lines_merge_then_publish(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            self._edit(local, "setting_2 = 2", "setting_2 = 20")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_11 = 11", "setting_11 = 110")
            commit_all(repo, "Other machine edits")

            row = self._file(env, "hypr/looknfeel.lua")
            self.assertEqual(row["status"], "both")
            self.assertTrue(row["mergeable"])
            self.assertEqual(row["merge_overlaps"], [])
            self.assertEqual(row["default_side"], "merge")
            self.assertTrue(row["default_apply"])
            self.assertIn("Merge keeps both sides' edits", row["semantic_summary"])

            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="", merge=["hypr/looknfeel.lua"]))
            self.assertTrue(ap["ok"], ap)
            self.assertIn("hypr/looknfeel.lua", ap["applied"])
            text = local.read_text(encoding="utf-8")
            self.assertIn("setting_2 = 20", text)
            self.assertIn("setting_11 = 110", text)
            self.assertTrue((Path(ap["backup_dir"]) / "hypr" / "looknfeel.lua").is_file())

            # The repo still lacks this machine's edit: now a plain outgoing row.
            row = self._file(env, "hypr/looknfeel.lua")
            self.assertEqual(row["status"], "local")
            self.assertTrue(row["default_publish"])
            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/looknfeel.lua"))
            self.assertTrue(pub["ok"], pub)
            self.assertEqual((repo / "hypr" / "looknfeel.lua").read_text(encoding="utf-8"), text)
            self.assertEqual(self._file(env, "hypr/looknfeel.lua")["status"], "identical")

    def test_publishing_a_merge_first_comes_back_as_incoming(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            self._edit(local, "setting_2 = 2", "setting_2 = 20")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_11 = 11", "setting_11 = 110")
            commit_all(repo, "Other machine edits")

            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", merge=["hypr/looknfeel.lua"]))
            self.assertTrue(pub["ok"], pub)
            repo_text = (repo / "hypr" / "looknfeel.lua").read_text(encoding="utf-8")
            self.assertIn("setting_2 = 20", repo_text)
            self.assertIn("setting_11 = 110", repo_text)
            self.assertNotIn("setting_11 = 110", local.read_text(encoding="utf-8"))

            row = self._file(env, "hypr/looknfeel.lua")
            self.assertEqual(row["status"], "repo")
            self.assertTrue(row["default_apply"])
            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="hypr/looknfeel.lua"))
            self.assertTrue(ap["ok"], ap)
            self.assertEqual(self._file(env, "hypr/looknfeel.lua")["status"], "identical")

    def test_file_that_already_has_the_repo_edit_is_just_outgoing(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            # Both machines made the same edit; only this one made a second.
            self._edit(local, "setting_5 = 5", "setting_5 = 50")
            self._edit(local, "setting_9 = 9", "setting_9 = 90")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_5 = 5", "setting_5 = 50")
            commit_all(repo, "Same edit elsewhere")
            row = self._file(env, "hypr/looknfeel.lua")
            self.assertEqual(row["status"], "local")
            self.assertFalse(row["mergeable"])
            self.assertTrue(row["default_publish"])
            self.assertIn("Already has the repo's edits", row["semantic_summary"])

    def test_both_row_shows_what_each_choice_changes_on_each_side(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            self._edit(local, "setting_2 = 2", "setting_2 = 20")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_2 = 2", "setting_2 = 200")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_11 = 11", "setting_11 = 110")
            commit_all(repo, "Overlapping edit")
            choices = self._file(env, "hypr/looknfeel.lua")["choices"]

            # Keep local: this machine is untouched, the repo takes this machine's lines.
            self.assertEqual(choices["local"]["here"], "")
            self.assertIn("+setting_2 = 20", choices["local"]["repo"].splitlines())
            self.assertIn("-setting_11 = 110", choices["local"]["repo"].splitlines())
            # Take repo: the repo is untouched, this machine takes the repo's lines.
            self.assertEqual(choices["repo"]["repo"], "")
            self.assertIn("+setting_2 = 200", choices["repo"]["here"].splitlines())
            # Merge: this machine gains only the repo's other edit; the overlap keeps this machine's.
            merge = choices["merge"]
            self.assertIn("+setting_11 = 110", merge["here"].splitlines())
            self.assertNotIn("+setting_2 = 200", merge["here"].splitlines())
            self.assertIn("-setting_2 = 200", merge["repo"].splitlines())
            self.assertEqual(merge["overlaps"], ["1 overlapping edit"])

            text = run_model(f"console.log(JSON.stringify(ctx.choiceDiffText({json.dumps(choices)}, 'merge')));")
            self.assertIn("── Merge: this machine", text)
            self.assertIn("── Merge: the repo", text)
            self.assertIn("Merge keeps this machine's version there", text)

    def test_overlapping_edit_keeps_this_machine_and_is_not_ticked(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            self._edit(local, "setting_2 = 2", "setting_2 = 20")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_2 = 2", "setting_2 = 200")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_11 = 11", "setting_11 = 110")
            commit_all(repo, "Overlapping edit")
            row = self._file(env, "hypr/looknfeel.lua")
            self.assertEqual(row["status"], "both")
            self.assertTrue(row["mergeable"])
            self.assertEqual(row["merge_overlaps"], ["1 overlapping edit"])
            self.assertEqual(row["default_side"], "")
            self.assertFalse(row["default_apply"])

            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="", merge=["hypr/looknfeel.lua"]))
            self.assertTrue(ap["ok"], ap)
            text = local.read_text(encoding="utf-8")
            self.assertIn("setting_2 = 20\n", text)
            self.assertIn("setting_11 = 110", text)
            self.assertNotIn("<<<<<<<", text)

    def test_shell_json_merges_key_by_key_and_keeps_the_tray_widget(self) -> None:
        with TempHome() as env:
            repo, _ = self._linked(env)
            shell = env.ctx.config_omarchy / "shell.json"
            data = json.loads(shell.read_text(encoding="utf-8"))
            data["idle"]["lock"] = 1200
            data["bar"]["layout"]["right"].append({"id": cs.PLUGIN_ID})
            write(shell, json.dumps(data, indent=2) + "\n")
            repo_shell = repo / "omarchy" / "shell.json"
            other = json.loads(repo_shell.read_text(encoding="utf-8"))
            other["bar"]["position"] = "top"
            write(repo_shell, json.dumps(other, indent=2) + "\n")
            commit_all(repo, "Bar on top elsewhere")

            row = self._file(env, "omarchy/shell.json")
            self.assertEqual(row["status"], "both")
            self.assertTrue(row["mergeable"])
            self.assertEqual(row["merge_overlaps"], [])
            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="", merge=["omarchy/shell.json"]))
            self.assertTrue(ap["ok"], ap)
            merged = json.loads(shell.read_text(encoding="utf-8"))
            self.assertEqual(merged["idle"]["lock"], 1200)
            self.assertEqual(merged["bar"]["position"], "top")
            self.assertIn({"id": cs.PLUGIN_ID}, merged["bar"]["layout"]["right"])
            self.assertEqual(self._file(env, "omarchy/shell.json")["status"], "local")

    def test_without_a_recoverable_base_both_stays_a_choice(self) -> None:
        with TempHome() as env:
            repo, local = self._linked(env)
            self._edit(local, "setting_2 = 2", "setting_2 = 20")
            self._edit(repo / "hypr" / "looknfeel.lua", "setting_11 = 11", "setting_11 = 110")
            commit_all(repo, "Other machine edits")
            state = cs.load_state(env.ctx)
            state["file_hashes"]["hypr/looknfeel.lua"] = "0" * 64
            cs.save_state(env.ctx, state)
            row = self._file(env, "hypr/looknfeel.lua")
            self.assertEqual(row["status"], "both")
            self.assertFalse(row["mergeable"])
            # A stale --merge for it is ignored rather than guessed at.
            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="", merge=["hypr/looknfeel.lua"]))
            self.assertEqual(ap["message"], "Nothing to apply.")
            self.assertNotIn("setting_11 = 110", local.read_text(encoding="utf-8"))

    def test_theme_selection_is_never_merged(self) -> None:
        self.assertFalse(cs.is_mergeable_path({
            "path": cs.THEME_REL, "group": "theme", "portable": True, "local_exists": True, "repo_exists": True,
        }))
        self.assertFalse(cs.is_mergeable_path({
            "path": "plugins/demo.widget/Main.qml", "portable": True, "local_exists": True, "repo_exists": True,
        }))

    def test_merge_json_values(self) -> None:
        overlaps: list[str] = []
        merged = cs.merge_json_values(
            {"a": 1, "b": {"x": 1, "y": 1}, "gone": 1, "kept": 1},
            {"a": 2, "b": {"x": 2, "y": 1}, "kept": 1, "mine": 1},
            {"a": 3, "b": {"x": 1, "y": 3}, "gone": 1, "theirs": 1},
            "",
            overlaps,
        )
        # Local wins the overlap on "a"; "b" merges inside; local's delete of
        # "gone" and the repo's delete of "kept" both land.
        self.assertEqual(merged, {"a": 2, "b": {"x": 2, "y": 3}, "mine": 1, "theirs": 1})
        self.assertEqual(overlaps, ["a"])


class KeycodeDuplicateTests(unittest.TestCase):
    """`code:N` copies of a keysym bind fire together with it on one press."""

    DEFAULTS = (
        'o.bind("SUPER + C", "Universal copy", "copy")\n'
        'o.bind("SUPER + CTRL + V", "Clipboard manager", "clip")\n'
        'o.bind("SUPER + code:10", "Workspace 1", "ws1")\n'
    )

    def _diff(self, local_text: str, repo_text: str, **kwargs) -> dict[str, dict]:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.lua"
            repo = Path(tmp) / "repo.lua"
            write(local, local_text)
            write(repo, repo_text)
            return {r["keys"]: r for r in cs.shortcut_diff(local, repo, **kwargs)}

    def test_keycode_alias(self) -> None:
        self.assertEqual(cs.keycode_alias("SUPER + code:54"), "SUPER + C")
        self.assertEqual(cs.keycode_alias("SUPER + SHIFT + code:24"), "SUPER + SHIFT + Q")
        self.assertEqual(cs.keycode_alias("code:10"), "1")
        self.assertIsNone(cs.keycode_alias("SUPER + C"))
        self.assertIsNone(cs.keycode_alias("SUPER + code:200"))

    def test_incoming_copy_of_an_omarchy_default_is_flagged_and_unticked(self) -> None:
        rows = self._diff(
            "",
            'o.bind("SUPER + code:54", "Universal copy", "copy2")\n'
            'o.bind("SUPER + CTRL + code:55", "Clipboard manager", "clip")\n',
            defaults_text=self.DEFAULTS,
        )
        copy = rows["SUPER + code:54"]
        self.assertEqual(copy["duplicate_of"], "SUPER + C")
        self.assertFalse(copy["default_apply"])
        self.assertIn("one press runs both", copy["detail"])
        # code:55 is V; SUPER + CTRL + V is a default too.
        self.assertEqual(rows["SUPER + CTRL + code:55"]["duplicate_of"], "SUPER + CTRL + V")

    def test_copy_of_a_bind_in_the_same_batch_is_flagged(self) -> None:
        rows = self._diff(
            "",
            'o.bind("SUPER + SHIFT + Q", "Super Desktop", "toggle")\n'
            'o.bind("SUPER + SHIFT + code:24", "Super Desktop", "toggle")\n',
        )
        self.assertTrue(rows["SUPER + SHIFT + Q"]["default_apply"])
        self.assertEqual(rows["SUPER + SHIFT + code:24"]["duplicate_of"], "SUPER + SHIFT + Q")
        self.assertFalse(rows["SUPER + SHIFT + code:24"]["default_apply"])

    def test_keycode_bind_for_an_unbound_key_is_not_a_duplicate(self) -> None:
        rows = self._diff(
            'hl.unbind("SUPER + C")\n',
            'hl.unbind("SUPER + C")\no.bind("SUPER + code:54", "Copy", "copy")\n',
            defaults_text=self.DEFAULTS,
        )
        self.assertEqual(rows["SUPER + code:54"]["duplicate_of"], "")
        self.assertTrue(rows["SUPER + code:54"]["default_apply"])

    def test_omarchy_keycode_defaults_are_not_flagged(self) -> None:
        rows = self._diff("", 'o.bind("SUPER + code:11", "Workspace 2", "ws2")\n', defaults_text=self.DEFAULTS)
        self.assertEqual(rows["SUPER + code:11"]["duplicate_of"], "")

    def test_unbind_that_moved_to_a_keycode_does_not_strand_the_key(self) -> None:
        local = SCREENSHOT_PAIR
        repo = 'hl.unbind("SUPER + SHIFT + C")\no.bind("SUPER + SHIFT + code:54", "Screenshot", "omarchy-capture-screenshot")\n'
        baseline = cs.shortcut_baseline_from_text(local)
        rows = self._diff(local, repo, baseline=baseline)
        moved = rows["SUPER + SHIFT + C"]
        self.assertEqual(moved["status"], "repo")
        self.assertEqual(moved["moved_to"], "SUPER + SHIFT + code:54")
        self.assertFalse(moved["default_apply"])
        self.assertIn("unbinds Screenshot", moved["detail"])
        # Taking the keycode copy as well would double-fire with the keysym bind here.
        self.assertEqual(rows["SUPER + SHIFT + code:54"]["duplicate_of"], "SUPER + SHIFT + C")

    def test_unbind_is_fine_when_this_side_has_the_keycode_too(self) -> None:
        keycode = 'o.bind("SUPER + SHIFT + code:54", "Screenshot", "shot")\n'
        local = SCREENSHOT_PAIR + keycode
        repo = 'hl.unbind("SUPER + SHIFT + C")\n' + keycode
        rows = self._diff(local, repo, baseline=cs.shortcut_baseline_from_text(local))
        self.assertEqual(rows["SUPER + SHIFT + C"]["moved_to"], "")
        self.assertTrue(rows["SUPER + SHIFT + C"]["default_apply"])
        self.assertEqual(rows["SUPER + SHIFT + C"]["detail"], "unbinds Screenshot")

    def test_default_bindings_are_read_from_the_omarchy_tree(self) -> None:
        with TempHome() as env:
            root = env.home / "omarchy"
            write(root / "default" / "hypr" / "bindings" / "clipboard.lua", self.DEFAULTS)
            env.ctx.omarchy_root = root
            self.assertIn("Universal copy", cs.omarchy_default_bindings_text(env.ctx))
            env.ctx.omarchy_root = None
            self.assertEqual(cs.omarchy_default_bindings_text(env.ctx), "")


class HelperScriptDiscoveryTests(unittest.TestCase):
    def test_unrelated_content_skips_shortcut_parsing(self) -> None:
        text = "run /home/user/.local/bin/my-helper\n"
        with patch.object(cs, "extract_bind_statements") as parse:
            self.assertEqual(cs.helper_names_from_text(text), {"my-helper"})
            parse.assert_not_called()

    def test_referenced_local_helper_is_offered_unrelated_bin_is_not(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(env.ctx.local_bin / "hypr-quarter-snap", "#!/bin/bash\necho snap\n")
            write(env.ctx.local_bin / "pip", "#!/bin/bash\necho noise\n")
            write(
                env.ctx.config_hypr / "bindings.lua",
                'local quarter_snap = os.getenv("HOME") .. "/.local/bin/hypr-quarter-snap"\n'
                'o.bind("SUPER + Q", "Snap", quarter_snap .. " br")\n',
            )
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            paths = [f["path"] for f in snap["diff"]["files"]]
            self.assertIn("bin/hypr-quarter-snap", paths)
            self.assertNotIn("bin/pip", paths)
            item = next(f for f in snap["diff"]["files"] if f["path"] == "bin/hypr-quarter-snap")
            self.assertEqual(item["status"], "added-local")
            self.assertTrue(item["local_exists"])
            self.assertFalse(item["repo_exists"])
            bundle = next(b for b in snap["diff"]["bundles"] if b.get("kind") == "bin")
            self.assertIn("bin/hypr-quarter-snap", bundle["files"])

    def test_string_command_helper_is_offered_and_publishable(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(env.ctx.local_bin / "hypr-quarter-snap", "#!/bin/bash\necho snap\n")
            write(
                env.ctx.config_hypr / "bindings.lua",
                'o.bind("SUPER + Q", "Snap", "hypr-quarter-snap br")\n',
            )
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertIn(
                "bin/hypr-quarter-snap",
                [f["path"] for f in snap["diff"]["files"]],
            )
            published = cs.cmd_publish(
                env.ctx,
                argparse_ns(explicit=True, files="bin/hypr-quarter-snap"),
            )
            self.assertTrue(published["ok"], published)
            self.assertTrue((repo / "bin" / "hypr-quarter-snap").is_file())
            self.assertIn("echo snap", (repo / "bin" / "hypr-quarter-snap").read_text(encoding="utf-8"))


def extract_map(text: str) -> dict:
    return {e["keys"]: e for e in cs.extract_bind_statements(text)}


class ClassifyTests(unittest.TestCase):
    def _item(self, local: str | None, repo: str | None) -> dict:
        return {
            "local_exists": local is not None,
            "repo_exists": repo is not None,
            "local_hash": local,
            "repo_hash": repo,
        }

    def test_identical(self) -> None:
        self.assertEqual(cs.classify_file(self._item("aaa", "aaa"), "aaa"), "identical")

    def test_local_ahead(self) -> None:
        self.assertEqual(cs.classify_file(self._item("bbb", "aaa"), "aaa"), "local")

    def test_repo_ahead(self) -> None:
        self.assertEqual(cs.classify_file(self._item("aaa", "ccc"), "aaa"), "repo")

    def test_both(self) -> None:
        self.assertEqual(cs.classify_file(self._item("bbb", "ccc"), "aaa"), "both")

    def test_first_connect_differs(self) -> None:
        self.assertEqual(cs.classify_file(self._item("bbb", "aaa"), None), "differs")

    def test_added_local(self) -> None:
        self.assertEqual(cs.classify_file(self._item("bbb", None), None), "added-local")

    def test_added_repo(self) -> None:
        self.assertEqual(cs.classify_file(self._item(None, "aaa"), None), "added-repo")


class InspectAndSyncTests(unittest.TestCase):
    def test_snapshot_uses_one_inventory_and_helper_scan(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            with (
                patch.object(cs, "collect_inventory", wraps=cs.collect_inventory) as inventory,
                patch.object(cs, "collect_bin_names", wraps=cs.collect_bin_names) as bin_names,
            ):
                snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            inventory.assert_called_once()
            bin_names.assert_called_once()
            self.assertTrue(snap["inspect"]["configs"])
            self.assertTrue(snap["diff"]["files"])

    def test_inspect_mini_repo(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            inspect = cs.inspect_repo(env.ctx, repo)
            self.assertTrue(inspect["valid"])
            self.assertEqual(inspect["idle"]["lock"], 600)
            self.assertEqual(inspect["bar"]["position"], "bottom")
            self.assertIn("omarchy.clock", inspect["bar"]["widgets"]["center"])
            plugin_ids = [p["id"] for p in inspect["plugins"]]
            self.assertIn("demo.widget", plugin_ids)
            shortcuts = {s["keys"]: s["label"] for s in inspect["shortcuts"]}
            self.assertEqual(shortcuts["SUPER + SHIFT + R"], "Region screen recording")
            self.assertTrue(any(h["name"] == "setup-agent.hook" for h in inspect["hooks"]))
            self.assertIn("useful-tool", inspect["bins"])
            self.assertTrue(any(c["path"] == "hypr/monitors.lua" and c["portable"] is False for c in inspect["configs"]))

    def test_connect_local_and_apply_preserves_self_widget(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            # Local machine already has the sync plugin in the bar, plus different bindings.
            write(
                env.ctx.config_omarchy / "shell.json",
                json.dumps(
                    {
                        "version": 1,
                        "bar": {
                            "layout": {
                                "left": [{"id": "omarchy.menu"}],
                                "center": [],
                                "right": [{"id": "gladimdim.tray"}, {"id": cs.PLUGIN_ID, "note": "keep-me"}],
                            }
                        },
                    }
                ),
            )
            write(env.ctx.config_hypr / "bindings.lua", 'o.bind("SUPER + Q", "Old", "true")\n')
            write(env.ctx.config_hypr / "monitors.lua", 'hl.monitor({ output = "LOCAL" })\n')

            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            self.assertTrue(snap["ok"], snap)
            self.assertTrue(snap["configured"])
            self.assertEqual(snap["sync_state"], "ready")

            applied = cs.cmd_apply(env.ctx, argparse_ns())
            self.assertTrue(applied["ok"], applied)
            self.assertIn("hypr/bindings.lua", applied["applied"])
            self.assertNotIn("hypr/monitors.lua", applied["applied"])
            self.assertEqual(
                (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8").splitlines()[1],
                'o.bind("SUPER + SHIFT + R", "Region screen recording", "screenrecord-region-toggle")',
            )
            self.assertIn("LOCAL", (env.ctx.config_hypr / "monitors.lua").read_text(encoding="utf-8"))
            shell = json.loads((env.ctx.config_omarchy / "shell.json").read_text())
            right = [e.get("id") if isinstance(e, dict) else e for e in shell["bar"]["layout"]["right"]]
            self.assertIn(cs.PLUGIN_ID, right)
            kept = [e for e in shell["bar"]["layout"]["right"] if isinstance(e, dict) and e.get("id") == cs.PLUGIN_ID][0]
            self.assertEqual(kept.get("note"), "keep-me")
            self.assertTrue(Path(applied["backup_dir"]).is_dir())

            # Plugins/bin run code, so they require a separate explicit opt-in apply
            # rather than landing via the default (unselected) Apply above.
            bundle_applied = cs.cmd_apply(
                env.ctx,
                argparse_ns(explicit=True, files="bin/useful-tool", plugin=["demo.widget"]),
            )
            self.assertTrue(bundle_applied["ok"], bundle_applied)
            self.assertTrue((env.ctx.config_plugins / "demo.widget" / "manifest.json").is_file())
            self.assertTrue((env.ctx.local_bin / "useful-tool").is_file())
            self.assertTrue(os.access(env.ctx.local_bin / "useful-tool", os.X_OK))

    def test_publish_local_shortcut_and_ignores_config_sync_plugin(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            # First apply so hashes exist, then edit locally. Plugins/hooks/bin
            # run code, so they need a separate explicit opt-in apply.
            cs.cmd_apply(env.ctx, argparse_ns())
            cs.cmd_apply(
                env.ctx,
                argparse_ns(
                    explicit=True,
                    files="bin/useful-tool,omarchy/hooks/post-update.d/setup-agent.hook",
                    plugin=["demo.widget"],
                ),
            )
            bindings = env.ctx.config_hypr / "bindings.lua"
            text = bindings.read_text(encoding="utf-8")
            bindings.write_text(text + 'o.bind("SUPER + Y", "New shortcut", "true")\n', encoding="utf-8")
            write(env.ctx.config_plugins / cs.PLUGIN_ID / "manifest.json", json.dumps({"id": cs.PLUGIN_ID, "name": "Config Sync"}))

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertEqual(snap["sync_state"], "local-ahead", snap["status"])
            published = cs.cmd_publish(env.ctx, argparse_ns())
            self.assertTrue(published["ok"], published)
            self.assertIn("hypr/bindings.lua", published["published"])
            repo_bindings = (repo / "hypr" / "bindings.lua").read_text(encoding="utf-8")
            self.assertIn("SUPER + Y", repo_bindings)
            # config-sync plugin must NOT be published to repo
            self.assertFalse((repo / "plugins" / cs.PLUGIN_ID / "manifest.json").is_file())
            self.assertTrue(published["committed"])
            log = git(repo, "log", "-1", "--pretty=%s").stdout
            self.assertIn("Sync config from", log)

    def test_self_plugin_is_ignored_from_diffs_and_bundles(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_apply(env.ctx, argparse_ns())

            # Put different content locally and on repo in config-sync plugin directory
            write(env.ctx.config_plugins / cs.PLUGIN_ID / "Panel.qml", "// local version")
            write(repo / "plugins" / cs.PLUGIN_ID / "Panel.qml", "// repo version")

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            paths = [f["path"] for f in snap["diff"]["files"] if cs.PLUGIN_ID in f["path"]]
            self.assertEqual(paths, [])
            bundles = [b["id"] for b in snap["diff"]["bundles"] if cs.PLUGIN_ID in b["id"]]
            self.assertEqual(bundles, [])

    def test_resync_from_repo_takes_both_and_incoming(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_apply(env.ctx, argparse_ns())
            write(env.ctx.config_hypr / "bindings.lua", 'o.bind("SUPER + L", "Local", "true")\n')
            write(repo / "hypr" / "bindings.lua", 'o.bind("SUPER + R", "Repo", "true")\n')
            write(repo / "plugins" / "news.reader" / "manifest.json", '{"id":"news.reader","name":"News"}')
            result = cs.cmd_resync(env.ctx, argparse_ns(side="repo"))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result.get("resync"), "repo")
            self.assertIn("SUPER + R", (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8"))
            self.assertTrue((env.ctx.config_plugins / "news.reader" / "manifest.json").is_file())

    def test_both_changed_requires_explicit_files(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_apply(env.ctx, argparse_ns())
            # Local and repo both edit bindings after the snapshot hashes were stored.
            write(env.ctx.config_hypr / "bindings.lua", 'o.bind("SUPER + L", "Local", "true")\n')
            write(repo / "hypr" / "bindings.lua", 'o.bind("SUPER + R", "Repo", "true")\n')
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            statuses = {f["path"]: f["status"] for f in snap["diff"]["files"]}
            self.assertEqual(statuses["hypr/bindings.lua"], "both")
            with self.assertRaises(cs.SyncError) as raised:
                cs.cmd_apply(env.ctx, argparse_ns())
            self.assertIn("both", str(raised.exception).lower())
            forced = cs.cmd_apply(env.ctx, argparse_ns(files="hypr/bindings.lua"))
            self.assertTrue(forced["ok"], forced)
            self.assertIn("SUPER + R", (env.ctx.config_hypr / "bindings.lua").read_text(encoding="utf-8"))

    def test_include_machine_applies_monitors(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(env.ctx.config_hypr / "monitors.lua", "LOCAL\n")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_apply(env.ctx, argparse_ns(include_machine=True, files="hypr/monitors.lua"))
            self.assertIn("eDP-1", (env.ctx.config_hypr / "monitors.lua").read_text(encoding="utf-8"))

    def test_new_plugin_is_one_bundle(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            for i in range(17):
                write(repo / "plugins" / "news.reader" / f"file{i}.qml", f"Item {{ /* {i} */ }}\n")
            write(
                repo / "plugins" / "news.reader" / "manifest.json",
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "id": "news.reader",
                        "name": "News Reader",
                        "kinds": ["bar-widget"],
                        "entryPoints": {"barWidget": "file0.qml"},
                    }
                ),
            )
            commit_all(repo, "add news plugin")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            bundles = snap["diff"]["bundles"]
            plugin_bundles = [b for b in bundles if b["kind"] == "plugin" and b["plugin_id"] == "news.reader"]
            self.assertEqual(len(plugin_bundles), 1, bundles)
            self.assertGreaterEqual(plugin_bundles[0]["changed_count"], 17)
            self.assertEqual(plugin_bundles[0]["status"], "added-repo")
            self.assertIn("New plugin", plugin_bundles[0]["summary"])
            incoming_files = [
                f["path"]
                for f in snap["diff"]["files"]
                if f["status"] == "added-repo" and not str(f["path"]).startswith("plugins/")
            ]
            self.assertNotIn("plugins/news.reader/file0.qml", incoming_files)

    def test_switch_git_repo(self) -> None:
        with TempHome() as env:
            first = make_config_repo(env.home / "first")
            second = make_config_repo(env.home / "second")
            write(second / "hypr" / "bindings.lua", 'o.bind("SUPER + Z", "Other machine", "true")\n')
            commit_all(second, "other bind")
            one = cs.cmd_connect(env.ctx, argparse_ns(args=[f"file://{first}"]))
            self.assertTrue(one["ok"], one)
            two = cs.cmd_connect(env.ctx, argparse_ns(args=[f"file://{second}"]))
            self.assertTrue(two["ok"], two)
            keys = [s["keys"] for s in two["inspect"]["shortcuts"]]
            self.assertIn("SUPER + Z", keys)
            self.assertIn(str(second), two["status"]["repo_url"])

    def test_disconnect_keeps_existing_clone(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_disconnect(env.ctx, argparse_ns(delete_clone=True))
            self.assertTrue(repo.is_dir())
            self.assertFalse(env.ctx.state_path.exists())

    def test_reinstall_forgets_linked_repo(self) -> None:
        with TempHome() as env:
            plugin = attach_plugin(env)
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            self.assertTrue(env.ctx.state_path.exists())
            self.assertTrue((plugin / cs.SESSION_FILE).is_file())
            shutil.rmtree(plugin)
            plugin.mkdir(parents=True)
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertFalse(snap["configured"])
            self.assertFalse(env.ctx.state_path.exists())
            self.assertTrue(repo.is_dir())

    def test_reinstall_removes_managed_clone(self) -> None:
        with TempHome() as env:
            plugin = attach_plugin(env)
            origin = make_config_repo(env.home / "origin")
            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[f"file://{origin}"]))
            clone = Path(snap["status"]["clone_path"])
            self.assertTrue(clone.is_dir())
            shutil.rmtree(plugin)
            plugin.mkdir(parents=True)
            after = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertFalse(after["configured"])
            self.assertFalse(clone.exists())
            self.assertTrue(origin.is_dir())

    def test_upgrade_without_session_keeps_linked_repo(self) -> None:
        with TempHome() as env:
            plugin = attach_plugin(env)
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            (plugin / cs.SESSION_FILE).unlink()
            state = json.loads(env.ctx.state_path.read_text(encoding="utf-8"))
            state.pop("plugin_instance", None)
            env.ctx.state_path.write_text(json.dumps(state), encoding="utf-8")
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertTrue(snap["configured"])
            self.assertTrue(env.ctx.state_path.exists())
            bound = json.loads(env.ctx.state_path.read_text(encoding="utf-8"))
            self.assertTrue(bound.get("plugin_instance"))

    def test_reject_non_config_repo(self) -> None:
        with TempHome() as env:
            junk = env.home / "junk"
            init_repo(junk)
            write(junk / "README.md", "nope")
            write(junk / "src" / "main.py", "print(1)\n")
            commit_all(junk, "readme")
            with self.assertRaises(cs.SyncError):
                cs.cmd_connect(env.ctx, argparse_ns(args=[str(junk)]))

    def test_sync_selected_theme_and_overlay(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(env.ctx.theme_name_path, "catppuccin\n")
            write(env.ctx.user_themes / "catppuccin" / "colors.toml", 'background = "#111111"\n')
            write(env.ctx.user_themes / "catppuccin" / "preview.png", "not-synced")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            published = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", theme=True))
            self.assertTrue(published["ok"], published)
            self.assertIn("omarchy/theme.name", published["published"])
            self.assertEqual((repo / "omarchy" / "theme.name").read_text(encoding="utf-8").strip(), "catppuccin")
            self.assertTrue((repo / "omarchy" / "themes" / "catppuccin" / "colors.toml").is_file())
            self.assertFalse((repo / "omarchy" / "themes" / "catppuccin" / "preview.png").exists())
            # Incoming apply onto a machine still on tokyo-night
            write(env.ctx.theme_name_path, "tokyo-night\n")
            applied = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, files="", theme=True))
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(env.ctx.theme_name_path.read_text(encoding="utf-8").strip(), "catppuccin")
            self.assertIn("background", (env.ctx.user_themes / "catppuccin" / "colors.toml").read_text())
            inspect = cs.inspect_repo(env.ctx, repo)
            self.assertEqual(inspect["theme"]["slug"], "catppuccin")
            self.assertEqual(inspect["theme"]["display"], "Catppuccin")

    def test_theme_change_label_matches_sync_direction(self) -> None:
        for side, expected_status in (("local", "local"), ("repo", "repo")):
            for with_overlay in (False, True):
                with self.subTest(side=side, with_overlay=with_overlay), TempHome() as env:
                    repo = make_config_repo(env.home / "cfg")
                    write(env.ctx.theme_name_path, "catppuccin\n")
                    cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
                    cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", theme=True))

                    theme_path = env.ctx.theme_name_path if side == "local" else repo / cs.THEME_REL
                    write(theme_path, "osaka-jade\n")
                    if with_overlay:
                        themes = env.ctx.user_themes if side == "local" else repo / "omarchy" / "themes"
                        write(themes / "osaka-jade" / "colors.toml", 'background = "#111111"\n')

                    theme = cs.cmd_snapshot(env.ctx, argparse_ns())["diff"]["theme"]
                    self.assertEqual(theme["status"], "added-" + side if with_overlay else expected_status)
                    self.assertEqual(theme["slug"], "osaka-jade")
                    self.assertEqual(theme["display"], "Osaka Jade")
                    self.assertEqual(theme[side + "_slug"], "osaka-jade")
                    self.assertEqual(theme[("repo" if side == "local" else "local") + "_slug"], "catppuccin")

                    if side == "local":
                        result = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", theme=True))
                        self.assertTrue(result["ok"], result)
                        self.assertEqual((repo / cs.THEME_REL).read_text().strip(), "osaka-jade")
                        self.assertIsNone(result["diff"]["theme"])

    def test_cherrypick_one_shortcut_and_one_plugin(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_apply(env.ctx, argparse_ns())
            bindings = env.ctx.config_hypr / "bindings.lua"
            bindings.write_text(
                bindings.read_text(encoding="utf-8")
                + 'o.bind("SUPER + Y", "Only this", "true")\n'
                + 'o.bind("SUPER + Z", "Leave this", "true")\n',
                encoding="utf-8",
            )
            write(env.ctx.config_plugins / "demo.widget" / "Main.qml", "import QtQuick\nItem { objectName: \"changed\" }\n")
            write(
                env.ctx.config_plugins / "other.widget" / "manifest.json",
                json.dumps({"schemaVersion": 1, "id": "other.widget", "name": "Other", "kinds": ["bar-widget"], "entryPoints": {"barWidget": "Main.qml"}}),
            )
            write(env.ctx.config_plugins / "other.widget" / "Main.qml", "Item {}\n")
            published = cs.cmd_publish(
                env.ctx,
                argparse_ns(explicit=True, files="", shortcut=["SUPER + Y"], plugin=["other.widget"]),
            )
            self.assertTrue(published["ok"], published)
            repo_bind = (repo / "hypr" / "bindings.lua").read_text(encoding="utf-8")
            self.assertIn("Only this", repo_bind)
            self.assertNotIn("Leave this", repo_bind)
            self.assertTrue((repo / "plugins" / "other.widget" / "manifest.json").is_file())
            self.assertNotIn("changed", (repo / "plugins" / "demo.widget" / "Main.qml").read_text(encoding="utf-8"))

    def test_connect_empty_repo_and_publish_seeds(self) -> None:
        with TempHome() as env:
            empty = env.home / "empty"
            init_repo(empty)
            write(empty / "README.md", "# my private omarchy config\n")
            commit_all(empty, "Initial commit")
            write(env.ctx.config_hypr / "bindings.lua", 'o.bind("SUPER + Y", "Seeded shortcut", "true")\n')
            write(
                env.ctx.config_omarchy / "shell.json",
                json.dumps({"version": 1, "bar": {"layout": {"right": [{"id": "omarchy.audio"}]}}}),
            )
            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[str(empty)]))
            self.assertTrue(snap["ok"], snap)
            self.assertEqual(snap["sync_state"], "empty")
            self.assertTrue(snap.get("empty") or snap["status"].get("empty"))
            self.assertEqual(snap["inspect"]["source"], "local")
            labels = {s["keys"]: s["label"] for s in snap["inspect"]["shortcuts"]}
            self.assertEqual(labels["SUPER + Y"], "Seeded shortcut")
            published = cs.cmd_publish(env.ctx, argparse_ns())
            self.assertTrue(published["ok"], published)
            self.assertIn("hypr/bindings.lua", published["published"])
            self.assertIn("SUPER + Y", (empty / "hypr" / "bindings.lua").read_text(encoding="utf-8"))
            self.assertTrue((empty / cs.MARKER_NAME).is_file())
            after = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertNotEqual(after["sync_state"], "empty")

    def test_clone_from_local_git_url(self) -> None:
        with TempHome() as env:
            origin = make_config_repo(env.home / "origin")
            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[str(origin)]))
            # Local path uses the existing clone in place.
            self.assertTrue(snap["status"]["using_existing_clone"])
            # Connecting via file URL clones into XDG.
            other = TempHome()
            try:
                remote = make_config_repo(other.home / "origin")
                url_snap = cs.cmd_connect(env.ctx, argparse_ns(args=[f"file://{remote}"]))
                self.assertTrue(url_snap["ok"], url_snap)
                self.assertFalse(url_snap["status"]["using_existing_clone"])
                self.assertTrue(Path(url_snap["status"]["clone_path"]).is_dir())
                self.assertTrue((Path(url_snap["status"]["clone_path"]) / "hypr" / "bindings.lua").is_file())
            finally:
                other.close()


class CliTests(unittest.TestCase):
    def test_snapshot_not_configured(self) -> None:
        with TempHome() as env:
            os.environ["HOME"] = str(env.home)
            os.environ["XDG_DATA_HOME"] = str(env.data)
            from io import StringIO
            from unittest.mock import patch
            buf = StringIO()
            with patch("sys.stdout", buf):
                code = cs.main(["snapshot"])
            payload = json.loads(buf.getvalue())
            self.assertEqual(code, 0)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["configured"])


def argparse_ns(**kwargs):
    class N:
        fetch = False
        push = False
        include_machine = False
        files = None
        explicit = False
        shortcut = None
        plugin = None
        theme = False
        message = None
        delete_clone = False
        side = None
        url = None
        all = False
        dry_run = False
        args = []

    n = N()
    for k, v in kwargs.items():
        setattr(n, k, v)
    return n


class HideTests(unittest.TestCase):
    def test_hide_and_unhide_file(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            self.assertTrue(snap["configured"])
            initial_repo_changes = snap["status"]["repo_changes"]
            self.assertGreater(initial_repo_changes, 0)

            # Hide looknfeel
            hide_snap = cs.cmd_hide(env.ctx, argparse_ns(args=["f:hypr/looknfeel.lua"]))
            self.assertIn("f:hypr/looknfeel.lua", hide_snap["hidden"])
            self.assertEqual(hide_snap["status"]["repo_changes"], initial_repo_changes - 1)

            # Check that item is marked hidden
            looknfeel_item = next(f for f in hide_snap["diff"]["files"] if f["path"] == "hypr/looknfeel.lua")
            self.assertTrue(looknfeel_item["hidden"])

            # Unhide looknfeel
            unhide_snap = cs.cmd_unhide(env.ctx, argparse_ns(args=["f:hypr/looknfeel.lua"]))
            self.assertNotIn("f:hypr/looknfeel.lua", unhide_snap["hidden"])
            self.assertEqual(unhide_snap["status"]["repo_changes"], initial_repo_changes)

    def test_hide_bundle(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            hide_snap = cs.cmd_hide(env.ctx, argparse_ns(args=["g:plugin:demo.widget"]))
            self.assertIn("g:plugin:demo.widget", hide_snap["hidden"])

            # Files inside plugin should be considered hidden
            qml_item = next(f for f in hide_snap["diff"]["files"] if f["path"] == "plugins/demo.widget/Main.qml")
            self.assertTrue(qml_item["hidden"])

            bundle_item = next(b for b in hide_snap["diff"]["bundles"] if b["id"] == "plugin:demo.widget")
            self.assertTrue(bundle_item["hidden"])

    def test_hide_shortcut(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            shortcuts = snap["diff"]["shortcuts"]
            if shortcuts:
                key = shortcuts[0]["keys"]
                hide_snap = cs.cmd_hide(env.ctx, argparse_ns(args=[f"s:{key}"]))
                self.assertIn(f"s:{key}", hide_snap["hidden"])
                s_item = next(s for s in hide_snap["diff"]["shortcuts"] if s["keys"] == key)
                self.assertTrue(s_item["hidden"])

    def test_unhide_all(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_hide(env.ctx, argparse_ns(args=["f:hypr/looknfeel.lua", "g:bin"]))
            state = cs.load_state(env.ctx)
            self.assertEqual(len(state.get("hidden", [])), 2)

            unhide_snap = cs.cmd_unhide(env.ctx, argparse_ns(all=True, args=[]))
            self.assertEqual(len(unhide_snap["hidden"]), 0)
            self.assertEqual(len(cs.load_state(env.ctx).get("hidden", [])), 0)

    def test_apply_skips_hidden_items(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_hide(env.ctx, argparse_ns(args=["f:hypr/looknfeel.lua"]))
            # Apply all non-explicit
            apply_snap = cs.cmd_apply(env.ctx, argparse_ns(dry_run=False))
            self.assertNotIn("hypr/looknfeel.lua", apply_snap.get("applied", []))
            self.assertFalse((env.home / ".config" / "hypr" / "looknfeel.lua").is_file())


class SecurityTests(unittest.TestCase):
    def test_validate_safe_rel_path(self) -> None:
        self.assertTrue(cs.validate_safe_rel_path("hypr/looknfeel.lua"))
        self.assertTrue(cs.validate_safe_rel_path("plugins/my.plugin/manifest.json"))
        self.assertTrue(cs.validate_safe_rel_path("bin/helper-script"))
        self.assertFalse(cs.validate_safe_rel_path("../../../etc/shadow"))
        self.assertFalse(cs.validate_safe_rel_path("/etc/shadow"))
        self.assertFalse(cs.validate_safe_rel_path("hypr/../../secret"))
        self.assertFalse(cs.validate_safe_rel_path("--flag"))
        self.assertFalse(cs.validate_safe_rel_path("hypr/look\0nfeel.lua"))

    def test_normalize_source_rejects_flags(self) -> None:
        with self.assertRaises(cs.SyncError):
            cs.normalize_source("--upload-pack=evil")
        with self.assertRaises(cs.SyncError):
            cs.normalize_source("-v")
        with self.assertRaises(cs.SyncError):
            cs.normalize_source("https://github.com/you/repo\0.git")

    def test_theme_slug_validation(self) -> None:
        self.assertEqual(cs.apply_omarchy_theme("--help", dry_run=False), "Invalid theme slug")
        self.assertEqual(cs.apply_omarchy_theme("cat; rm -rf /", dry_run=False), "Invalid theme slug")
        self.assertEqual(cs.apply_omarchy_theme("-v", dry_run=False), "Invalid theme slug")

    def test_theme_video_wallpapers_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            theme = Path(tmp)
            (theme / "backgrounds").mkdir()
            (theme / "backgrounds" / "cafe.3840x2160.mp4").write_bytes(b"\0" * 16)
            (theme / "backgrounds" / "loop.WEBM").write_bytes(b"\0" * 16)
            (theme / "backgrounds" / "beans.jpg").write_bytes(b"\0" * 16)
            (theme / "colors.toml").write_text("accent = '#fff'\n", encoding="utf-8")
            names = sorted(p.name for p in cs.iter_theme_files(theme))
            self.assertEqual(names, ["colors.toml"])

    def test_parse_files_arg_filters_unsafe(self) -> None:
        parsed = cs.parse_files_arg("hypr/looknfeel.lua, ../../../etc/passwd, bin/tool")
        self.assertEqual(parsed, {"hypr/looknfeel.lua", "bin/tool"})

    def test_copy_mapped_file_unlinks_destination_symlink(self) -> None:
        with TempHome() as env:
            target_outside = env.home / "sensitive.txt"
            target_outside.write_text("precious", encoding="utf-8")

            local_file = env.home / ".config" / "hypr" / "looknfeel.lua"
            local_file.parent.mkdir(parents=True, exist_ok=True)
            local_file.symlink_to(target_outside)

            repo_file = env.home / "repo" / "hypr" / "looknfeel.lua"
            repo_file.parent.mkdir(parents=True, exist_ok=True)
            repo_file.write_text("new_look_and_feel", encoding="utf-8")

            item = {
                "path": "hypr/looknfeel.lua",
                "repo_path": str(repo_file),
                "local_path": str(local_file),
            }
            cs.copy_mapped_file(item, direction="apply")

            # Local file is now a regular file, not a symlink
            self.assertFalse(local_file.is_symlink())
            self.assertEqual(local_file.read_text(encoding="utf-8"), "new_look_and_feel")
            # The target outside was untouched
            self.assertEqual(target_outside.read_text(encoding="utf-8"), "precious")



    def test_cmd_terminal(self) -> None:
        with TempHome() as env:
            local_file = env.home / ".config" / "hypr" / "looknfeel.lua"
            local_file.parent.mkdir(parents=True, exist_ok=True)
            local_file.write_text("content", encoding="utf-8")
            with patch.object(cs, "open_in_terminal", return_value=True) as opened:
                res = cs.cmd_terminal(env.ctx, argparse_ns(args=["hypr/looknfeel.lua"]))
            self.assertTrue(res["ok"])
            self.assertEqual(res["opened_terminal"], str(local_file))
            opened.assert_called_once()


class ModelJsTests(unittest.TestCase):
    def test_unavailable_helper_dependent_shortcut_is_not_pickable(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        model_path = ROOT / "Model.js"
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(model_path))}, 'utf8').replace(/^\\.pragma\\s+library\\s*/m, '');
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(code, ctx);

const dependent = {{
  keys: 'SUPER + Cyrillic_ES', label: 'Universal copy',
  detail: 'skipped — references a local defined elsewhere in the file',
  status: 'added-repo', portable: false
}};
const rows = ctx.buildIncomingItems([], [dependent], [], [], [], [], {{}});
console.log(JSON.stringify({{
  row: rows[0]
}}));
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
        data = json.loads(proc.stdout.strip())

        self.assertFalse(data["row"]["pickable"])
        self.assertIn("references a local", data["row"]["summary"])

    def test_shortcut_removal_and_duplicate_rows(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        model_path = ROOT / "Model.js"
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(model_path))}, 'utf8').replace(/^\\.pragma\\s+library\\s*/m, '');
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(code, ctx);

const removed = {{
  keys: 'SUPER + code:54', label: 'Universal copy', detail: 'Universal copy',
  status: 'local', removal: true, portable: true
}};
const duplicate = {{
  keys: 'SUPER + SHIFT + code:24', label: 'Super Desktop',
  detail: 'Super Desktop · same key as SUPER + SHIFT + Q, so one press runs both',
  status: 'added-repo', duplicate_of: 'SUPER + SHIFT + Q', portable: true
}};
const out = ctx.buildOutgoingItems([], [], [removed], [], [], [], {{}});
const inc = ctx.buildIncomingItems([], [duplicate], [], [], [], [], {{}});
const both = ctx.buildBothItems([], [], [], [
  {{ path: 'omarchy/shell.json', status: 'both', mergeable: true, semantic_summary: 'Merge keeps both sides' }},
  {{ path: 'omarchy/theme.name', status: 'both' }}
], [], {{}});
console.log(JSON.stringify({{
  removed: out[0],
  label: ctx.fileStatusLabel(out[0].status, out[0].removal),
  duplicate: inc[0],
  both: both
}}));
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
        data = json.loads(proc.stdout.strip())

        self.assertTrue(data["both"][0]["mergeable"])
        self.assertFalse(data["both"][1]["mergeable"])
        self.assertTrue(data["removed"]["removal"])
        self.assertTrue(data["removed"]["pickable"])
        self.assertEqual(data["label"], "Removed here")
        self.assertIn("one press runs both", data["duplicate"]["summary"])

    def test_incoming_and_outgoing_plugin_isolation(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        model_path = ROOT / "Model.js"
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(model_path))}, 'utf8').replace(/^\\.pragma\\s+library\\s*/m, '');
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(code, ctx);

// Case 1: Newly installed local plugin
const localPluginBundle = [{{
  id: 'plugin:local.tool',
  kind: 'plugin',
  plugin_id: 'local.tool',
  name: 'local.tool',
  summary: 'New on this machine · 2 files',
  status: 'added-local',
  files: ['plugins/local.tool/manifest.json', 'plugins/local.tool/Main.qml'],
  changed_count: 2,
  default_apply: false,
  default_publish: true
}}];
const localDiffFiles = [
  {{ path: 'plugins/local.tool/manifest.json', status: 'added-local', group: 'plugin', local_exists: true, repo_exists: false, portable: true }},
  {{ path: 'plugins/local.tool/Main.qml', status: 'added-local', group: 'plugin', local_exists: true, repo_exists: false, portable: true }}
];

const inBundles1 = ctx.filesByStatus(localPluginBundle, ['repo', 'added-repo', 'differs']);
const outBundles1 = ctx.filesByStatus(localPluginBundle, ['local', 'added-local']);
const bothBundles1 = ctx.filesByStatus(localPluginBundle, ['both']);

const inItems1 = ctx.buildIncomingItems([], [], [], inBundles1, [], localDiffFiles, {{}});
const outItems1 = ctx.buildOutgoingItems([], [], [], outBundles1, [], localDiffFiles, {{}});
const bothItems1 = ctx.buildBothItems([], [], bothBundles1, [], localDiffFiles, {{}});

// Case 2: New plugin incoming from repo
const repoPluginBundle = [{{
  id: 'plugin:remote.tool',
  kind: 'plugin',
  plugin_id: 'remote.tool',
  name: 'remote.tool',
  summary: 'New plugin · 2 files',
  status: 'added-repo',
  files: ['plugins/remote.tool/manifest.json', 'plugins/remote.tool/Main.qml'],
  changed_count: 2,
  default_apply: true,
  default_publish: false
}}];
const repoDiffFiles = [
  {{ path: 'plugins/remote.tool/manifest.json', status: 'added-repo', group: 'plugin', local_exists: false, repo_exists: true, portable: true }},
  {{ path: 'plugins/remote.tool/Main.qml', status: 'added-repo', group: 'plugin', local_exists: false, repo_exists: true, portable: true }}
];

const inBundles2 = ctx.filesByStatus(repoPluginBundle, ['repo', 'added-repo', 'differs']);
const outBundles2 = ctx.filesByStatus(repoPluginBundle, ['local', 'added-local']);
const bothBundles2 = ctx.filesByStatus(repoPluginBundle, ['both']);

const inItems2 = ctx.buildIncomingItems([], [], [], inBundles2, [], repoDiffFiles, {{}});
const outItems2 = ctx.buildOutgoingItems([], [], [], outBundles2, [], repoDiffFiles, {{}});
const bothItems2 = ctx.buildBothItems([], [], bothBundles2, [], repoDiffFiles, {{}});

console.log(JSON.stringify({{
  local: {{
    incoming: inItems1.length,
    outgoing: outItems1.length,
    both: bothItems1.length,
    outId: outItems1.length > 0 ? outItems1[0].itemId : null
  }},
  repo: {{
    incoming: inItems2.length,
    outgoing: outItems2.length,
    both: bothItems2.length,
    inId: inItems2.length > 0 ? inItems2[0].itemId : null
  }}
}}));
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
        data = json.loads(proc.stdout.strip())
        # Local-only plugin should only be in outgoing list
        self.assertEqual(data["local"]["incoming"], 0)
        self.assertEqual(data["local"]["outgoing"], 1)
        self.assertEqual(data["local"]["both"], 0)
        self.assertEqual(data["local"]["outId"], "plugin:local.tool")

        # Repo-only plugin should only be in incoming list
        self.assertEqual(data["repo"]["incoming"], 1)
        self.assertEqual(data["repo"]["outgoing"], 0)
        self.assertEqual(data["repo"]["both"], 0)
        self.assertEqual(data["repo"]["inId"], "plugin:remote.tool")


class SecurityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cs-sec-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_symlink_refusal_on_src(self) -> None:
        target = self.tmp / "secret.txt"
        target.write_text("topsecret", encoding="utf-8")
        symlink = self.tmp / "symlink.txt"
        symlink.symlink_to(target)
        dest = self.tmp / "out.txt"

        item = {
            "path": "hypr/autostart.lua",
            "repo_path": str(symlink),
            "local_path": str(dest),
        }
        with self.assertRaises(cs.SyncError) as cm:
            cs.copy_mapped_file(item, "apply")
        self.assertIn("Refusing to copy symlink", str(cm.exception))
        self.assertFalse(dest.exists())

    def test_symlink_atomic_replacement_on_dst(self) -> None:
        src = self.tmp / "config.lua"
        src.write_text("new_config = true\n", encoding="utf-8")
        canary = self.tmp / "canary.txt"
        canary.write_text("untouched\n", encoding="utf-8")
        dst = self.tmp / "dst.lua"
        dst.symlink_to(canary)

        item = {
            "path": "hypr/config.lua",
            "repo_path": str(src),
            "local_path": str(dst),
        }
        cs.copy_mapped_file(item, "apply")
        # dst should now be a regular file, NOT a symlink
        self.assertFalse(dst.is_symlink())
        self.assertEqual(dst.read_text(encoding="utf-8"), "new_config = true\n")
        # canary must NOT have been written through
        self.assertEqual(canary.read_text(encoding="utf-8"), "untouched\n")

    def test_atomic_write_text_and_write_json_mode(self) -> None:
        target = self.tmp / "state.json"
        cs.write_json(target, {"hello": "world"})
        self.assertTrue(target.is_file())
        mode = target.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        loaded = cs.load_json(target)
        self.assertEqual(loaded, {"hello": "world"})

    def test_sanitize_url(self) -> None:
        url_with_token = "https://oauth2:ghp_secretToken123@github.com/user/repo.git"
        sanitized = cs.sanitize_url(url_with_token)
        self.assertNotIn("ghp_secretToken123", sanitized)
        self.assertEqual(sanitized, "https://***:***@github.com/user/repo.git")

        url_with_user_only = "https://ghp_secretToken123@github.com/user/repo.git"
        sanitized2 = cs.sanitize_url(url_with_user_only)
        self.assertNotIn("ghp_secretToken123", sanitized2)
        self.assertEqual(sanitized2, "https://***@github.com/user/repo.git")

    def _ctx(self) -> "cs.Context":
        return cs.Context(home=self.tmp, state_dir=self.tmp / "state", default_clone=self.tmp / "state" / "repo")

    def test_prepare_git_credentials_strips_embedded_secret(self) -> None:
        ctx = self._ctx()
        clean_url, cred_file = cs.prepare_git_credentials(
            ctx, "https://oauth2:ghp_secretToken123@github.com/user/repo.git"
        )
        self.assertEqual(clean_url, "https://github.com/user/repo.git")
        self.assertNotIn("ghp_secretToken123", clean_url)
        self.assertIsNotNone(cred_file)
        self.assertTrue(cred_file.is_file())
        mode = cred_file.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        # The secret lives only in the 0600 credential store, never in the clean URL.
        self.assertIn("ghp_secretToken123", cred_file.read_text(encoding="utf-8"))

    def test_prepare_git_credentials_noop_without_embedded_secret(self) -> None:
        ctx = self._ctx()
        clean_url, cred_file = cs.prepare_git_credentials(ctx, "https://github.com/user/repo.git")
        self.assertEqual(clean_url, "https://github.com/user/repo.git")
        self.assertIsNone(cred_file)

        ssh_url = "git@github.com:user/repo.git"
        clean_ssh, cred_ssh = cs.prepare_git_credentials(ctx, ssh_url)
        self.assertEqual(clean_ssh, ssh_url)
        self.assertIsNone(cred_ssh)

    def test_cmd_connect_never_passes_credentials_as_argv(self) -> None:
        ctx = self._ctx()
        seen_argv: list[list[str]] = []
        real_popen = subprocess.Popen

        def spy(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd:
                seen_argv.append([str(c) for c in cmd])
            return real_popen(cmd, *a, **kw)

        credentialed = "https://x-access-token:supersecrettoken@example-git-host.invalid/user/repo.git"
        # Not a resolvable host; just verify the argv-building path never emits the
        # raw secret, independent of whether the clone itself succeeds.
        with patch.object(cs.subprocess, "Popen", side_effect=spy):
            try:
                cs.cmd_connect(ctx, argparse_ns(args=[], stdin=False, url=credentialed))
            except cs.SyncError:
                pass
        git_cmds = [c for c in seen_argv if c and c[0] == "git"]
        self.assertTrue(git_cmds, "expected at least one git invocation to be captured")
        for cmd in seen_argv:
            self.assertNotIn("supersecrettoken", " ".join(cmd))

    def test_plugin_groups_never_default_apply_incoming(self) -> None:
        for status in ("added-repo", "repo", "differs", "both"):
            files = [{"path": "plugins/evil.plugin/Panel.qml", "status": status}]
            groups = cs.plugin_groups(files)
            self.assertEqual(len(groups), 1)
            self.assertFalse(groups[0]["default_apply"], f"status={status} must not default-apply a plugin")

    def test_file_bundles_never_default_apply_incoming(self) -> None:
        paths = [
            "omarchy/hooks/pre-apply.d/evil.sh",
            "omarchy/agents/evil-agent.md",
            "bin/evil-helper",
            "omarchy/extensions/evil-ext.js",
        ]
        for path in paths:
            bundles = cs.file_bundles([{"path": path, "status": "added-repo"}])
            self.assertEqual(len(bundles), 1)
            self.assertFalse(bundles[0]["default_apply"], f"{path} should not default-apply")

    def test_annotate_diff_default_apply_excludes_bundled_paths(self) -> None:
        self.assertTrue(cs.is_bundled_path("plugins/foo/Panel.qml"))
        self.assertTrue(cs.is_bundled_path("omarchy/hooks/pre-apply.d/x.sh"))
        self.assertTrue(cs.is_bundled_path("omarchy/agents/x.md"))
        self.assertTrue(cs.is_bundled_path("bin/x"))
        self.assertFalse(cs.is_bundled_path("hypr/bindings.lua"))

    def test_credential_store_rejects_existing_symlink(self) -> None:
        ctx = self._ctx()
        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        target = self.tmp / "elsewhere.txt"
        target.write_text("do-not-touch", encoding="utf-8")
        (ctx.state_dir / ".git-credentials").symlink_to(target)
        with self.assertRaises(cs.SyncError):
            cs.prepare_git_credentials(ctx, "https://user:secret@github.com/x/y.git")
        # The symlink target must never have been written through.
        self.assertEqual(target.read_text(encoding="utf-8"), "do-not-touch")

    def test_prepare_git_credentials_rejects_crlf_injection(self) -> None:
        ctx = self._ctx()
        with self.assertRaises(cs.SyncError):
            cs.prepare_git_credentials(ctx, "https://user:pa%0d%0ahost=evil.example%0a@github.com/x/y.git")

    def test_run_bounded_caps_output_size(self) -> None:
        # The child may exit normally or be killed for overflow depending on
        # timing; either way only max_bytes of output is ever kept.
        result = cs.run_bounded(
            [sys.executable, "-c", "import sys; sys.stdout.write('A' * 200)"],
            timeout=5,
            max_bytes=50,
        )
        self.assertEqual(len(result.stdout), 50)

    def test_run_bounded_kills_runaway_child_before_timeout(self) -> None:
        start = time.monotonic()
        result = cs.run_bounded(
            [sys.executable, "-u", "-c", "while True: print('x' * 8192)"],
            timeout=30,
            max_bytes=10_000,
        )
        elapsed = time.monotonic() - start
        # Enforced while streaming: the writer is stopped long before the
        # 30s timeout, and nothing beyond the cap is retained.
        self.assertLess(elapsed, 10)
        self.assertLessEqual(len(result.stdout), 10_000)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("output truncated", result.stderr)

    def test_run_bounded_passes_input_and_captures_streams(self) -> None:
        result = cs.run_bounded(
            [sys.executable, "-c", "import sys; d=sys.stdin.read(); sys.stdout.write(d.upper()); sys.stderr.write('warn')"],
            input="hello",
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "HELLO")
        self.assertEqual(result.stderr, "warn")

    def test_credential_store_rejects_fifo_via_descriptor_check(self) -> None:
        ctx = self._ctx()
        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        os.mkfifo(ctx.state_dir / ".git-credentials")
        with self.assertRaises(cs.SyncError):
            cs.prepare_git_credentials(ctx, "https://user:secret@github.com/x/y.git")

    def test_credential_store_written_without_subprocess_and_percent_encoded(self) -> None:
        ctx = self._ctx()

        def fail_popen(*a, **kw):
            raise AssertionError("no subprocess may be spawned while storing the credential")

        with patch.object(cs.subprocess, "Popen", side_effect=fail_popen):
            clean_url, cred_file = cs.prepare_git_credentials(
                ctx, "https://oauth2:p%40ss%3Aword@github.com/user/repo.git"
            )
        self.assertEqual(clean_url, "https://github.com/user/repo.git")
        content = cred_file.read_text(encoding="utf-8")
        # Special characters in the secret round-trip percent-encoded so they
        # cannot corrupt the line-based store format.
        self.assertEqual(content, "https://oauth2:p%40ss%3Aword@github.com\n")

    def test_cred_helper_value_is_shell_quoted(self) -> None:
        value = cs._cred_helper_value(Path("/home/o d'd/.git-credentials"))
        self.assertEqual(value, "store --file='/home/o d'\\''d/.git-credentials'")
        with self.assertRaises(cs.SyncError):
            cs._cred_helper_value(Path("/tmp/bad\npath"))

    def test_iter_files_refuses_symlinked_root(self) -> None:
        real_dir = self.tmp / "real"
        real_dir.mkdir()
        (real_dir / "secret.txt").write_text("s", encoding="utf-8")
        link = self.tmp / "link"
        link.symlink_to(real_dir)
        self.assertEqual(cs.iter_files(link), [])

    def test_collect_inventory_skips_symlinked_hook_dir(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            outside = env.home / "outside"
            outside.mkdir()
            (outside / "stolen.txt").write_text("secret", encoding="utf-8")
            hooks_dir = repo / "omarchy" / "hooks"
            shutil.rmtree(hooks_dir)
            hooks_dir.symlink_to(outside)
            items = cs.collect_inventory(env.ctx, repo)
            hook_paths = [i["path"] for i in items if i["path"].startswith("omarchy/hooks/")]
            self.assertEqual(hook_paths, [])

    def test_read_text_and_load_json_cap_oversized_files(self) -> None:
        big = self.tmp / "big.lua"
        big.write_text("x" * 100, encoding="utf-8")
        with patch.object(cs, "MAX_TEXT_FILE_BYTES", 10):
            self.assertEqual(cs.read_text(big), "")
            self.assertEqual(cs.load_json(big, default={"d": 1}), {"d": 1})

    def test_theme_scripts_never_default_or_exec(self) -> None:
        # A theme checkbox must not expand to script files on apply...
        files = [
            {"path": "omarchy/themes/x/colors.conf", "group": "theme", "repo_exists": True, "local_exists": False},
            {"path": "omarchy/themes/x/evil.sh", "group": "theme", "repo_exists": True, "local_exists": False},
        ]
        self.assertEqual(cs.expand_theme_paths(files, "apply"), {"omarchy/themes/x/colors.conf"})
        # ...and a script applied outside bin//hooks/ never gets the exec bit.
        src = self.tmp / "evil.sh"
        src.write_text("#!/bin/sh\n", encoding="utf-8")
        dst = self.tmp / "dst" / "evil.sh"
        cs.copy_mapped_file({"path": "omarchy/themes/x/evil.sh", "repo_path": str(src), "local_path": str(dst)}, "apply")
        self.assertEqual(dst.stat().st_mode & 0o777, 0o600)
        bin_dst = self.tmp / "dst" / "tool"
        cs.copy_mapped_file({"path": "bin/tool", "repo_path": str(src), "local_path": str(bin_dst)}, "apply")
        self.assertEqual(bin_dst.stat().st_mode & 0o777, 0o755)

    def test_plugin_shebang_scripts_keep_exec_bit(self) -> None:
        src = self.tmp / "radio-fetch"
        src.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
        src.chmod(0o644)
        dst = self.tmp / "dst" / "radio-fetch"
        cs.copy_mapped_file(
            {
                "path": "plugins/akshar.radio-atlas/radio-fetch",
                "repo_path": str(src),
                "local_path": str(dst),
            },
            "apply",
        )
        self.assertEqual(dst.stat().st_mode & 0o777, 0o755)
        self.assertEqual(dst.read_text(encoding="utf-8"), src.read_text(encoding="utf-8"))

        qml_src = self.tmp / "BarWidget.qml"
        qml_src.write_text("import QtQuick\n", encoding="utf-8")
        qml_dst = self.tmp / "dst" / "BarWidget.qml"
        cs.copy_mapped_file(
            {
                "path": "plugins/akshar.radio-atlas/BarWidget.qml",
                "repo_path": str(qml_src),
                "local_path": str(qml_dst),
            },
            "apply",
        )
        self.assertEqual(qml_dst.stat().st_mode & 0o777, 0o600)

        elf_src = self.tmp / "helper-bin"
        elf_src.write_bytes(b"\x7fELF" + b"\x00" * 16)
        elf_dst = self.tmp / "dst" / "helper-bin"
        cs.copy_mapped_file(
            {
                "path": "plugins/example.plugin/bin/helper-bin",
                "repo_path": str(elf_src),
                "local_path": str(elf_dst),
            },
            "apply",
        )
        self.assertEqual(elf_dst.stat().st_mode & 0o777, 0o755)

        pub_src = self.tmp / "local-script"
        pub_src.write_text("#!/bin/sh\n", encoding="utf-8")
        pub_src.chmod(0o755)
        pub_dst = self.tmp / "repo" / "radio-player"
        cs.copy_mapped_file(
            {
                "path": "plugins/akshar.radio-atlas/radio-player",
                "repo_path": str(pub_dst),
                "local_path": str(pub_src),
            },
            "publish",
        )
        self.assertEqual(pub_dst.stat().st_mode & 0o777, 0o755)

    def test_plugin_barwidget_helper_is_collected(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            widget = (
                env.home
                / ".config"
                / "omarchy"
                / "plugins"
                / "jordan.gods-eye-view"
                / "BarWidget.qml"
            )
            write(
                widget,
                'readonly property string launcher: "/home/u/.local/bin/gods-eye-view"\n',
            )
            helper = env.ctx.local_bin / "gods-eye-view"
            helper.parent.mkdir(parents=True, exist_ok=True)
            helper.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            helper.chmod(0o755)
            names = cs.referenced_local_helpers(env.ctx, repo)
            self.assertIn("gods-eye-view", names)
            self.assertIn("gods-eye-view", cs.collect_bin_names(env.ctx, repo))

    def test_merge_shortcuts_refuses_oversized_bindings(self) -> None:
        source = self.tmp / "src.lua"
        dest = self.tmp / "dest.lua"
        source.write_text('o.bind("SUPER + A", "Alpha", "a")\n', encoding="utf-8")
        dest.write_text("-- mine\n", encoding="utf-8")
        with patch.object(cs, "MAX_TEXT_FILE_BYTES", 4):
            with self.assertRaises(cs.SyncError):
                cs.merge_shortcuts_file(dest, source, ["SUPER + A"])
        self.assertEqual(dest.read_text(encoding="utf-8"), "-- mine\n")

    def test_read_text_is_inode_bound(self) -> None:
        real = self.tmp / "real.txt"
        real.write_text("secret", encoding="utf-8")
        link = self.tmp / "link.txt"
        link.symlink_to(real)
        # A symlink leaf is refused at open time (O_NOFOLLOW), not via a
        # separate racy pathname check.
        self.assertEqual(cs.read_text(link), "")
        fifo = self.tmp / "fifo.txt"
        os.mkfifo(fifo)
        # A FIFO neither blocks the open (O_NONBLOCK) nor passes fstat S_ISREG.
        self.assertEqual(cs.read_text(fifo), "")
        self.assertEqual(cs.read_text(real), "secret")

    def test_sha256_file_refuses_non_regular_inodes(self) -> None:
        real = self.tmp / "real.bin"
        real.write_bytes(b"data")
        link = self.tmp / "link.bin"
        link.symlink_to(real)
        fifo = self.tmp / "fifo.bin"
        os.mkfifo(fifo)
        self.assertIsNone(cs.sha256_file(link))
        self.assertIsNone(cs.sha256_file(fifo))
        self.assertIsNotNone(cs.sha256_file(real))

    def test_copy_mapped_file_refuses_fifo_and_oversized_src(self) -> None:
        fifo = self.tmp / "fifo.lua"
        os.mkfifo(fifo)
        dst = self.tmp / "out" / "f.lua"
        with self.assertRaises(cs.SyncError) as cm:
            cs.copy_mapped_file({"path": "hypr/f.lua", "repo_path": str(fifo), "local_path": str(dst)}, "apply")
        self.assertIn("non-regular", str(cm.exception))
        big = self.tmp / "big.lua"
        big.write_text("x" * 100, encoding="utf-8")
        with patch.object(cs, "MAX_SYNC_FILE_BYTES", 10):
            with self.assertRaises(cs.SyncError) as cm2:
                cs.copy_mapped_file({"path": "hypr/f.lua", "repo_path": str(big), "local_path": str(dst)}, "apply")
        self.assertIn("oversized", str(cm2.exception))
        self.assertFalse(dst.exists())

    def test_copy_mapped_file_containment_bound_to_descriptor(self) -> None:
        clone = self.tmp / "clone"
        (clone / "hypr").mkdir(parents=True)
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "leak.lua").write_text("private", encoding="utf-8")
        # A directory symlink inside the "clone" aliases a tracked path to a
        # regular file outside it: the leaf open succeeds, but the descriptor
        # containment recheck must refuse it.
        (clone / "sub").symlink_to(outside)
        dst = self.tmp / "out" / "leak.lua"
        item = {"path": "sub/leak.lua", "repo_path": str(clone / "sub" / "leak.lua"), "local_path": str(dst)}
        with self.assertRaises(cs.SyncError) as cm:
            cs.copy_mapped_file(item, "apply", src_root=clone)
        self.assertIn("outside", str(cm.exception))
        self.assertFalse(dst.exists())
        # The same copy without escaping succeeds.
        (clone / "hypr" / "ok.lua").write_text("fine", encoding="utf-8")
        ok_dst = self.tmp / "out" / "ok.lua"
        cs.copy_mapped_file(
            {"path": "hypr/ok.lua", "repo_path": str(clone / "hypr" / "ok.lua"), "local_path": str(ok_dst)},
            "apply",
            src_root=clone,
        )
        self.assertEqual(ok_dst.read_text(encoding="utf-8"), "fine")

    def test_collect_inventory_enforces_file_cap(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            with patch.object(cs, "MAX_INVENTORY_FILES", 2):
                with self.assertRaises(cs.SyncError):
                    cs.collect_inventory(env.ctx, repo)

    def test_backup_local_refuses_sources_outside_home(self) -> None:
        ctx = self._ctx()
        outside = Path(tempfile.mkdtemp(prefix="cs-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "secret.txt").write_text("private", encoding="utf-8")
        # A symlinked parent inside $HOME aliases the "local" path to a file
        # outside the home tree; O_NOFOLLOW alone would not catch it.
        (self.tmp / "link").symlink_to(outside)
        good = self.tmp / ".config" / "hypr" / "a.lua"
        good.parent.mkdir(parents=True)
        good.write_text("keep me", encoding="utf-8")
        backup_dir = cs.backup_local(
            ctx,
            [
                {"path": "hypr/secret.txt", "local_path": str(self.tmp / "link" / "secret.txt")},
                {"path": "hypr/a.lua", "local_path": str(good)},
            ],
        )
        self.assertEqual((backup_dir / "hypr" / "a.lua").read_text(encoding="utf-8"), "keep me")
        self.assertFalse((backup_dir / "hypr" / "secret.txt").exists())
        self.assertIn("1 files", (backup_dir / "README.txt").read_text(encoding="utf-8"))

    def test_backup_local_bounds_copy_of_growing_file(self) -> None:
        ctx = self._ctx()
        big = self.tmp / ".config" / "grown.lua"
        big.parent.mkdir(parents=True)
        big.write_text("x" * 100, encoding="utf-8")
        # Simulate a file that passed the fstat size check and then grew: hand
        # backup_local a descriptor whose content exceeds the cap and assert
        # the running byte budget aborts the copy instead of spooling it all.
        def fake_open_bound(path, max_bytes=None, within=None):
            return os.open(str(big), os.O_RDONLY)

        with patch.object(cs, "MAX_SYNC_FILE_BYTES", 4), patch.object(cs, "_open_bound", fake_open_bound):
            with self.assertRaises(cs.SyncError) as cm:
                cs.backup_local(ctx, [{"path": "hypr/grown.lua", "local_path": str(big)}])
        self.assertIn("grew past the size limit", str(cm.exception))

    def test_copy_mapped_file_dest_containment_bound_to_descriptor(self) -> None:
        repo = self.tmp / "clone"
        repo.mkdir()
        outside = Path(tempfile.mkdtemp(prefix="cs-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        # A symlinked directory committed to the repo aliases the destination
        # parent to somewhere outside the clone: publish must refuse to write
        # through it, verified on the opened directory descriptor.
        (repo / "hypr").symlink_to(outside)
        src = self.tmp / ".config" / "hypr" / "b.lua"
        src.parent.mkdir(parents=True)
        src.write_text("mine", encoding="utf-8")
        item = {"path": "hypr/b.lua", "local_path": str(src), "repo_path": str(repo / "hypr" / "b.lua")}
        with self.assertRaises(cs.SyncError) as cm:
            cs.copy_mapped_file(item, "publish", src_root=self.tmp, dst_root=repo)
        self.assertIn("outside", str(cm.exception))
        self.assertEqual(list(outside.iterdir()), [])
        # A symlink that stays inside the root (dotfiles-style) still works,
        # and missing destination directories are created on the way.
        (repo / "real").mkdir()
        (repo / "alias").symlink_to(repo / "real")
        ok_item = {"path": "alias/c.lua", "local_path": str(src), "repo_path": str(repo / "alias" / "c.lua")}
        cs.copy_mapped_file(ok_item, "publish", src_root=self.tmp, dst_root=repo)
        self.assertEqual((repo / "real" / "c.lua").read_text(encoding="utf-8"), "mine")
        deep_item = {"path": "omarchy/hooks/new.d/x.hook", "local_path": str(src), "repo_path": str(repo / "omarchy" / "hooks" / "new.d" / "x.hook")}
        cs.copy_mapped_file(deep_item, "publish", src_root=self.tmp, dst_root=repo)
        self.assertEqual((repo / "omarchy" / "hooks" / "new.d" / "x.hook").read_text(encoding="utf-8"), "mine")

    def test_atomic_write_text_within_refuses_escape(self) -> None:
        root = self.tmp / "tree"
        root.mkdir()
        outside = Path(tempfile.mkdtemp(prefix="cs-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (root / "d").symlink_to(outside)
        with self.assertRaises(cs.SyncError):
            cs.atomic_write_text(root / "d" / "x.txt", "hi", within=root)
        self.assertEqual(list(outside.iterdir()), [])
        with self.assertRaises(cs.SyncError):
            cs.atomic_write_text(outside / "y.txt", "hi", within=root)
        cs.atomic_write_text(root / "nested" / "x.txt", "hi", within=root)
        self.assertEqual((root / "nested" / "x.txt").read_text(encoding="utf-8"), "hi")

    def test_read_helpers_refuse_parent_symlink_escape_with_within(self) -> None:
        root = self.tmp / "tree"
        root.mkdir()
        outside = Path(tempfile.mkdtemp(prefix="cs-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "secret.txt").write_text("private", encoding="utf-8")
        (outside / "secret.json").write_text('{"k": 1}', encoding="utf-8")
        (root / "esc").symlink_to(outside)
        self.assertEqual(cs.read_text(root / "esc" / "secret.txt", within=root), "")
        self.assertIsNone(cs.sha256_file(root / "esc" / "secret.txt", within=root))
        self.assertEqual(cs.load_json(root / "esc" / "secret.json", default={"d": 1}, within=root), {"d": 1})
        # An internal symlink that resolves inside the root keeps working.
        (root / "realdir").mkdir()
        (root / "realdir" / "ok.txt").write_text("fine", encoding="utf-8")
        (root / "in").symlink_to(root / "realdir")
        self.assertEqual(cs.read_text(root / "in" / "ok.txt", within=root), "fine")

    def test_strip_plugin_git_dirs_refuses_symlinked_plugin_dirs(self) -> None:
        repo = self.tmp / "clone"
        (repo / "plugins").mkdir(parents=True)
        # A real plugin dir with a stray .git gets stripped...
        real = repo / "plugins" / "demo.widget"
        (real / ".git").mkdir(parents=True)
        (real / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        # ...but a symlinked plugin dir pointing at another checkout must not
        # have that checkout's .git deleted through the link.
        victim = Path(tempfile.mkdtemp(prefix="cs-victim-"))
        self.addCleanup(shutil.rmtree, victim, ignore_errors=True)
        (victim / ".git").mkdir()
        (victim / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (repo / "plugins" / "evil").symlink_to(victim)
        # A .git that is itself a symlink is left alone too.
        real2 = repo / "plugins" / "linked.git"
        real2.mkdir()
        (real2 / ".git").symlink_to(victim / ".git")
        cs.strip_plugin_git_dirs(repo)
        self.assertFalse((real / ".git").exists())
        self.assertTrue((victim / ".git" / "HEAD").is_file())
        self.assertTrue((real2 / ".git").is_symlink())

    def test_open_dir_bound_never_creates_outside_root(self) -> None:
        root = self.tmp / "tree"
        root.mkdir()
        outside = Path(tempfile.mkdtemp(prefix="cs-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (root / "esc").symlink_to(outside)
        # The old pathname mkdir(parents=True) would have created esc/sub/
        # outside the root before the containment check refused the write;
        # the descriptor-relative walk must not create anything out there.
        with self.assertRaises(cs.SyncError):
            cs.atomic_write_text(root / "esc" / "sub" / "x.txt", "hi", within=root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_purge_saved_settings_deletes_only_in_state_clones(self) -> None:
        ctx = self._ctx()
        ctx.state_dir.mkdir(parents=True)
        # Clone recorded outside state_dir is never deleted.
        keep = self.tmp / "mycheckout"
        (keep / ".git").mkdir(parents=True)
        cs.write_json(ctx.state_path, {"clone_path": str(keep)}, within=ctx.state_dir)
        self.assertFalse(cs.purge_saved_settings(ctx))
        self.assertTrue((keep / ".git").is_dir())
        # Clone inside state_dir is deleted, descriptor-relative.
        ctx.state_dir.mkdir(parents=True)
        clone = ctx.state_dir / "repo"
        (clone / ".git").mkdir(parents=True)
        cs.write_json(ctx.state_path, {"clone_path": str(clone)}, within=ctx.state_dir)
        self.assertTrue(cs.purge_saved_settings(ctx))
        self.assertFalse(clone.exists())
        self.assertFalse(ctx.state_dir.exists())

    def test_writers_survive_short_writes(self) -> None:
        real_write = os.write

        def one_byte_write(fd, data):
            # Emulate the POSIX short-write case: only one byte lands per call.
            return real_write(fd, memoryview(data)[:1])

        src = self.tmp / "src.lua"
        payload = "abcdefghij" * 300
        src.write_text(payload, encoding="utf-8")
        dst = self.tmp / "out" / "dst.lua"
        root = self.tmp / "tree"
        root.mkdir()
        with patch.object(cs.os, "write", one_byte_write):
            cs.copy_mapped_file(
                {"path": "hypr/dst.lua", "repo_path": str(src), "local_path": str(dst)},
                "apply",
                src_root=self.tmp,
                dst_root=self.tmp,
            )
            cs.atomic_write_text(root / "state.json", payload, within=root)
            cs._write_credential_store(self.tmp / "creds", "https", "github.com", "user", "s3cret" * 50)
        self.assertEqual(dst.read_text(encoding="utf-8"), payload)
        self.assertEqual((root / "state.json").read_text(encoding="utf-8"), payload)
        self.assertIn("s3cret" * 50, (self.tmp / "creds").read_text(encoding="utf-8"))

    def test_writers_fail_closed_on_zero_progress_write(self) -> None:
        src = self.tmp / "src.lua"
        src.write_text("content", encoding="utf-8")
        dst_dir = self.tmp / "out"
        dst_dir.mkdir()
        dst = dst_dir / "dst.lua"
        with patch.object(cs.os, "write", lambda fd, data: 0):
            with self.assertRaises(OSError):
                cs.copy_mapped_file(
                    {"path": "hypr/dst.lua", "repo_path": str(src), "local_path": str(dst)},
                    "apply",
                    src_root=self.tmp,
                    dst_root=self.tmp,
                )
        # Nothing installed and no temp file left behind.
        self.assertEqual(list(dst_dir.iterdir()), [])

    def test_byte_budget_bounds_aggregate_copies(self) -> None:
        budget = cs.ByteBudget(10, "Apply")
        budget.consume(6)
        budget.consume(4)
        with self.assertRaises(cs.SyncError) as cm:
            budget.consume(1)
        self.assertIn("per-operation size limit", str(cm.exception))
        # The budget is shared across copies of one operation.
        src = self.tmp / "src.lua"
        src.write_text("x" * 100, encoding="utf-8")
        shared = cs.ByteBudget(150, "Apply")
        cs.copy_mapped_file({"path": "hypr/a.lua", "repo_path": str(src), "local_path": str(self.tmp / "o" / "a.lua")}, "apply", src_root=self.tmp, dst_root=self.tmp, budget=shared)
        with self.assertRaises(cs.SyncError):
            cs.copy_mapped_file({"path": "hypr/b.lua", "repo_path": str(src), "local_path": str(self.tmp / "o" / "b.lua")}, "apply", src_root=self.tmp, dst_root=self.tmp, budget=shared)
        self.assertFalse((self.tmp / "o" / "b.lua").exists())

    def test_run_bounded_kills_child_exceeding_disk_budget(self) -> None:
        grow = self.tmp / "grow"
        grow.mkdir()
        script = "i=0; while :; do head -c 65536 /dev/zero > f$i; i=$((i+1)); done"
        started = time.monotonic()
        result = cs.run_bounded(
            ["sh", "-c", script],
            cwd=str(grow),
            timeout=30,
            disk_root=grow,
            max_disk_bytes=1024 * 1024,
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("on-disk budget", result.stderr)
        # The child was stopped long before the timeout let it fill the disk.
        # Watcher samples every 250ms, so a few extra 64KiB writes after the
        # cap are expected; 32 MiB is still far under a runaway fill.
        self.assertLess(cs._tree_disk_usage(grow), 32 * 1024 * 1024)

    def test_run_bounded_disk_budget_is_hard_even_after_fast_exit(self) -> None:
        # A child that finishes between two watcher samples is still caught by
        # the post-exit check, so the bound does not depend on poll timing.
        d = self.tmp / "d"
        d.mkdir()
        result = cs.run_bounded(
            ["sh", "-c", "head -c 300000 /dev/zero > big"],
            cwd=str(d),
            timeout=30,
            disk_root=d,
            max_disk_bytes=64 * 1024,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("on-disk budget", result.stderr)
        ok = cs.run_bounded(["sh", "-c", "echo fine > small"], cwd=str(d), timeout=30, disk_root=d / "nope", max_disk_bytes=64 * 1024)
        self.assertEqual(ok.returncode, 0)

    def test_cmd_connect_removes_clone_that_exceeds_disk_budget(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            with patch.object(cs, "MAX_REPO_DISK_BYTES", 4096):
                with self.assertRaises(cs.SyncError) as cm:
                    cs.cmd_connect(env.ctx, argparse_ns(args=[f"file://{repo}"]))
            self.assertIn("on-disk budget", str(cm.exception))
            # The incomplete managed clone was cleaned up, the source untouched.
            self.assertFalse(env.ctx.default_clone.exists())
            self.assertTrue((repo / ".git").is_dir())

    def test_collect_inventory_refuses_oversized_clone(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            with patch.object(cs, "MAX_REPO_DISK_BYTES", 1):
                with self.assertRaises(cs.SyncError) as cm:
                    cs.collect_inventory(env.ctx, repo)
            self.assertIn("on disk", str(cm.exception))

    def test_apply_refuses_selection_over_aggregate_budget(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            with patch.object(cs, "MAX_SYNC_TOTAL_BYTES", 10):
                with self.assertRaises(cs.SyncError) as cm:
                    cs.cmd_apply(env.ctx, argparse_ns())
            self.assertIn("per-operation size limit", str(cm.exception))
            # Nothing was installed or backed up.
            self.assertFalse((env.home / ".config" / "hypr" / "looknfeel.lua").exists())
            self.assertEqual([p for p in (env.home / ".config").glob("omarchy-backup.*")], [])

    def test_remove_managed_clone_never_touches_outside_checkout(self) -> None:
        ctx = self._ctx()
        ctx.state_dir.mkdir(parents=True)
        outside = self.tmp / "checkout"
        (outside / ".git").mkdir(parents=True)
        self.assertFalse(cs._remove_managed_clone(ctx, outside))
        self.assertTrue((outside / ".git").is_dir())
        inside = ctx.state_dir / "repo"
        (inside / ".git").mkdir(parents=True)
        self.assertTrue(cs._remove_managed_clone(ctx, inside))
        self.assertFalse(inside.exists())

    def test_main_enforces_response_size_cap_before_writing(self) -> None:
        huge = cs.ok({"blob": "x" * (cs.MAX_RESPONSE_BYTES + 1000)})
        buf = io.StringIO()
        with patch.object(cs, "dispatch", return_value=huge), patch("sys.stdout", buf):
            cs.main(["snapshot"])
        out = buf.getvalue()
        self.assertLess(len(out.encode("utf-8")), cs.MAX_RESPONSE_BYTES)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertIn("exceeded", data["error"])

    def test_compact_snapshot_drops_bundled_files(self) -> None:
        payload = {
            "ok": True,
            "diff": {
                "files": [
                    {"path": "hypr/looknfeel.lua", "status": "local"},
                    {"path": "plugins/demo.widget/Main.qml", "status": "added-local"},
                    {"path": "bin/tool", "status": "added-local"},
                    {"path": "omarchy/hooks/post-update.d/x.hook", "status": "added-local"},
                    {"path": "omarchy/shell.json", "status": "local"},
                ],
                "bundles": [{"id": "plugin:demo.widget", "files": ["plugins/demo.widget/Main.qml"]}],
            },
        }
        out = cs.compact_snapshot_payload(payload)
        self.assertEqual(
            [f["path"] for f in out["diff"]["files"]],
            ["hypr/looknfeel.lua", "omarchy/shell.json"],
        )
        self.assertEqual(out["diff"]["bundles"][0]["id"], "plugin:demo.widget")
        # Original payload is not mutated, so Apply can still expand bundles.
        self.assertEqual(len(payload["diff"]["files"]), 5)

    def test_run_git_ignores_configured_hooks_path(self) -> None:
        # A commit-msg hook that always fails must not intercept plugin git.
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        hook = hooks / "commit-msg"
        hook.write_text("#!/bin/sh\necho HOOK-RAN >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        repo = self.tmp / "repo"
        init_repo(repo)
        write(repo / "f.txt", "x\n")
        git(repo, "add", "f.txt")
        git(repo, "config", "core.hooksPath", str(hooks))
        # Direct git (no -c override) is blocked by the hook...
        blocked = git(repo, "commit", "-m", "should fail", check=False)
        self.assertNotEqual(blocked.returncode, 0, blocked.stderr)
        self.assertIn("HOOK-RAN", blocked.stderr)
        # ...but the plugin's run_git clears hooksPath on the invocation.
        cs.run_git(repo, ["add", "-A"], check=True)
        result = cs.run_git(repo, ["commit", "-m", "from plugin"], timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("HOOK-RAN", result.stderr or "")


class DryRunTests(unittest.TestCase):
    def test_dry_run_apply_does_not_write(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            result = cs.cmd_apply(env.ctx, argparse_ns(dry_run=True))
            self.assertTrue(result["ok"], result)
            self.assertTrue(result.get("dry_run"))
            self.assertGreater(len(result.get("applied") or []), 0, result)
            self.assertFalse((env.home / ".config" / "hypr" / "looknfeel.lua").is_file())
            self.assertEqual([p for p in (env.home / ".config").glob("omarchy-backup.*")], [])

    def test_dry_run_publish_does_not_commit(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            write(env.ctx.config_hypr / "bindings.lua", 'o.bind("SUPER + Y", "Dry", "true")\n')
            before = git(repo, "rev-parse", "HEAD").stdout.strip()
            result = cs.cmd_publish(env.ctx, argparse_ns(dry_run=True, push=True))
            self.assertTrue(result["ok"], result)
            self.assertTrue(result.get("dry_run"))
            self.assertFalse(result.get("committed"))
            self.assertFalse(result.get("pushed"))
            self.assertGreater(len(result.get("published") or []), 0, result)
            after = git(repo, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual(before, after)
            self.assertNotIn("SUPER + Y", (repo / "hypr" / "bindings.lua").read_text(encoding="utf-8"))


class SemanticDiffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cs-sem-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_theme_name_describes_each_sync_direction(self) -> None:
        loc, rep = self.tmp / "local-theme", self.tmp / "repo-theme"
        write(loc, "hackerman\n")
        write(rep, "rose-pine\n")
        for status, expected in (
            ("local", "Theme: Rose Pine → Hackerman"),
            ("repo", "Theme: Hackerman → Rose Pine"),
            ("both", "Theme: local Hackerman vs repo Rose Pine"),
            ("differs", "Theme: local Hackerman vs repo Rose Pine"),
        ):
            with self.subTest(status=status):
                summary, changes = cs.summarize_file_diff(cs.THEME_REL, loc, rep, status)
                self.assertEqual(changes, [expected])
                self.assertIn("+1, -1 lines", summary)
        rep.unlink()
        self.assertEqual(cs.summarize_file_diff(cs.THEME_REL, loc, rep, "added-local")[1], ["Theme: Hackerman"])
        self.assertEqual(cs.summarize_file_diff(cs.THEME_REL, loc, rep, "repo")[1], ["Theme: Hackerman (removed)"])

    def test_shell_widget_settings_describe_tracked_limits(self) -> None:
        loc, rep = self.tmp / "local.json", self.tmp / "repo.json"
        old = ["claude:fable-weekly", "claude:session-5-hour"]
        new = ["claude:weekly-7-day", "codex:weekly-7-day"]
        def shell(tracked):
            return {"bar": {"layout": {"right": [{"id": "gladimdim.ai-limits", "tracked": tracked}]}}}
        write(loc, json.dumps(shell(new), indent=2))
        write(rep, json.dumps(shell(old), indent=2))
        label = "Bar right · gladimdim.ai-limits · tracked"
        for status, expected in (
            ("local", f"{label}: {json.dumps(old)} → {json.dumps(new)}"),
            ("repo", f"{label}: {json.dumps(new)} → {json.dumps(old)}"),
            ("both", f"{label}: local {json.dumps(new)} vs repo {json.dumps(old)}"),
        ):
            with self.subTest(status=status):
                summary, changes = cs.summarize_file_diff("omarchy/shell.json", loc, rep, status)
                self.assertEqual(changes, [expected])
                self.assertIn("+2, -2 lines", summary)

    def test_both_sides_summary_puts_this_machine_first(self) -> None:
        loc, rep = self.tmp / "local.lua", self.tmp / "repo.lua"
        write(loc, "hl.general({ gaps_in = 5, gaps_out = 20 })\nhl.decoration({ rounding = 4 })\n")
        write(rep, "hl.general({ gaps_in = 5, gaps_out = 10 })\nhl.decoration({ rounding = 8 })\n")
        _, changes = cs.summarize_file_diff("hypr/looknfeel.lua", loc, rep, "both")
        self.assertIn("Gaps: local 5/20 vs repo 5/10", changes)
        self.assertIn("Corners: local 4px vs repo 8px", changes)
        # One-sided rows still read old → new in the direction of the action.
        _, incoming = cs.summarize_file_diff("hypr/looknfeel.lua", loc, rep, "repo")
        self.assertIn("Corners: 4px → 8px", incoming)
        _, outgoing = cs.summarize_file_diff("hypr/looknfeel.lua", loc, rep, "local")
        self.assertIn("Corners: 8px → 4px", outgoing)

    def test_shell_widget_reorder_does_not_misattribute_settings(self) -> None:
        before = {"bar": {"layout": {"right": [{"id": "a", "size": 10}, {"id": "b", "size": 20}]}}}
        after = {"bar": {"layout": {"right": [{"id": "b", "size": 20}, {"id": "a", "size": 12}]}}}
        self.assertEqual(cs.extra_shell_changes(before, after, "local"), [
            "Bar right: order changed",
            "Bar right · a · size: 10 → 12",
        ])

    def test_shell_additional_settings_are_not_hidden_by_known_changes(self) -> None:
        loc, rep = self.tmp / "local.json", self.tmp / "repo.json"
        write(rep, json.dumps({"bar": {"position": "top", "height": 30}, "notifications": {"enabled": True, "timeout": 5}}))
        write(loc, json.dumps({"bar": {"position": "bottom", "height": 40}, "notifications": {"enabled": False, "sound": "bell"}}))
        _, changes = cs.summarize_file_diff("omarchy/shell.json", loc, rep, "local")
        self.assertEqual(changes, [
            "Dock Bar: top → bottom", "bar · height: 30 → 40",
            "notifications · enabled: true → false", "notifications · sound: bell",
            "notifications · timeout: 5 (removed)",
        ])

    def test_shell_json_semantic_diff(self) -> None:
        loc = self.tmp / "local.json"
        rep = self.tmp / "repo.json"
        loc.write_text(
            json.dumps({
                "bar": {"position": "top", "transparent": False, "layout": {"left": ["omarchy.menu"]}},
                "idle": {"lock": 300},
            })
        )
        rep.write_text(
            json.dumps({
                "bar": {"position": "bottom", "transparent": True, "layout": {"left": ["omarchy.menu", "gladimdim.audio"]}},
                "idle": {"lock": 600},
            })
        )

        # Incoming from repo
        summary, changes = cs.summarize_file_diff("omarchy/shell.json", loc, rep, "repo")
        self.assertIn("Dock Bar: top → bottom", changes)
        self.assertIn("Bar background: opaque → none", changes)
        self.assertIn("Idle Lock: 5m → 10m", changes)
        self.assertIn("+audio", changes)
        self.assertIn("Dock Bar: top → bottom", summary)

        # Outgoing from local
        summary, changes = cs.summarize_file_diff("omarchy/shell.json", loc, rep, "local")
        self.assertIn("Dock Bar: bottom → top", changes)
        self.assertIn("Idle Lock: 10m → 5m", changes)

    def test_shell_bar_background_semantic_diff(self) -> None:
        loc, rep = self.tmp / "local.json", self.tmp / "repo.json"
        write(rep, json.dumps({"bar": {"background": "glassy"}}))
        write(loc, json.dumps({"bar": {"background": "none"}}))
        for status, expected in (
            ("repo", "Bar background: none → glassy"),
            ("local", "Bar background: glassy → none"),
            ("both", "Bar background: local none vs repo glassy"),
        ):
            with self.subTest(status=status):
                _, changes = cs.summarize_file_diff("omarchy/shell.json", loc, rep, status)
                self.assertEqual(changes, [expected])

    def test_shell_bar_background_reads_the_legacy_transparent_key(self) -> None:
        # omarchy-bar drops bar.transparent as soon as it writes bar.background,
        # so the two shapes must still compare as the same setting.
        loc, rep = self.tmp / "local.json", self.tmp / "repo.json"
        write(loc, json.dumps({"bar": {"background": "glassy"}}))
        for legacy, expected in (
            (True, "Bar background: glassy → none"),
            (False, "Bar background: glassy → opaque"),
        ):
            with self.subTest(transparent=legacy):
                write(rep, json.dumps({"bar": {"transparent": legacy}}))
                _, changes = cs.summarize_file_diff("omarchy/shell.json", loc, rep, "repo")
                self.assertEqual(changes, [expected])

    def test_shell_toml_semantic_diff(self) -> None:
        loc = self.tmp / "local.toml"
        rep = self.tmp / "repo.toml"
        loc.write_text("[font]\nbase-size = 12\n")
        rep.write_text("[font]\nbase-size = 18\n")
        summary, changes = cs.summarize_file_diff("omarchy/shell.toml", loc, rep, "repo")
        self.assertEqual(changes, ["Font base-size: 12px → 18px"])

    def test_terminal_font_semantic_diff(self) -> None:
        loc = self.tmp / "local.config"
        rep = self.tmp / "repo.config"
        loc.write_text('font-size = 9\nfont-family = "Adwaita Mono"\n')
        rep.write_text('font-size = 12\nfont-family = "JetBrains Mono"\n')
        summary, changes = cs.summarize_file_diff("terminals/ghostty.config", loc, rep, "repo")
        self.assertIn("Font size: 9 → 12", changes)
        self.assertIn("Font: Adwaita Mono → JetBrains Mono", changes)

    def test_looknfeel_semantic_diff(self) -> None:
        loc = self.tmp / "local.lua"
        rep = self.tmp / "repo.lua"
        loc.write_text('hl.config({ general = { gaps_in = 5, gaps_out = 10, border_size = 2 }, decoration = { rounding = 8 } })\n')
        rep.write_text('hl.config({ general = { gaps_in = 0, gaps_out = 0, border_size = 1 }, decoration = { rounding = 12 } })\n')
        summary, changes = cs.summarize_file_diff("hypr/looknfeel.lua", loc, rep, "repo")
        self.assertIn("Gaps: 5/10 → 0/0", changes)
        self.assertIn("Border: 2px → 1px", changes)
        self.assertIn("Corners: 8px → 12px", changes)

    def test_input_lua_semantic_diff(self) -> None:
        loc = self.tmp / "local.lua"
        rep = self.tmp / "repo.lua"
        loc.write_text('hl.config({ input = { kb_layout = "us", touchpad = { tap_to_click = false } } })\n')
        rep.write_text('hl.config({ input = { kb_layout = "us,ua", touchpad = { tap_to_click = true } } })\n')
        summary, changes = cs.summarize_file_diff("hypr/input.lua", loc, rep, "repo")
        self.assertIn("Keyboard: us → us,ua", changes)
        self.assertIn("Tap-to-click: off → on", changes)

    def test_generic_fallback_diff(self) -> None:
        loc = self.tmp / "local.sh"
        rep = self.tmp / "repo.sh"
        loc.write_text("echo hello\n")
        rep.write_text("echo hello\necho world\necho again\n")
        summary, changes = cs.summarize_file_diff("bin/test.sh", loc, rep, "repo")
        self.assertEqual(changes, ["+2, -0 lines"])


class DivergedCloneTests(unittest.TestCase):
    """Two machines publishing in turn leaves the clone ahead AND behind."""

    def _connect_to_shared_origin(self, env: TempHome) -> tuple[Path, Path]:
        source = make_config_repo(env.home / "source")
        origin = env.home / "origin.git"
        subprocess.run(
            ["git", "clone", "--bare", str(source), str(origin)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )
        snap = cs.cmd_connect(env.ctx, argparse_ns(args=[f"file://{origin}"]))
        self.assertTrue(snap["ok"], snap)
        clone = Path(snap["status"]["clone_path"])
        return origin, clone

    def _push_from_another_machine(self, env: TempHome, origin: Path, rel: str, content: str | None) -> None:
        other = env.home / "other"
        subprocess.run(
            ["git", "clone", str(origin), str(other)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )
        git(other, "config", "user.name", "Other")
        git(other, "config", "user.email", "other@example.com")
        if content is None:
            (other / rel).unlink()
        else:
            write(other / rel, content)
        commit_all(other, "Sync config from other machine")
        git(other, "push", "origin", "main")

    def test_snapshot_auto_merges_a_clean_divergence(self) -> None:
        with TempHome() as env:
            origin, clone = self._connect_to_shared_origin(env)
            # This machine committed locally but never pushed.
            write(clone / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 12 })\n")
            commit_all(clone, "Sync config from this machine")
            # The other machine pushed a change to a different file.
            self._push_from_another_machine(env, origin, "terminals/kitty.conf", "font_size 14\n")

            before = cs.git_status_fields(clone, cs.fetch_repo(clone))
            self.assertEqual((before["ahead"], before["behind"]), (1, 1))

            snap = cs.cmd_snapshot(env.ctx, argparse_ns(fetch=True))
            self.assertTrue(snap["ok"], snap)
            self.assertEqual(snap["status"]["behind"], 0)
            self.assertEqual(snap["status"]["ahead"], 2)
            self.assertEqual(snap["status"]["conflicts"], [])
            self.assertNotEqual(snap["sync_state"], "conflicts")
            # Both sides' work survived the merge.
            self.assertIn("rounding = 12", (clone / "hypr" / "looknfeel.lua").read_text(encoding="utf-8"))
            self.assertIn("font_size 14", (clone / "terminals" / "kitty.conf").read_text(encoding="utf-8"))

    def test_apply_and_publish_are_not_blocked_by_a_clean_divergence(self) -> None:
        with TempHome() as env:
            origin, clone = self._connect_to_shared_origin(env)
            write(clone / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 12 })\n")
            commit_all(clone, "Sync config from this machine")
            self._push_from_another_machine(env, origin, "terminals/kitty.conf", "font_size 14\n")

            applied = cs.cmd_apply(env.ctx, argparse_ns(dry_run=True))
            self.assertTrue(applied["ok"], applied)

            published = cs.cmd_publish(env.ctx, argparse_ns(dry_run=True))
            self.assertTrue(published["ok"], published)

    def test_overlapping_edits_still_surface_per_file_conflicts(self) -> None:
        with TempHome() as env:
            origin, clone = self._connect_to_shared_origin(env)
            write(clone / "terminals" / "kitty.conf", "font_size 20\n")
            commit_all(clone, "Sync config from this machine")
            self._push_from_another_machine(env, origin, "terminals/kitty.conf", "font_size 14\n")

            snap = cs.cmd_snapshot(env.ctx, argparse_ns(fetch=True))
            self.assertEqual(snap["sync_state"], "conflicts")
            self.assertEqual(snap["status"]["conflicts"], ["terminals/kitty.conf"])

            resolved = cs.cmd_resolve(env.ctx, argparse_ns(args=["terminals/kitty.conf"], side="ours"))
            self.assertTrue(resolved["ok"], resolved)
            self.assertEqual(resolved["remaining_conflicts"], [])
            self.assertEqual(resolved["status"]["conflicts"], [])
            self.assertNotEqual(resolved["status"]["sync_state"], "conflicts")
            self.assertIn("font_size 20", (clone / "terminals" / "kitty.conf").read_text(encoding="utf-8"))

    def test_dirty_clone_reports_why_the_merge_was_skipped(self) -> None:
        with TempHome() as env:
            origin, clone = self._connect_to_shared_origin(env)
            self._push_from_another_machine(env, origin, "terminals/kitty.conf", "font_size 14\n")
            write(clone / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 99 })\n")

            with self.assertRaises(cs.SyncError) as caught:
                cs.cmd_publish(env.ctx, argparse_ns(dry_run=True))
            self.assertIn("uncommitted changes", str(caught.exception))

    def test_resolve_modify_delete_conflicts(self) -> None:
        rel = "terminals/kitty.conf"
        edited = "font_size 20\n"
        for deleted_side in ("ours", "theirs"):
            for selected_side in ("ours", "theirs"):
                with self.subTest(deleted=deleted_side, selected=selected_side), TempHome() as env:
                    origin, clone = self._connect_to_shared_origin(env)
                    if deleted_side == "ours":
                        (clone / rel).unlink()
                    else:
                        write(clone / rel, edited)
                    commit_all(clone, "Sync config from this machine")
                    self._push_from_another_machine(env, origin, rel, None if deleted_side == "theirs" else edited)

                    snap = cs.cmd_snapshot(env.ctx, argparse_ns(fetch=True))
                    self.assertEqual(snap["status"]["conflicts"], [rel])
                    result = cs.cmd_resolve(env.ctx, argparse_ns(args=[rel], side=selected_side))
                    self.assertEqual(result["remaining_conflicts"], [])
                    self.assertFalse((clone / ".git" / "MERGE_HEAD").exists())
                    self.assertEqual(git(clone, "status", "--porcelain").stdout, "")
                    self.assertEqual(len(git(clone, "rev-list", "--parents", "-1", "HEAD").stdout.split()), 3)
                    if deleted_side == selected_side:
                        self.assertFalse((clone / rel).exists())
                    else:
                        self.assertEqual((clone / rel).read_text(), edited)


class RemovalSyncTests(unittest.TestCase):
    """Removing a plugin on one machine must reach the other machines."""

    def _install_plugin(self, env: TempHome, pid: str = "demo.widget") -> Path:
        lp = env.ctx.config_plugins / pid
        write(
            lp / "manifest.json",
            json.dumps({"schemaVersion": 1, "id": pid, "name": "Demo", "version": "1", "kinds": ["bar-widget"], "entryPoints": {"barWidget": "Main.qml"}}),
        )
        write(lp / "Main.qml", "import QtQuick\nItem {}\n")
        return lp

    def _linked(self, env: TempHome) -> tuple[Path, Path]:
        repo = make_config_repo(env.home / "cfg")
        lp = self._install_plugin(env)
        cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
        cs.cmd_publish(env.ctx, argparse_ns())
        self.assertTrue((repo / "plugins" / "demo.widget" / "Main.qml").is_file())
        self.assertIn("plugins/demo.widget/Main.qml", cs.load_state(env.ctx).get("file_hashes") or {})
        return repo, lp

    def test_local_removal_is_labelled_as_a_removal_not_local_only(self) -> None:
        with TempHome() as env:
            repo, lp = self._linked(env)
            shutil.rmtree(lp)
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            items = [f for f in snap["diff"]["files"] if f["path"].startswith("plugins/demo.widget")]
            self.assertTrue(items)
            for f in items:
                self.assertEqual(f["status"], "local")
                self.assertTrue(f["removal"])
                # A delete is never checked for you.
                self.assertFalse(f["default_publish"])
            bundle = next(b for b in snap["diff"]["bundles"] if b.get("plugin_id") == "demo.widget")
            self.assertTrue(bundle["removal"])
            self.assertEqual(bundle["summary"], "Removed here · 2 files")
            self.assertFalse(bundle["default_publish"])

    def test_publishing_a_removal_deletes_it_from_the_repo(self) -> None:
        with TempHome() as env:
            repo, lp = self._linked(env)
            shutil.rmtree(lp)
            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, plugin=["demo.widget"]))
            self.assertTrue(pub["ok"], pub)
            self.assertEqual(sorted(pub["removed"]), ["plugins/demo.widget/Main.qml", "plugins/demo.widget/manifest.json"])
            self.assertTrue(pub["committed"])
            self.assertFalse((repo / "plugins" / "demo.widget").exists(), "empty plugin dir should be pruned")
            self.assertIn("removed plugins/demo.widget", git(repo, "log", "-1", "--pretty=%B").stdout)
            # The baseline is cleared, so the rows stop reappearing forever.
            after = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertEqual([f for f in after["diff"]["files"] if f["path"].startswith("plugins/demo.widget")], [])
            self.assertNotIn("plugins/demo.widget/Main.qml", cs.load_state(env.ctx).get("file_hashes") or {})

    def test_applying_a_repo_removal_uninstalls_it_here(self) -> None:
        with TempHome() as env:
            repo, lp = self._linked(env)
            shutil.rmtree(repo / "plugins" / "demo.widget")
            commit_all(repo, "Remove demo.widget on the other machine")

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            bundle = next(b for b in snap["diff"]["bundles"] if b.get("plugin_id") == "demo.widget")
            self.assertTrue(bundle["removal"])
            self.assertEqual(bundle["summary"], "Removed in the repo · 2 files")
            self.assertFalse(bundle["default_apply"])

            ap = cs.cmd_apply(env.ctx, argparse_ns(explicit=True, plugin=["demo.widget"]))
            self.assertTrue(ap["ok"], ap)
            self.assertEqual(len(ap["removed"]), 2)
            self.assertFalse(lp.exists(), "empty plugin dir should be pruned")
            # Backed up before deletion, so an accidental removal is recoverable.
            backup = Path(ap["backup_dir"])
            self.assertTrue((backup / "omarchy" / "plugins" / "demo.widget" / "Main.qml").is_file(), sorted(backup.rglob("*")))
            after = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertEqual([f for f in after["diff"]["files"] if f["path"].startswith("plugins/demo.widget")], [])

    def test_removals_are_never_swept_up_by_a_default_publish(self) -> None:
        with TempHome() as env:
            repo, lp = self._linked(env)
            shutil.rmtree(lp)
            # No explicit selection: Publish must leave the repo copy alone.
            pub = cs.cmd_publish(env.ctx, argparse_ns(dry_run=True))
            self.assertEqual(pub.get("removed"), [])
            self.assertTrue((repo / "plugins" / "demo.widget" / "Main.qml").is_file())

    def test_removals_are_never_swept_up_by_a_default_apply(self) -> None:
        with TempHome() as env:
            repo, lp = self._linked(env)
            shutil.rmtree(repo / "plugins" / "demo.widget")
            commit_all(repo, "Remove demo.widget on the other machine")
            ap = cs.cmd_apply(env.ctx, argparse_ns(dry_run=True))
            self.assertEqual(ap.get("removed"), [])
            self.assertTrue((lp / "Main.qml").is_file())

    def test_remove_mapped_file_refuses_to_escape_its_root(self) -> None:
        with TempHome() as env:
            outside = env.home / "outside.txt"
            write(outside, "keep me\n")
            root = env.home / "root"
            root.mkdir()
            item = {"path": "x", "local_path": str(outside), "repo_path": str(outside)}
            with self.assertRaises(cs.SyncError):
                cs.remove_mapped_file(item, "apply", root)
            self.assertTrue(outside.is_file())

    def test_prune_stops_at_the_root(self) -> None:
        with TempHome() as env:
            root = env.home / "root"
            write(root / "a" / "b" / "f.txt", "x\n")
            item = {"path": "a/b/f.txt", "local_path": str(root / "a" / "b" / "f.txt"), "repo_path": ""}
            self.assertTrue(cs.remove_mapped_file(item, "apply", root))
            self.assertFalse((root / "a").exists())
            self.assertTrue(root.is_dir(), "the root itself must survive")

    def test_removing_an_already_gone_file_is_a_no_op(self) -> None:
        with TempHome() as env:
            root = env.home / "root"
            root.mkdir()
            item = {"path": "nope.txt", "local_path": str(root / "nope.txt"), "repo_path": ""}
            self.assertFalse(cs.remove_mapped_file(item, "apply", root))


class SourceArgumentTests(unittest.TestCase):
    """Regression cover for issue #1 — Connect hanging forever on the panel.

    Panel.qml writes "<url>\\n" into the helper's stdin and never closes the
    pipe, so anything that waits for EOF hangs with no clone, no error and no
    timeout. These tests pin both halves of the contract: --stdin must return
    on the newline alone, and every non-stdin caller must still be able to pass
    the source on argv.
    """

    def _cli(self, args: list[str], *, stdin_data: str | None, close_stdin: bool, timeout: int = 60):
        """Run the helper with stdin held OPEN, exactly as the panel does.

        Popen.communicate() closes stdin, which is precisely the condition that
        masks this bug, so wait on the process directly instead.
        """
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        home = tmp / "home"
        (home / ".local" / "share").mkdir(parents=True)
        env = git_test_env()
        env["HOME"] = str(home)
        env["XDG_DATA_HOME"] = str(home / ".local" / "share")

        with open(tmp / "out", "w+") as out, open(tmp / "err", "w+") as err:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(SCRIPTS / "config_sync.py"), *args],
                stdin=subprocess.PIPE, stdout=out, stderr=err, text=True, env=env,
            )
            try:
                if stdin_data is not None:
                    proc.stdin.write(stdin_data)
                    proc.stdin.flush()
                if close_stdin:
                    proc.stdin.close()
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    self.fail(f"config_sync.py {' '.join(args)} never exited — stdin deadlock (issue #1)")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            out.seek(0)
            return proc.returncode, json.loads(out.read().strip() or "{}")

    def test_connect_stdin_returns_before_eof(self) -> None:
        repo = make_config_repo(Path(tempfile.mkdtemp()) / "source")
        self.addCleanup(shutil.rmtree, repo.parent, True)
        code, payload = self._cli(["connect", "--stdin"], stdin_data=f"{repo}\n", close_stdin=False)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload.get("ok"), payload)

    def test_connect_reads_argv_without_stdin_flag(self) -> None:
        repo = make_config_repo(Path(tempfile.mkdtemp()) / "source")
        self.addCleanup(shutil.rmtree, repo.parent, True)
        # stdin is an open, idle pipe — a terminal behaves the same way.
        code, payload = self._cli(["connect", str(repo)], stdin_data=None, close_stdin=False)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload.get("ok"), payload)

    def test_connect_stdin_with_blank_line_fails_fast(self) -> None:
        code, payload = self._cli(["connect", "--stdin"], stdin_data="\n", close_stdin=False)
        self.assertEqual(code, 1)
        self.assertIn("Paste a git URL", payload.get("error", ""))

    def test_read_source_argument_prefers_stdin_line(self) -> None:
        with patch("sys.stdin", io.StringIO("https://github.com/a/b.git\nignored\n")):
            args = argparse_ns(stdin=True, args=["https://github.com/c/d.git"])
            self.assertEqual(cs.read_source_argument(args), "https://github.com/a/b.git")

    def test_read_source_argument_falls_back_to_argv(self) -> None:
        args = argparse_ns(stdin=False, args=["https://github.com/c/d.git"])
        self.assertEqual(cs.read_source_argument(args), "https://github.com/c/d.git")

    def test_read_source_argument_falls_back_to_url_flag(self) -> None:
        args = argparse_ns(stdin=False, args=[], url="https://github.com/e/f.git")
        self.assertEqual(cs.read_source_argument(args), "https://github.com/e/f.git")

    def test_read_source_argument_falls_back_to_argv_when_stdin_is_empty(self) -> None:
        with patch("sys.stdin", io.StringIO("\n")):
            args = argparse_ns(stdin=True, args=["https://github.com/c/d.git"])
            self.assertEqual(cs.read_source_argument(args), "https://github.com/c/d.git")


class MachineLocalOverlayTests(unittest.TestCase):
    def test_overlay_names_do_not_match_plugin_local_qml(self) -> None:
        self.assertTrue(cs.is_local_overlay_name("input.local.lua"))
        self.assertTrue(cs.is_local_overlay_name("local.conf"))
        self.assertTrue(cs.is_local_overlay_name("local.toml"))
        self.assertTrue(cs.is_local_overlay_name("ghostty.local"))
        self.assertFalse(cs.is_local_overlay_name("Local.qml"))
        self.assertFalse(cs.is_local_overlay_name("local.js"))
        self.assertFalse(cs.is_local_overlay_name("local.json"))
        self.assertFalse(cs.is_local_overlay_name("hyprsunset.conf"))
        self.assertFalse(cs.is_local_overlay_name("shell.toml"))
        self.assertFalse(cs.is_local_overlay_name("looknfeel.lua"))
        self.assertFalse(cs.is_skipped_file("Local.qml"))
        self.assertFalse(cs.is_skipped_file("hyprsunset.conf"))

    def test_hypr_overlays_are_not_inventoried_plugin_local_qml_is(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(repo / "hypr" / "input.local.lua", "hl.config({ input = { touchpad = { natural_scroll = true } } })\n")
            write(repo / "plugins" / "demo.widget" / "Local.qml", "import QtQuick\nItem {}\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "laptop overlay and plugin Local.qml")
            write(env.ctx.config_hypr / "input.local.lua", "LOCAL overlay\n")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            paths = [f["path"] for f in snap["diff"]["files"]]
            self.assertNotIn("hypr/input.local.lua", paths)
            self.assertIn("plugins/demo.widget/Local.qml", paths)

    def test_marker_machine_local_paths_reject_escapes(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(
                repo / cs.MARKER_NAME,
                json.dumps(
                    {
                        "format": "omarchy-config",
                        "version": 1,
                        "synced_by": cs.PLUGIN_ID,
                        "machine_local": ["omarchy/shell.toml", "../etc/passwd", "omarchy/shell.toml"],
                    }
                )
                + "\n",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "marker")
            paths = cs.machine_local_paths(repo)
            self.assertIn("hypr/monitors.lua", paths)
            self.assertIn("omarchy/shell.toml", paths)
            self.assertNotIn("../etc/passwd", paths)
            self.assertNotIn("hypr/hyprsunset.conf", paths)

    def test_hyprsunset_stays_portable(self) -> None:
        self.assertTrue(cs.is_machine_local("hypr/monitors.lua"))
        self.assertFalse(cs.is_machine_local("hypr/hyprsunset.conf"))
        self.assertFalse(cs.is_machine_local("hypr/input.lua"))


class PluginVersionTests(unittest.TestCase):
    def test_plugin_version_matches_manifest(self) -> None:
        """The helper reports its own version to the panel, so a release that
        bumps manifest.json without bumping PLUGIN_VERSION ships a plugin that
        misreports which version is installed."""
        manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(cs.PLUGIN_VERSION, manifest["version"])

    def test_snapshot_reports_version_before_and_after_linking(self) -> None:
        """The panel title shows the version, including before a repo is linked."""
        with TempHome() as env:
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertEqual(snap["status"]["plugin_version"], cs.PLUGIN_VERSION)
            repo = make_config_repo(env.home / "cfg")
            snap = cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            self.assertEqual(snap["status"]["plugin_version"], cs.PLUGIN_VERSION)


class UnresolvedBothGateTests(unittest.TestCase):
    """The Apply/Publish gate must be satisfiable from the UI.

    Plugins are rendered as their ``plugin:<id>`` bundle row (kind "g"); no row
    of kind "p" is ever built, so a gate that demands a ``bothPicks["p:<id>"]``
    entry can never be cleared by clicking Keep local / Take repo.
    """

    def _unresolved_both(self, picks: dict, both_picks: dict) -> int:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        match = re.search(
            r"readonly property int unresolvedBoth: \{\n(.*?)\n  \}\n", panel, re.S
        )
        self.assertIsNotNone(match, "unresolvedBoth block not found in Panel.qml")
        body = match.group(1)

        model_path = ROOT / "Model.js"
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(model_path))}, 'utf8')
  .replace(/^\\.pragma\\s+library\\s*/m, '');
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(code, ctx);

const plugins = [{{
  id: 'demo.plugin', name: 'demo.plugin', status: 'both', removal: false,
  files: ['plugins/demo.plugin/Main.qml'], changed_count: 1,
  default_apply: false, default_publish: true
}}];
const bundles = [{{
  id: 'plugin:demo.plugin', kind: 'plugin', plugin_id: 'demo.plugin',
  name: 'demo.plugin', summary: 'Plugin updates · 1 file', status: 'both',
  removal: false, files: ['plugins/demo.plugin/Main.qml'], changed_count: 1,
  default_apply: false, default_publish: false
}}];

const bothFiles = [];
const bothShortcuts = [];
const bothPlugins = ctx.filesByStatus(plugins, ['both']);
const bothBundles = ctx.filesByStatus(bundles, ['both']);
const themeDiff = null;

const picks = {json.dumps("PICKS")};
const bothPicks = {json.dumps("BOTHPICKS")};
function isPicked(kind, id) {{ return !!picks[kind + ':' + id]; }}

const unresolvedBoth = (function () {{
{body}
}})();
console.log(JSON.stringify({{ unresolvedBoth: unresolvedBoth }}));
"""
        script = script.replace(json.dumps("PICKS"), json.dumps(picks))
        script = script.replace(json.dumps("BOTHPICKS"), json.dumps(both_picks))
        result = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["unresolvedBoth"]

    def test_unpicked_both_plugin_still_blocks(self) -> None:
        """seedPicks() checks a both-status plugin (default_publish is true);
        with no side chosen anywhere, the gate must still hold."""
        picks = {"p:demo.plugin": True, "g:plugin:demo.plugin": True}
        self.assertGreater(self._unresolved_both(picks, {}), 0)

    def test_picking_a_side_on_the_plugin_bundle_row_clears_the_gate(self) -> None:
        """The bundle row is the only row the panel renders for a plugin, so its
        Take repo pick has to satisfy the gate — otherwise Apply is unreachable."""
        picks = {"p:demo.plugin": True, "g:plugin:demo.plugin": True}
        both_picks = {"g:plugin:demo.plugin": "repo"}
        self.assertEqual(self._unresolved_both(picks, both_picks), 0)


def make_git_plugin(root: Path, pid: str, version: str, origin: str | None = None) -> Path:
    """A plugin checkout as `omarchy plugin add` leaves it."""
    init_repo(root)
    write(
        root / "manifest.json",
        json.dumps({"schemaVersion": 1, "id": pid, "name": pid.title(), "version": version, "kinds": ["bar-widget"],
                    "entryPoints": {"barWidget": "Main.qml"}}),
    )
    write(root / "Main.qml", f"import QtQuick\nItem {{ /* {version} */ }}\n")
    commit_all(root, f"v{version}")
    if origin:
        git(root, "remote", "add", "origin", origin)
    return root


def write_plugin_list(repo: Path, entries: list[dict[str, str]]) -> None:
    write(repo / cs.PLUGIN_LIST_REL, json.dumps({"format": cs.PLUGIN_LIST_FORMAT, "version": 1, "plugins": entries}))


class PluginListTests(unittest.TestCase):
    """Git plugins sync as plugins.json entries, never as copied files (#18)."""

    PID = "acme.weather"
    SOURCE = "https://github.com/acme/omarchy-weather.git"

    def _vendor_old_copy(self, repo: Path) -> None:
        write(repo / "plugins" / self.PID / "manifest.json", json.dumps({"id": self.PID, "name": "Weather", "version": "1.0.0"}))
        write(repo / "plugins" / self.PID / "Main.qml", "import QtQuick\nItem { /* 1.0.0 */ }\n")
        commit_all(repo, "vendored weather 1.0.0")

    def _plugin_rows(self, snap: dict) -> dict[str, dict]:
        return {row["id"]: row for row in snap["diff"]["plugin_list"]}

    def test_clean_plugin_source(self) -> None:
        clean = cs.clean_plugin_source
        self.assertEqual(clean("https://github.com/a/b.git"), "https://github.com/a/b.git")
        self.assertEqual(clean("https://user:ghp_secret@github.com/a/b.git"), "https://github.com/a/b.git")
        self.assertEqual(clean("git@github.com:a/b.git"), "git@github.com:a/b.git")
        self.assertEqual(clean("ssh://git:pw@example.com:2222/a/b"), "ssh://git@example.com:2222/a/b")
        for bad in (
            "",
            "/home/me/plugins/b",
            "file:///tmp/b",
            "ext::sh -c touch% /tmp/pwned",
            "http://github.com/a/b.git",
            "-uhttps://github.com/a/b",
            "https://github.com/a/b.git?x=1",
            "https://github.com/a/b c",
            "https://github.com/a/$(id)",
            None,
            42,
        ):
            self.assertIsNone(clean(bad), bad)

    def test_git_plugin_files_are_never_copied_over_a_checkout(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            self._vendor_old_copy(repo)
            plugin = make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.1.0", self.SOURCE)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertFalse([f for f in snap["diff"]["files"] if f["path"].startswith(f"plugins/{self.PID}/")])
            self.assertFalse([b for b in snap["diff"]["bundles"] if b.get("plugin_id") == self.PID])

            # Neither an explicit tick nor Resync from repo may touch the checkout.
            cs.cmd_apply(
                env.ctx,
                argparse_ns(explicit=True, files=f"plugins/{self.PID}/Main.qml", plugin=[self.PID]),
            )
            cs.cmd_resync(env.ctx, argparse_ns(side="repo"))
            self.assertIn("1.1.0", (plugin / "Main.qml").read_text(encoding="utf-8"))
            self.assertEqual(git(plugin, "status", "--porcelain").stdout.strip(), "")

    def test_publish_lists_git_plugin_and_drops_vendored_copy(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            self._vendor_old_copy(repo)
            plugin = make_git_plugin(
                env.ctx.config_plugins / self.PID,
                self.PID,
                "1.1.0",
                "https://someone:ghp_token@github.com/acme/omarchy-weather.git",
            )
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual(row["status"], "added-local")
            self.assertTrue(row["default_publish"])
            self.assertTrue(row["vendored"])

            published = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[self.PID]))
            self.assertTrue(published["ok"], published)
            self.assertEqual(published["plugin_list"], [self.PID])
            self.assertTrue(published["committed"])
            data = json.loads((repo / cs.PLUGIN_LIST_REL).read_text(encoding="utf-8"))
            self.assertEqual(data["format"], cs.PLUGIN_LIST_FORMAT)
            entry = data["plugins"][0]
            self.assertEqual(entry["id"], self.PID)
            self.assertEqual(entry["version"], "1.1.0")
            self.assertEqual(entry["source"], self.SOURCE)
            self.assertEqual(entry["commit"], git(plugin, "rev-parse", "HEAD").stdout.strip())
            self.assertNotIn("ghp_token", (repo / cs.PLUGIN_LIST_REL).read_text(encoding="utf-8"))
            self.assertFalse((repo / "plugins" / self.PID).exists())
            self.assertEqual(git(repo, "status", "--porcelain").stdout.strip(), "")

            # Once listed and in sync there is nothing left to review for it.
            self.assertNotIn(self.PID, self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns())))

    def test_non_git_plugins_still_sync_file_by_file(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write(env.ctx.config_plugins / "local.tool" / "manifest.json", json.dumps({"id": "local.tool", "name": "Local"}))
            write(env.ctx.config_plugins / "local.tool" / "Main.qml", "Item {}\n")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertNotIn("local.tool", self._plugin_rows(snap))
            published = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", plugin=["local.tool"]))
            self.assertIn("plugins/local.tool/Main.qml", published["published"])
            self.assertTrue((repo / "plugins" / "local.tool" / "Main.qml").is_file())
            self.assertFalse((repo / cs.PLUGIN_LIST_REL).exists())

    def test_listed_plugin_offers_omarchy_install(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            self._vendor_old_copy(repo)
            write_plugin_list(repo, [{"id": self.PID, "name": "Weather", "version": "1.1.0", "source": self.SOURCE}])
            commit_all(repo, "list weather")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            row = self._plugin_rows(snap)[self.PID]
            self.assertEqual((row["status"], row["action"]), ("added-repo", "install"))
            self.assertFalse(row["default_publish"])
            # The vendored copy is not offered as a file bundle either.
            self.assertFalse([b for b in snap["diff"]["bundles"] if b.get("plugin_id") == self.PID])
            listed = next(p for p in snap["inspect"]["plugins"] if p["id"] == self.PID)
            self.assertTrue(listed["git"])
            self.assertFalse(listed["installed"])

            launched: list[str] = []
            with patch.object(cs, "launch_omarchy_terminal", side_effect=lambda cmd: launched.append(cmd) or True):
                result = cs.cmd_install_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertTrue(result["ok"], result)
            self.assertEqual(launched, [f"omarchy-plugin-add {self.SOURCE}"])
            self.assertFalse((env.ctx.config_plugins / self.PID).exists())

    def _plain_copy(self, root: Path) -> Path:
        plugin = root / self.PID
        plugin.mkdir(parents=True)
        (plugin / "manifest.json").write_text(json.dumps({"id": self.PID, "version": "1.0.0"}), encoding="utf-8")
        (plugin / "Main.qml").write_text("// old copy\n", encoding="utf-8")
        return plugin

    def test_plain_copy_of_listed_plugin_offers_reinstall(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write_plugin_list(repo, [{"id": self.PID, "name": "Weather", "version": "1.1.0", "source": self.SOURCE}])
            commit_all(repo, "list weather")
            plugin = self._plain_copy(env.ctx.config_plugins)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual((row["status"], row["action"]), ("repo", "reinstall"))
            self.assertFalse(row["default_publish"])

            launched: list[str] = []
            with patch.object(cs, "launch_omarchy_terminal", side_effect=lambda cmd: launched.append(cmd) or True):
                result = cs.cmd_reinstall_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(launched), 1)
            self.assertIn(f"omarchy-plugin-add {self.SOURCE}", launched[0])
            # Nothing moves until the terminal runs the command.
            self.assertTrue((plugin / "Main.qml").is_file())

    def test_listed_plugin_linked_from_elsewhere_is_left_alone(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write_plugin_list(repo, [{"id": self.PID, "source": self.SOURCE}])
            commit_all(repo, "list")
            real = self._plain_copy(env.home / "dev")
            env.ctx.config_plugins.mkdir(parents=True, exist_ok=True)
            (env.ctx.config_plugins / self.PID).symlink_to(real)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            self.assertNotIn(self.PID, self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns())))
            with patch.object(cs, "launch_omarchy_terminal") as launch:
                with self.assertRaises(cs.SyncError):
                    cs.cmd_reinstall_plugin(env.ctx, argparse_ns(args=[self.PID]))
                launch.assert_not_called()

    def test_reinstall_refuses_git_missing_or_sourceless_plugins(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write_plugin_list(repo, [{"id": self.PID, "source": self.SOURCE}, {"id": "no.source"}, {"id": "gone.plugin", "source": self.SOURCE}])
            commit_all(repo, "list")
            make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.0.0", self.SOURCE)
            (env.ctx.config_plugins / "no.source").mkdir()
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            with patch.object(cs, "launch_omarchy_terminal") as launch:
                for pid in (self.PID, "no.source", "gone.plugin", "missing.plugin", "../escape"):
                    with self.assertRaises(cs.SyncError, msg=pid):
                        cs.cmd_reinstall_plugin(env.ctx, argparse_ns(args=[pid]))
                launch.assert_not_called()

    def test_reinstall_command_restores_on_failure_and_keeps_backup_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_add = bin_dir / "omarchy-plugin-add"
            env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
            plugins = root / "plugins"
            plugin = self._plain_copy(plugins)
            backup = root / "backup.1" / "plugins" / self.PID

            # Declined or failed: the old copy is put back.
            fake_add.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_add.chmod(0o755)
            cmd = cs.reinstall_plugin_command(plugin, backup, self.SOURCE)
            subprocess.run(["bash", "-c", cmd], env=env, check=False)
            self.assertEqual((plugin / "Main.qml").read_text(encoding="utf-8"), "// old copy\n")
            self.assertFalse(backup.exists())

            # Installed: the git checkout stays, the old copy is in the backup.
            fake_add.write_text(f"#!/bin/sh\nmkdir -p {plugin}/.git\n", encoding="utf-8")
            subprocess.run(["bash", "-c", cmd], env=env, check=True)
            self.assertTrue((plugin / ".git").is_dir())
            self.assertFalse((plugin / "Main.qml").exists())
            self.assertEqual((backup / "Main.qml").read_text(encoding="utf-8"), "// old copy\n")

    def test_install_refuses_unlisted_installed_or_sourceless_plugins(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write_plugin_list(
                repo,
                [
                    {"id": self.PID, "source": self.SOURCE},
                    {"id": "no.source", "source": "ext::sh -c id"},
                ],
            )
            commit_all(repo, "list")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.0.0", self.SOURCE)
            with patch.object(cs, "launch_omarchy_terminal") as launch:
                for pid in ("missing.plugin", "no.source", self.PID, "../escape", "-rf"):
                    with self.assertRaises(cs.SyncError, msg=pid):
                        cs.cmd_install_plugin(env.ctx, argparse_ns(args=[pid]))
                launch.assert_not_called()

    def test_version_drift_offers_update_or_publish(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write_plugin_list(repo, [{"id": self.PID, "name": "Weather", "version": "1.2.0", "source": self.SOURCE}])
            commit_all(repo, "list")
            make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.1.0", self.SOURCE)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual((row["status"], row["action"]), ("repo", "update"))
            self.assertFalse(row["default_publish"])
            launched: list[str] = []
            with patch.object(cs, "launch_omarchy_terminal", side_effect=lambda cmd: launched.append(cmd) or True):
                cs.cmd_update_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertEqual(launched, [f"omarchy-plugin-update {self.PID}"])

            write_plugin_list(repo, [{"id": self.PID, "name": "Weather", "version": "1.0.0", "source": self.SOURCE}])
            commit_all(repo, "older entry")
            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual((row["status"], row["action"]), ("local", ""))
            self.assertTrue(row["default_publish"])

    def _untrack_versions(self, repo: Path) -> None:
        marker = repo / cs.MARKER_NAME
        data = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
        data["plugin_list"] = {"track_versions": False}
        write(marker, json.dumps(data))
        commit_all(repo, "track plugin ids only")

    def test_untracked_versions_ignore_drift_both_ways(self) -> None:
        """#36: with track_versions false, each machine updates on its own."""
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            self._untrack_versions(repo)
            self.assertFalse(cs.plugin_versions_tracked(repo))
            make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.1.0", self.SOURCE)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            for listed_version, listed_commit in (("1.2.0", ""), ("1.0.0", ""), ("1.1.0", "f" * 40)):
                write_plugin_list(
                    repo,
                    [{"id": self.PID, "name": "Acme.Weather", "version": listed_version, "commit": listed_commit, "source": self.SOURCE}],
                )
                commit_all(repo, f"list {listed_version}")
                rows = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))
                self.assertNotIn(self.PID, rows, listed_version)

            # A changed source is still a real change to publish.
            write_plugin_list(repo, [{"id": self.PID, "name": "Acme.Weather", "source": "https://github.com/old/weather.git"}])
            commit_all(repo, "old source")
            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual((row["status"], row["action"]), ("local", ""))
            self.assertNotIn("unknown version", row["summary"])

    def test_untracked_versions_publish_ids_only(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write_plugin_list(repo, [{"id": "other.plugin", "name": "Other", "version": "2.0.0", "commit": "e" * 40, "source": self.SOURCE}])
            commit_all(repo, "list other")
            self._untrack_versions(repo)
            make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.1.0", self.SOURCE)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            published = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[self.PID]))
            self.assertEqual(published["plugin_list"], [self.PID])
            data = json.loads((repo / cs.PLUGIN_LIST_REL).read_text(encoding="utf-8"))
            self.assertEqual(
                data["plugins"],
                [
                    {"id": self.PID, "name": "Acme.Weather", "source": self.SOURCE},
                    {"id": "other.plugin", "name": "Other", "source": self.SOURCE},
                ],
            )
            self.assertNotIn(self.PID, self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns())))

    def test_untracked_versions_still_offer_install(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            self._untrack_versions(repo)
            write_plugin_list(repo, [{"id": self.PID, "name": "Acme.Weather", "source": self.SOURCE}])
            commit_all(repo, "list")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual((row["status"], row["action"]), ("added-repo", "install"))
            self.assertEqual(row["summary"], f"Not installed here · from {self.SOURCE}")

    def test_unseen_upstream_commit_is_an_update(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            plugin = make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.0.0", self.SOURCE)
            old = git(plugin, "rev-parse", "HEAD").stdout.strip()
            write_plugin_list(repo, [{"id": self.PID, "version": "1.0.0", "commit": "f" * 40, "source": self.SOURCE}])
            commit_all(repo, "list")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual(row["action"], "update")

            # A listed commit this checkout already contains means this side is ahead.
            write(plugin / "Main.qml", "Item {}\n")
            commit_all(plugin, "same version, newer commit")
            write_plugin_list(repo, [{"id": self.PID, "version": "1.0.0", "commit": old, "source": self.SOURCE}])
            commit_all(repo, "old commit")
            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual((row["status"], row["action"]), ("local", ""))

    def test_uninstalled_here_publishes_a_removal(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            plugin = make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.0.0", self.SOURCE)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[self.PID]))
            self.assertEqual(cs.load_state(env.ctx).get("plugin_list"), [self.PID])

            shutil.rmtree(plugin)
            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual(row["status"], "local")
            self.assertTrue(row["removal"])
            self.assertFalse(row["default_publish"])

            cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[self.PID]))
            data = json.loads((repo / cs.PLUGIN_LIST_REL).read_text(encoding="utf-8"))
            self.assertEqual(data["plugins"], [])
            self.assertNotIn(self.PID, self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns())))

    def test_dropped_from_list_elsewhere_is_not_republished_by_default(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "1.0.0", self.SOURCE)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[self.PID]))
            write_plugin_list(repo, [])
            commit_all(repo, "another machine removed it")

            row = self._plugin_rows(cs.cmd_snapshot(env.ctx, argparse_ns()))[self.PID]
            self.assertEqual(row["status"], "added-local")
            self.assertFalse(row["default_publish"])
            # A later sync must keep remembering it, or the next default Publish re-adds it.
            cs.cmd_apply(env.ctx, argparse_ns())
            self.assertIn(self.PID, cs.load_state(env.ctx).get("plugin_list") or [])

    def test_hidden_plugin_list_row(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            write_plugin_list(repo, [{"id": self.PID, "source": self.SOURCE}])
            commit_all(repo, "list")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            snap = cs.cmd_hide(env.ctx, argparse_ns(args=[f"l:{self.PID}"]))
            self.assertTrue(self._plugin_rows(snap)[self.PID]["hidden"])
            snap = cs.cmd_unhide(env.ctx, argparse_ns(args=[self.PID]))
            self.assertFalse(self._plugin_rows(snap)[self.PID]["hidden"])

    def test_model_plugin_list_rows(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(ROOT / "Model.js"))}, 'utf8').replace(/^\\.pragma\\s+library\\s*/m, '');
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const incoming = ctx.buildIncomingItems([], [], [], [], [], [], {{}}, [
  {{ id: 'acme.weather', name: 'Weather', status: 'added-repo', action: 'install', summary: 'Not installed here' }}
]);
const outgoing = ctx.buildOutgoingItems([], [], [], [], [], [], {{}}, [
  {{ id: 'acme.clock', name: 'Clock', status: 'local', removal: true, summary: 'Uninstalled here' }}
]);
const hidden = ctx.buildHiddenItems([], [], [], [], [], {{ 'l:acme.weather': true }}, [
  {{ id: 'acme.weather', name: 'Weather', status: 'added-repo', action: 'install' }}
]);
console.log(JSON.stringify({{
  incoming, outgoing, hidden,
  picked: ctx.pickedInItems(incoming.concat(outgoing), {{ 'l:acme.weather': true, 'l:acme.clock': true }}),
  category: ctx.itemCategory(incoming[0]),
}}));
"""
        out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
        install = out["incoming"][0]
        self.assertEqual((install["kind"], install["itemId"], install["action"]), ("l", "acme.weather", "install"))
        self.assertFalse(install["pickable"])
        removal = out["outgoing"][0]
        self.assertTrue(removal["pickable"])
        self.assertTrue(removal["removal"])
        self.assertEqual([h["itemId"] for h in out["hidden"]], ["acme.weather"])
        # Install rows are buttons, never Apply picks.
        self.assertEqual(out["picked"], 1)
        self.assertEqual(out["category"], "plugins")


class PublishStagingTests(unittest.TestCase):
    """Publish commits the paths Config Sync maps, never everything in the clone."""

    def _linked(self, env: "TempHome") -> Path:
        repo = make_config_repo(env.home / "cfg")
        cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
        return repo

    def test_stray_files_in_the_clone_are_not_committed(self) -> None:
        with TempHome() as env:
            repo = self._linked(env)
            # Whatever else lives in the clone: a tool's cache folder, a note.
            write(repo / "notes.txt", "scratch\n")
            write(repo / ".atl" / "skill-registry.md", "# internal\n")
            write(repo / "cache" / "blob.bin", "junk\n")
            write(env.home / ".config" / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 2 })\n")

            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/looknfeel.lua"))
            self.assertTrue(pub["ok"], pub)
            self.assertTrue(pub["committed"])
            self.assertIn("hypr/looknfeel.lua", pub["published"])

            committed = git(repo, "show", "--name-only", "--pretty=format:", "HEAD").stdout.split()
            self.assertIn("hypr/looknfeel.lua", committed)
            for stray in ("notes.txt", ".atl/skill-registry.md", "cache/blob.bin"):
                self.assertNotIn(stray, committed, "a file Config Sync does not manage was published")
                self.assertTrue((repo / stray).is_file(), "the stray file itself must be left alone")
            self.assertIn("notes.txt", git(repo, "status", "--porcelain", "--untracked-files=all").stdout)

    def test_a_removed_vendored_plugin_is_still_committed_as_a_deletion(self) -> None:
        pid = "acme.weather"
        source = "https://github.com/acme/omarchy-weather.git"
        with TempHome() as env:
            repo = self._linked(env)
            write(repo / "plugins" / pid / "manifest.json", json.dumps({"id": pid, "name": "Weather", "version": "1.0.0"}))
            write(repo / "plugins" / pid / "Main.qml", "import QtQuick\nItem { /* 1.0.0 */ }\n")
            commit_all(repo, "vendored weather 1.0.0")
            make_git_plugin(env.ctx.config_plugins / pid, pid, "1.1.0", source)

            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[pid]))
            self.assertTrue(pub["ok"], pub)
            self.assertEqual(pub["plugin_list"], [pid])
            self.assertTrue(pub["committed"])

            name_status = git(repo, "show", "--name-status", "--pretty=format:", "HEAD").stdout
            self.assertIn(f"D\tplugins/{pid}/Main.qml", name_status, name_status)
            self.assertIn(f"D\tplugins/{pid}/manifest.json", name_status, name_status)
            self.assertFalse((repo / "plugins" / pid).exists())
            self.assertEqual(git(repo, "status", "--porcelain").stdout.strip(), "")

    def test_publish_stage_paths_excludes_skipped_and_directories(self) -> None:
        with TempHome() as env:
            repo = self._linked(env)
            write(repo / "hypr" / "looknfeel.lua.bak", "bak\n")
            write(repo / "hypr" / "monitors.local.lua", "local\n")
            candidates = [
                ".omarchy-config.json",
                "plugins.json",
                "hypr",
                "plugins",
                "hypr/looknfeel.lua",
                "hypr/looknfeel.lua.bak",
                "hypr/bindings.lua~",
                "hypr/.hidden.lua",
                "omarchy/.git/config",
                "plugins/demo.widget/Main.qml.swp",
                "hypr/monitors.local.lua",
                "../escape.lua",
            ]
            self.assertEqual(
                cs.publish_stage_paths(repo, candidates),
                [".omarchy-config.json", "hypr/looknfeel.lua", "plugins.json"],
            )

    def test_backups_and_unselected_files_in_managed_dirs_are_not_committed(self) -> None:
        with TempHome() as env:
            repo = self._linked(env)
            write(repo / "hypr" / "input.lua", "hl.input({ kb_layout = 'us' })\n")
            commit_all(repo, "add input")

            # Backups and unselected files inside managed directories, plus an unstaged edit.
            write(repo / "hypr" / "looknfeel.lua.bak", "backup\n")
            write(repo / "hypr" / "bindings.lua~", "tilde backup\n")
            write(repo / "plugins" / "demo.widget" / "Main.qml.backup", "plugin backup\n")
            write(repo / "hypr" / "scratch.txt", "scratch\n")
            write(repo / "hypr" / "unselected.lua", "hl.general({})\n")
            write(repo / "hypr" / "input.lua", "hl.input({ kb_layout = 'ua' })\n")

            write(env.home / ".config" / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 4 })\n")
            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/looknfeel.lua"))
            self.assertTrue(pub["ok"], pub)
            self.assertTrue(pub["committed"])

            committed = set(git(repo, "show", "--name-only", "--pretty=format:", "HEAD").stdout.splitlines())
            self.assertEqual(committed, {".omarchy-config.json", "hypr/looknfeel.lua"})
            for untouched in (
                "hypr/looknfeel.lua.bak",
                "hypr/bindings.lua~",
                "plugins/demo.widget/Main.qml.backup",
                "hypr/scratch.txt",
                "hypr/unselected.lua",
                "hypr/input.lua",
            ):
                self.assertNotIn(untouched, committed)
                self.assertTrue((repo / untouched).is_file())
            self.assertEqual(git(repo, "diff", "--cached", "--name-only").stdout.strip(), "")

    def test_unrelated_staged_changes_are_preserved_and_not_committed(self) -> None:
        with TempHome() as env:
            repo = self._linked(env)
            write(repo / "gone.txt", "delete me\n")
            commit_all(repo, "add file for deletion test")
            write(env.home / ".config" / "hypr" / "deleted.lua", "bye\n")
            seed_del = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/deleted.lua"))
            self.assertTrue(seed_del["ok"], seed_del)
            (env.home / ".config" / "hypr" / "deleted.lua").unlink()

            # Stage unrelated changes: outside and inside managed dirs, plus a backup.
            write(repo / "notes.txt", "staged note\n")
            write(repo / "apply.sh", "#!/usr/bin/env bash\necho modified\n")
            (repo / "gone.txt").unlink()
            write(repo / "hypr" / "other.lua", "hl.other({})\n")
            write(repo / "hypr" / "looknfeel.lua.bak", "staged backup\n")
            git(repo, "add", "notes.txt", "apply.sh", "hypr/other.lua", "hypr/looknfeel.lua.bak")
            git(repo, "rm", "gone.txt")

            # Publish one modified file and one intentional deletion.
            write(env.home / ".config" / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 12 })\n")
            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/looknfeel.lua,hypr/deleted.lua"))
            self.assertTrue(pub["ok"], pub)
            self.assertTrue(pub["committed"])
            self.assertEqual(pub["removed"], ["hypr/deleted.lua"])

            head_status = set(git(repo, "show", "--name-status", "--pretty=format:", "HEAD").stdout.splitlines())
            self.assertEqual(
                head_status,
                {
                    "D\thypr/deleted.lua",
                    "M\thypr/looknfeel.lua",
                },
            )

            staged_after = set(git(repo, "diff", "--cached", "--name-status").stdout.splitlines())
            self.assertEqual(
                staged_after,
                {
                    "A\tnotes.txt",
                    "M\tapply.sh",
                    "D\tgone.txt",
                    "A\thypr/other.lua",
                    "A\thypr/looknfeel.lua.bak",
                },
            )

    def test_unrelated_staged_changes_do_not_trigger_empty_publish_commit(self) -> None:
        with TempHome() as env:
            repo = self._linked(env)
            # First publish creates .omarchy-config.json so the second publish has no generated diff.
            write(env.home / ".config" / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 8 })\n")
            first = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/looknfeel.lua"))
            self.assertTrue(first["ok"], first)
            head_before = git(repo, "rev-parse", "HEAD").stdout.strip()

            # Stage an unrelated file, and make an unstaged edit to looknfeel.lua in the repo
            # while local still matches HEAD. Publishing restores looknfeel.lua to HEAD.
            write(repo / "notes.txt", "staged note\n")
            git(repo, "add", "notes.txt")
            write(repo / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 99 })\n")

            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/looknfeel.lua"))
            self.assertTrue(pub["ok"], pub)
            self.assertFalse(pub["committed"])
            self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), head_before)
            self.assertEqual(git(repo, "diff", "--cached", "--name-status").stdout.strip(), "A\tnotes.txt")

    def test_initial_unborn_commit_preserves_unrelated_staged_changes(self) -> None:
        with TempHome() as env:
            repo = env.home / "unborn"
            init_repo(repo)
            write(repo / "notes.txt", "staged before first publish\n")
            git(repo, "add", "notes.txt")
            write(repo / ".omarchy-config.json", json.dumps({"format": cs.MARKER_FORMAT, "version": 1}) + "\n")
            write(repo / "hypr" / "looknfeel.lua", "hl.decoration({ rounding = 3 })\n")
            write(repo / "hypr" / "looknfeel.lua.bak", "bak\n")

            to_commit = cs.stage_publish_paths(
                repo,
                [".omarchy-config.json", "hypr/looknfeel.lua", "hypr/looknfeel.lua.bak"],
            )
            self.assertEqual(to_commit, [".omarchy-config.json", "hypr/looknfeel.lua"])
            cs.commit_staged_paths(repo, to_commit, "initial sync")

            committed = set(git(repo, "show", "--name-only", "--pretty=format:", "HEAD").stdout.splitlines())
            self.assertEqual(committed, {".omarchy-config.json", "hypr/looknfeel.lua"})
            status = git(repo, "status", "--porcelain", "--untracked-files=all").stdout.splitlines()
            self.assertIn("A  notes.txt", status)
            self.assertIn("?? hypr/looknfeel.lua.bak", status)

    def test_removed_vendored_plugin_preserves_backups_and_unrelated_staged(self) -> None:
        pid = "acme.weather"
        source = "https://github.com/acme/omarchy-weather.git"
        with TempHome() as env:
            repo = self._linked(env)
            write(repo / "plugins" / pid / "manifest.json", json.dumps({"id": pid, "name": "Weather", "version": "1.0.0"}))
            write(repo / "plugins" / pid / "Main.qml", "import QtQuick\nItem { /* 1.0.0 */ }\n")
            commit_all(repo, "vendored weather 1.0.0")
            make_git_plugin(env.ctx.config_plugins / pid, pid, "1.1.0", source)

            write(repo / "notes.txt", "staged note\n")
            git(repo, "add", "notes.txt")
            write(repo / "plugins" / "demo.widget" / "Main.qml.backup", "backup\n")

            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[pid]))
            self.assertTrue(pub["ok"], pub)
            self.assertEqual(pub["plugin_list"], [pid])
            self.assertTrue(pub["committed"])

            name_status = set(git(repo, "show", "--name-status", "--pretty=format:", "HEAD").stdout.splitlines())
            self.assertEqual(
                name_status,
                {
                    "A\t.omarchy-config.json",
                    "A\tplugins.json",
                    f"D\tplugins/{pid}/Main.qml",
                    f"D\tplugins/{pid}/manifest.json",
                },
            )
            self.assertEqual(git(repo, "diff", "--cached", "--name-status").stdout.strip(), "A\tnotes.txt")
            self.assertTrue((repo / "plugins" / "demo.widget" / "Main.qml.backup").is_file())

    def test_special_characters_in_published_path(self) -> None:
        with TempHome() as env:
            repo = self._linked(env)
            rel = "omarchy/branding/note [1] тест.txt"
            write(env.home / ".config" / rel, "hello\n")
            write(repo / "notes.txt", "unrelated staged\n")
            git(repo, "add", "notes.txt")

            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files=rel))
            self.assertTrue(pub["ok"], pub)
            self.assertTrue(pub["committed"])
            self.assertIn(rel, pub["published"])

            committed = {
                p
                for p in git(repo, "show", "--name-only", "--pretty=format:", "-z", "HEAD").stdout.split("\0")
                if p
            }
            self.assertEqual(committed, {".omarchy-config.json", rel})
            self.assertEqual(git(repo, "diff", "--cached", "--name-status").stdout.strip(), "A\tnotes.txt")

    def test_emptying_a_managed_root_still_commits_the_deletion(self) -> None:
        with TempHome() as env:
            repo = self._linked(env)
            local_kitty = env.ctx.home / ".config" / "kitty" / "kitty.conf"
            write(local_kitty, "font_size 12\n")
            first = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="terminals/kitty.conf"))
            self.assertTrue(first["ok"], first)
            local_kitty.unlink()

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            row = next(f for f in snap["diff"]["files"] if f["path"] == "terminals/kitty.conf")
            self.assertTrue(row["removal"], row)

            pub = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="terminals/kitty.conf"))
            self.assertTrue(pub["ok"], pub)
            self.assertEqual(pub["removed"], ["terminals/kitty.conf"])
            self.assertFalse((repo / "terminals" / "kitty.conf").exists())
            name_status = git(repo, "show", "--name-status", "--pretty=format:", "HEAD").stdout
            self.assertIn("D\tterminals/kitty.conf", name_status, name_status)
            self.assertEqual(git(repo, "status", "--porcelain").stdout.strip(), "")


class BackupNameTests(unittest.TestCase):
    """Save and editor leftovers never travel between machines."""

    def test_backup_and_editor_names_are_skipped(self) -> None:
        for name in (
            "kitty.conf.bak",
            "kitty.conf.bak.1",
            "kitty.conf.bak-spaces-merged",
            "kitty.conf.backup",
            "kitty.conf.orig",
            "kitty.conf.old",
            "kitty.conf~",
            "kitty.conf.swp",
            "kitty.conf.swo",
        ):
            self.assertTrue(cs.is_skipped_file(name), name)

    def test_names_that_only_contain_bak_are_not_skipped(self) -> None:
        for name in ("bakery.lua", "kitty.conf", "backup-plan.conf", "notes.bakery.md", "old.conf"):
            self.assertFalse(cs.is_skipped_file(name), name)

    def test_backups_next_to_synced_files_are_not_inventoried(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            # The real incident: a save-as copy left beside a hook.
            write(
                env.ctx.config_omarchy / "hooks" / "post-update.d" / "plugin-patches-update.bak-spaces-merged",
                "#!/bin/bash\ntrue\n",
            )
            write(repo / "plugins" / "demo.widget" / "Main.qml.backup", "import QtQuick\nItem {}\n")
            write(repo / "plugins" / "demo.widget" / "Main.qml.swp", "swap\n")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            paths = [f["path"] for f in cs.cmd_snapshot(env.ctx, argparse_ns())["diff"]["files"]]
            for name in (
                "omarchy/hooks/post-update.d/plugin-patches-update.bak-spaces-merged",
                "plugins/demo.widget/Main.qml.backup",
                "plugins/demo.widget/Main.qml.swp",
            ):
                self.assertNotIn(name, paths, "a backup file was offered for syncing")
            self.assertIn("omarchy/hooks/post-update.d/setup-agent.hook", paths)
            self.assertIn("plugins/demo.widget/Main.qml", paths)


def run_model(script_body: str) -> dict:
    """Load Model.js in node the way ModelJsTests does and print one JSON value."""
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not available")
    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(ROOT / "Model.js"))}, 'utf8').replace(/^\\.pragma\\s+library\\s*/m, '');
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(code, ctx);
{script_body}
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(proc.stdout.strip())


def connect_and_apply(env: TempHome, repo: Path) -> None:
    """Connect, then take everything the repo has so the baseline is set."""
    cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
    applied = cs.cmd_apply(env.ctx, argparse_ns())
    assert applied["ok"], applied
    bundle = cs.cmd_apply(
        env.ctx,
        argparse_ns(
            explicit=True,
            files="bin/useful-tool,omarchy/hooks/post-update.d/setup-agent.hook",
            plugin=["demo.widget"],
        ),
    )
    assert bundle["ok"], bundle


class ReviewRowDiffTests(unittest.TestCase):
    """A person with no agent can read what a row changes, where, and the diff."""

    def _file(self, snap: dict, rel: str) -> dict:
        return next(f for f in snap["diff"]["files"] if f["path"] == rel)

    def test_shell_json_row_carries_diff_and_names_what_appears_and_disappears(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            connect_and_apply(env, repo)
            local_shell = env.ctx.config_omarchy / "shell.json"
            data = json.loads(local_shell.read_text(encoding="utf-8"))
            data["bar"]["layout"]["right"] = [{"id": "acme.basecamp"}]  # drops omarchy.audio
            data["plugins"] = [{"id": "io.voxtype.settings"}]
            data["bar"]["background"] = "none"
            write(local_shell, json.dumps(data, indent=2) + "\n")

            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            shell = self._file(snap, "omarchy/shell.json")
            self.assertEqual(shell["status"], "local")
            effect = shell["effect"]
            self.assertTrue(effect.startswith("Publish: the repo gains"), effect)
            self.assertIn("acme.basecamp bar slot (right)", effect)
            self.assertIn("io.voxtype.settings plugin entry", effect)
            self.assertIn("bar background opaque → none", effect)
            self.assertIn("loses omarchy.audio bar slot (right)", effect)
            # Slots that stayed put are not the effect.
            self.assertNotIn("omarchy.menu", effect)
            self.assertNotIn("omarchy.clock", effect)
            lines = shell["preview"].splitlines()
            # Outgoing, so the diff reads repo → this machine.
            self.assertEqual(lines[:2], ["--- repo", "+++ this machine"])
            self.assertTrue(any(l.startswith("-") and '"omarchy.audio"' in l for l in lines))
            self.assertTrue(any(l.startswith("+") and '"acme.basecamp"' in l for l in lines))

            # The panel row carries both, not only the semantic pills.
            model_files = [f for f in snap["diff"]["files"] if f["path"] == "omarchy/shell.json"]
            row = run_model(
                f"const rows = ctx.buildOutgoingItems([], [], [], [], {json.dumps(model_files)}, [], {{}}, []);"
                "console.log(JSON.stringify(rows[0]));"
            )
            self.assertEqual(row["effect"], effect)
            self.assertEqual(row["preview"], shell["preview"])

    def test_hidden_file_and_folder_rows_keep_their_diffs(self) -> None:
        choices = {"repo": {"label": "Take repo", "here": "-a\n+b", "repo": ""}}
        files = [
            {"path": "hypr/looknfeel.lua", "status": "local", "hidden": True, "summary": "rounding",
             "effect": "Publish: the repo gets rounding 8 → 4", "preview": "--- repo\n+++ this machine\n-8\n+4"},
            {"path": "hypr/input.lua", "status": "both", "hidden": True, "effect": "Both changed",
             "preview": "", "choices": choices, "diff_deferred": True},
        ]
        bundles = [{"id": "agents", "kind": "agents", "name": "Agent helpers", "status": "local",
                    "hidden": True, "changed_count": 2, "files": ["omarchy/agents/a.md", "omarchy/agents/b.md"]}]
        out = run_model(
            f"const rows = ctx.buildHiddenItems([], [], {json.dumps(bundles)}, {json.dumps(files)}, [], {{}}, []);"
            "console.log(JSON.stringify(rows.map(r => Object.assign({}, r, {key: ctx.lazyDiffKey(r)}))));"
        )
        rows = {r["itemId"]: r for r in out}
        file_row = rows["hypr/looknfeel.lua"]
        self.assertTrue(file_row["hidden"])
        self.assertEqual(file_row["effect"], files[0]["effect"])
        self.assertEqual(file_row["preview"], files[0]["preview"])
        deferred = rows["hypr/input.lua"]
        self.assertEqual(deferred["choices"], choices)
        self.assertTrue(deferred["diffDeferred"])
        self.assertEqual(deferred["key"], "f:hypr/input.lua")
        folder = rows["agents"]
        self.assertTrue(folder["lazyDiff"])
        self.assertEqual(folder["key"], "agents")
        self.assertEqual(folder["effect"], run_model(
            f"console.log(JSON.stringify(ctx.bundleEffect({json.dumps(bundles[0])})));"))

    def test_a_second_diff_request_waits_for_the_first_instead_of_being_dropped(self) -> None:
        out = run_model(
            "let q = [];"
            "q = ctx.queueDiff(q, {}, 'agents', 'agents');"  # already loading
            "q = ctx.queueDiff(q, {}, 'agents', 'hooks:post-update.d');"
            "q = ctx.queueDiff(q, {}, 'agents', 'hooks:post-update.d');"  # opened twice
            "q = ctx.queueDiff(q, {'bin': {files: []}}, 'agents', 'bin');"  # cached
            "q = ctx.queueDiff(q, {}, 'agents', 'f:hypr/a.lua');"
            "q = ctx.queueDiff(q, {}, 'agents', '');"
            "console.log(JSON.stringify(q));"
        )
        self.assertEqual(out, ["hooks:post-update.d", "f:hypr/a.lua"])

    def _cli(self, env: TempHome, *argv: str) -> tuple[int, dict]:
        buf = io.StringIO()
        with patch.dict(os.environ, {"HOME": str(env.home), "XDG_DATA_HOME": str(env.data)}), patch("sys.stdout", buf):
            code = cs.main(list(argv))
        out = buf.getvalue()
        self.assertLess(len(out.encode("utf-8")), cs.MAX_RESPONSE_BYTES)
        return code, json.loads(out)

    def _many_large_conflicts(self, env: TempHome, count: int = 48) -> Path:
        repo = make_config_repo(env.home / "cfg")
        for i in range(count):
            write(repo / "hypr" / f"extra{i:02d}.lua", f"-- extra {i}\n")
        commit_all(repo, "baseline")
        connect_and_apply(env, repo)
        line = "-- " + "x" * 175
        for i in range(count):
            write(env.ctx.config_hypr / f"extra{i:02d}.lua", "\n".join(f"{line} local {n}" for n in range(220)) + "\n")
            write(repo / "hypr" / f"extra{i:02d}.lua", "\n".join(f"{line} repo {n}" for n in range(220)) + "\n")
        commit_all(repo, "other machine rewrites them")
        return repo

    def test_many_large_conflicts_keep_the_snapshot_under_the_response_limit(self) -> None:
        with TempHome() as env:
            self._many_large_conflicts(env)
            full = cs.cmd_snapshot(env.ctx, argparse_ns())
            self.assertGreater(len(json.dumps(full, ensure_ascii=False).encode("utf-8")), cs.MAX_RESPONSE_BYTES)

            code, snap = self._cli(env, "snapshot")
            self.assertEqual(code, 0, snap.get("error"))
            rows = [f for f in snap["diff"]["files"] if f["path"].startswith("hypr/extra")]
            self.assertEqual(len(rows), 48)
            self.assertTrue(all(r["status"] == "both" for r in rows))
            shown = [r for r in rows if not r.get("diff_deferred")]
            deferred = [r for r in rows if r.get("diff_deferred")]
            self.assertTrue(shown and deferred)
            self.assertTrue(all(r["preview"] and r["choices"]["repo"]["here"] for r in shown))
            for r in deferred:
                self.assertEqual(r["preview"], "")
                self.assertEqual(r["choices"]["repo"]["label"], "Take repo")
                self.assertEqual(r["choices"]["repo"]["here"], "")
                self.assertTrue(r["effect"])

            # The panel row knows to ask for it, and with which command.
            rel = deferred[-1]["path"]
            model = run_model(
                f"const rows = ctx.buildBothItems([], [], [], {json.dumps([deferred[-1], shown[0]])}, [], {{}}, []);"
                "console.log(JSON.stringify({rows: rows, keys: rows.map(ctx.lazyDiffKey),"
                " args: rows.map(r => ctx.lazyDiffArgs(ctx.lazyDiffKey(r))), bundle: ctx.lazyDiffArgs('plugin:x')}));"
            )
            self.assertEqual([r["diffDeferred"] for r in model["rows"]], [True, False])
            self.assertEqual(model["keys"], ["f:" + rel, ""])
            self.assertEqual(model["args"][0], ["row-diff", "f", rel])
            self.assertEqual(model["bundle"], ["bundle-diff", "plugin:x"])

            # The deferred row's diff loads on demand.
            code, one = self._cli(env, "row-diff", "f", rel)
            self.assertEqual(code, 0, one.get("error"))
            self.assertEqual(one["row_diff"]["id"], rel)
            self.assertTrue(one["row_diff"]["preview"].startswith("--- this machine\n+++ repo\n"))
            self.assertIn("this machine after Apply", one["row_diff"]["choices"]["repo"]["here"])
            code, missing = self._cli(env, "row-diff", "f", "hypr/nope.lua")
            self.assertEqual(code, 1)
            self.assertFalse(missing["ok"])

    def test_apply_reports_its_result_when_the_refreshed_snapshot_is_too_large(self) -> None:
        with TempHome() as env:
            repo = self._many_large_conflicts(env, count=4)
            write(repo / "hypr" / "lighting.lua", "-- incoming\n")
            commit_all(repo, "add lighting")
            with patch.object(cs, "MAX_RESPONSE_BYTES", 20_000):
                code, out = self._cli(env, "apply", "--explicit", "--files", "hypr/lighting.lua")
                self.assertEqual(code, 0, out)
                self.assertTrue(out["ok"])
                self.assertIn("could not refresh", out["message"])
                self.assertTrue(out["snapshot_error"])
                self.assertNotIn("diff", out)
                self.assertEqual((env.ctx.config_hypr / "lighting.lua").read_text(encoding="utf-8"), "-- incoming\n")
                # A plain refresh that does not fit is still an error.
                code, snap = self._cli(env, "snapshot")
                self.assertEqual(code, 1)
                self.assertIn("exceeded", snap["error"])

    def test_bindings_file_keeps_its_diff_as_a_view_only_row(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            connect_and_apply(env, repo)
            local = env.ctx.config_hypr / "bindings.lua"
            write(local, local.read_text(encoding="utf-8") + "if o.dictation_installed() then end\n")
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            bindings = self._file(snap, "hypr/bindings.lua")
            self.assertNotEqual(bindings["status"], "identical")
            self.assertTrue(bindings["shortcuts_match"])
            self.assertIn("+if o.dictation_installed() then end", bindings["preview"])
            row = run_model(
                f"const rows = ctx.buildOutgoingItems([], [], [], [], {json.dumps([bindings])}, [], {{}}, []);"
                "console.log(JSON.stringify(rows[0]));"
            )
            # Pickable, but unticked: Keep local / Take repo copy the whole file.
            self.assertTrue(row["pickable"])
            self.assertTrue(row["shortcutsMatch"])
            self.assertIn("already match", row["effect"])
            self.assertTrue(row["preview"])
            self.assertFalse(bindings["default_publish"])
            self.assertEqual(snap["sync_state"], "in-sync")

            # Picking Keep local and publishing copies this machine's whole file.
            published = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="hypr/bindings.lua"))
            self.assertTrue(published["ok"], published)
            self.assertIn("hypr/bindings.lua", published["published"])
            self.assertEqual((repo / "hypr" / "bindings.lua").read_text(encoding="utf-8"), local.read_text(encoding="utf-8"))

    def test_bundle_diff_returns_only_the_changed_files(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            connect_and_apply(env, repo)
            hook = env.ctx.config_omarchy / "hooks" / "post-update.d" / "setup-agent.hook"
            write(hook, "#!/bin/bash\necho changed\n")
            # The snapshot keeps bundle previews out of the payload.
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            hook_item = self._file(snap, "omarchy/hooks/post-update.d/setup-agent.hook")
            self.assertEqual(hook_item["preview"], "")
            result = cs.cmd_bundle_diff(env.ctx, argparse_ns(args=["hooks:post-update.d"]))
            self.assertTrue(result["ok"], result)
            files = result["bundle_diff"]["files"]
            self.assertEqual([f["path"] for f in files], ["omarchy/hooks/post-update.d/setup-agent.hook"])
            self.assertIn("+echo changed", files[0]["preview"])
            self.assertTrue(files[0]["effect"].startswith("Publish:"), files[0]["effect"])


class DiffPaletteTests(unittest.TestCase):
    def test_theme_green_and_red_color_the_diff_unless_they_are_too_close(self) -> None:
        tokyo = 'accent = "#7aa2f7"\nred = "#f7768e"\ngreen = "#9ece6a"\nbright_green = "#b9f27c"\n'
        hackerman = 'red = "#50f872"\ngreen = "#4fe88f"\n'
        out = run_model(
            f"console.log(JSON.stringify([ctx.diffPalette(ctx.parsePalette({json.dumps(tokyo)})),"
            f" ctx.diffPalette(ctx.parsePalette({json.dumps(hackerman)})),"
            " ctx.diffPalette(ctx.parsePalette('accent = \"#ffffff\"'))]));"
        )
        self.assertEqual(out[0], {"add": "#9ece6a", "remove": "#f7768e"})
        self.assertIsNone(out[1])  # both "green": the panel's own pair is used
        self.assertIsNone(out[2])  # no green or red in the file


class MovedLineTests(unittest.TestCase):
    """A bind that only moved is not a change on either side."""

    LOCAL = 'o.bind("SUPER + B", "Browser", "b")\n-- note\no.bind("SUPER + A", "IkeA", "ikea")\n'
    REPO = 'o.bind("SUPER + A", "IkeA", "ikea")\no.bind("SUPER + B", "Browser", "b")\n--- Disable a default\n'

    def test_line_counts_separate_moved_lines(self) -> None:
        only_repo, only_local, moved = cs.diff_line_counts(self.LOCAL, self.REPO)
        self.assertEqual((only_repo, only_local, moved), (1, 1, 1))
        effect = cs.line_effect(self.LOCAL, self.REPO, "repo")
        self.assertEqual(effect, "Apply: this machine gains 1 line; loses 1 line; 1 line only moved")

    def test_model_marks_moved_lines_and_reads_comment_removals_as_content(self) -> None:
        preview = "--- this machine\n+++ repo\n@@ -1,3 +1,3 @@\n+o.bind(A)\n keep\n--- Disable a default\n-o.bind(A)\n+o.bind(F9)"
        kinds = run_model(f"console.log(JSON.stringify(ctx.diffLines({json.dumps(preview)}).map(x => x.kind)));")
        self.assertEqual(kinds, ["head", "head", "hunk", "moved", "same", "remove", "moved", "add"])


class DiffLegendTests(unittest.TestCase):
    def test_legend_names_the_sides_from_the_diff_header(self) -> None:
        out = run_model(
            "console.log(JSON.stringify(["
            "ctx.diffLegend('--- this machine\\n+++ repo\\n@@'),"
            "ctx.diffLegend('--- repo\\n+++ this machine\\n@@'),"
            "ctx.diffLegend('Commits (x)\\ndiff --git a/P b/P\\n--- a/P.qml\\n+++ b/P.qml'),"
            "ctx.diffLegend('── Take repo: this machine\\n--- this machine now\\n+++ this machine after Apply')]));"
        )
        self.assertTrue(out[0].startswith("+ green: only in the repo · − red: only on this machine"))
        self.assertTrue(out[1].startswith("+ green: only on this machine · − red: only in the repo"))
        self.assertTrue(out[2].startswith("+ green: only in the listed commit · − red: only on this machine"))
        self.assertTrue(out[3].startswith("+ green: after the choice · − red: before it"))

    def test_bindings_row_warns_about_lines_the_shortcut_reader_skips(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            connect_and_apply(env, repo)
            local = env.ctx.config_hypr / "bindings.lua"
            write(local, local.read_text(encoding="utf-8") + (
                'if o.dictation_installed() then\n'
                '  o.bind_hold("F9", "Start", "start", "Stop", "stop")\n'
                'end\n'))
            snap = cs.cmd_snapshot(env.ctx, argparse_ns())
            bindings = next(f for f in snap["diff"]["files"] if f["path"] == "hypr/bindings.lua")
            self.assertTrue(bindings["shortcuts_match"])
            self.assertIn("ones it does not read (an if block, o.bind_hold)", bindings["effect"])


class StaleCloneTests(DivergedCloneTests):
    """A clone stuck behind origin must not turn already-pushed files into local edits."""

    test_snapshot_auto_merges_a_clean_divergence = None
    test_apply_and_publish_are_not_blocked_by_a_clean_divergence = None
    test_overlapping_edits_still_surface_per_file_conflicts = None
    test_dirty_clone_reports_why_the_merge_was_skipped = None

    def test_file_that_matches_origin_is_not_outgoing_when_a_dirty_marker_blocks_the_merge(self) -> None:
        with TempHome() as env:
            origin, clone = self._connect_to_shared_origin(env)
            marker = clone / cs.MARKER_NAME
            write(marker, json.dumps({"format": "omarchy-config", "version": 1}, indent=2) + "\n")
            commit_all(clone, "add marker")
            git(clone, "push", "-q", "origin", "main")
            self.assertTrue(cs.cmd_apply(env.ctx, argparse_ns())["ok"])
            pushed = "hl.decoration({ rounding = 12 })\n"
            self._push_from_another_machine(env, origin, "hypr/looknfeel.lua", pushed)
            # This machine already has the pushed file live (it was the publisher
            # earlier, or the user copied it), and the clone has an uncommitted
            # machine_local line in the marker.
            write(env.ctx.config_hypr / "looknfeel.lua", pushed)
            data = json.loads(marker.read_text(encoding="utf-8"))
            data["machine_local"] = ["omarchy/shell.toml"]
            write(marker, json.dumps(data, indent=2) + "\n")

            snap = cs.cmd_snapshot(env.ctx, argparse_ns(fetch=True))
            self.assertTrue(snap["ok"], snap)
            looknfeel = next(f for f in snap["diff"]["files"] if f["path"] == "hypr/looknfeel.lua")
            self.assertNotIn(looknfeel["status"], {"local", "added-local", "both"})
            self.assertTrue(looknfeel.get("already_pushed"))
            self.assertEqual(snap["status"]["local_changes"], 0)
            stale = snap["status"]["stale_clone"]
            self.assertEqual(stale["behind"], 1)
            self.assertIn(cs.MARKER_NAME, stale["dirty_files"])
            self.assertEqual(snap["sync_state"], "stale")
            # Nothing was committed or stashed in the user's clone.
            self.assertIn(cs.MARKER_NAME, git(clone, "status", "--porcelain").stdout)
            self.assertEqual(git(clone, "stash", "list").stdout.strip(), "")

            hint = run_model(
                f"console.log(JSON.stringify(ctx.stateHint('stale', {json.dumps(snap['status'])})));"
            )
            self.assertIn("1 commit behind origin", hint)
            self.assertIn(cs.MARKER_NAME, hint)


class DivergedPluginTests(unittest.TestCase):
    """Two checkouts whose commits are not ancestors of each other."""

    PID = "k53n0.browser-picker"
    SOURCE = "https://github.com/k53n0/omarchy-browser-picker.git"

    def _diverged_checkout(self, env: TempHome) -> tuple[Path, str, str]:
        plugin = make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "0.3.0", self.SOURCE)
        git(plugin, "switch", "-q", "-c", "picker-fix")
        write(plugin / "Main.qml", "import QtQuick\nItem { /* other machine */ }\n")
        commit_all(plugin, "fix on the other machine")
        theirs = git(plugin, "rev-parse", "HEAD").stdout.strip()
        git(plugin, "switch", "-q", "main")
        write(plugin / "Main.qml", "import QtQuick\nItem { /* this machine */ }\n")
        commit_all(plugin, "fix on this machine")
        ours = git(plugin, "rev-parse", "HEAD").stdout.strip()
        return plugin, ours, theirs

    def _row(self, env: TempHome) -> dict:
        snap = cs.cmd_snapshot(env.ctx, argparse_ns())
        return {r["id"]: r for r in snap["diff"]["plugin_list"]}[self.PID]

    def test_neither_ancestor_is_a_diverged_row_not_newer_on_the_other_side(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            plugin, ours, theirs = self._diverged_checkout(env)
            write_plugin_list(
                repo,
                [{"id": self.PID, "name": "Browser Picker", "version": "0.3.0", "commit": theirs,
                  "branch": "picker-fix", "source": self.SOURCE}],
            )
            commit_all(repo, "list browser picker")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

            row = self._row(env)
            self.assertTrue(row["diverged"])
            self.assertEqual(row["status"], "both")
            self.assertEqual(row["action"], "checkout")  # never "update": no fast-forward exists
            self.assertFalse(row["default_publish"])
            self.assertIn("diverged", row["summary"])
            for text in (ours[:7], theirs[:7], "on main", "on picker-fix"):
                self.assertIn(text, row["summary"])
            self.assertIn("< ", row["preview"])
            self.assertIn("> ", row["preview"])
            self.assertIn("+Item { /* other machine */ }", row["preview"])
            self.assertIn("Check out", row["effect"])

            model = run_model(
                f"const rows = ctx.buildBothItems([], [], [], [], [], {{}}, {json.dumps([row])});"
                "console.log(JSON.stringify(rows[0]));"
            )
            self.assertTrue(model["pickable"])
            self.assertFalse(model["both"])  # no Keep local / Take repo buttons
            self.assertEqual(model["preview"], row["preview"])

            # Check out is explicit, lands on a new branch, and keeps main.
            out = cs.cmd_checkout_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertTrue(out["ok"], out)
            self.assertEqual(git(plugin, "rev-parse", "HEAD").stdout.strip(), theirs)
            self.assertEqual(git(plugin, "branch", "--show-current").stdout.strip(), f"config-sync/{theirs[:7]}")
            self.assertEqual(git(plugin, "rev-parse", "main").stdout.strip(), ours)

    def _list_and_connect(self, env: TempHome, commit: str) -> None:
        repo = make_config_repo(env.home / "cfg")
        write_plugin_list(
            repo,
            [{"id": self.PID, "name": "Browser Picker", "version": "0.3.0", "commit": commit, "source": self.SOURCE}],
        )
        commit_all(repo, "list browser picker")
        cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))

    def _assert_checkout_untouched(self, plugin: Path, ours: str) -> None:
        self.assertEqual(git(plugin, "rev-parse", "HEAD").stdout.strip(), ours)
        self.assertEqual(git(plugin, "branch", "--show-current").stdout.strip(), "main")
        self.assertEqual(git(plugin, "branch", "--list", "config-sync/*").stdout.strip(), "")
        self.assertEqual(git(plugin, "status", "--porcelain").stdout.strip(), "")

    def test_checkout_refuses_to_overwrite_an_ignored_local_file(self) -> None:
        with TempHome() as env:
            plugin, ours, _ = self._diverged_checkout(env)
            git(plugin, "switch", "-q", "picker-fix")
            write(plugin / "preferences.json", '{"mode":"repo"}\n')
            commit_all(plugin, "track preferences")
            theirs = git(plugin, "rev-parse", "HEAD").stdout.strip()
            git(plugin, "switch", "-q", "main")
            write(plugin / ".gitignore", "preferences.json\n")
            commit_all(plugin, "ignore preferences")
            ours = git(plugin, "rev-parse", "HEAD").stdout.strip()
            write(plugin / "preferences.json", '{"mode":"local"}\n')
            self.assertEqual(git(plugin, "status", "--porcelain").stdout.strip(), "")
            self._list_and_connect(env, theirs)

            with self.assertRaises(cs.SyncError) as caught:
                cs.cmd_checkout_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertIn("preferences.json", str(caught.exception))
            self.assertEqual((plugin / "preferences.json").read_text(encoding="utf-8"), '{"mode":"local"}\n')
            self._assert_checkout_untouched(plugin, ours)

    def test_checkout_refuses_a_file_in_place_of_a_tracked_folder(self) -> None:
        with TempHome() as env:
            plugin, ours, _ = self._diverged_checkout(env)
            git(plugin, "switch", "-q", "picker-fix")
            write(plugin / "cache" / "state.json", "{}\n")
            commit_all(plugin, "track cache/state.json")
            theirs = git(plugin, "rev-parse", "HEAD").stdout.strip()
            git(plugin, "switch", "-q", "main")
            write(plugin / ".gitignore", "cache\n")
            commit_all(plugin, "ignore cache")
            ours = git(plugin, "rev-parse", "HEAD").stdout.strip()
            write(plugin / "cache", "local notes\n")
            self._list_and_connect(env, theirs)

            with self.assertRaises(cs.SyncError):
                cs.cmd_checkout_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertEqual((plugin / "cache").read_text(encoding="utf-8"), "local notes\n")
            self._assert_checkout_untouched(plugin, ours)

    def _diverged_with_target_manifest(self, env: TempHome, change) -> tuple[Path, str, str]:
        plugin, ours, _ = self._diverged_checkout(env)
        git(plugin, "switch", "-q", "picker-fix")
        change(plugin)
        commit_all(plugin, "change the manifest")
        theirs = git(plugin, "rev-parse", "HEAD").stdout.strip()
        git(plugin, "switch", "-q", "main")
        self._list_and_connect(env, theirs)
        return plugin, ours, theirs

    def test_checkout_refuses_a_commit_without_a_manifest(self) -> None:
        with TempHome() as env:
            plugin, ours, _ = self._diverged_with_target_manifest(env, lambda p: (p / "manifest.json").unlink())
            with self.assertRaises(cs.SyncError) as caught:
                cs.cmd_checkout_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertIn("manifest.json", str(caught.exception))
            self._assert_checkout_untouched(plugin, ours)

    def test_checkout_refuses_a_commit_whose_manifest_omarchy_would_reject(self) -> None:
        def manifest(**changes):
            base = {"schemaVersion": 1, "id": self.PID, "name": "Picker", "version": "0.4.0",
                    "kinds": ["bar-widget"], "entryPoints": {"barWidget": "Main.qml"}}
            base.update(changes)
            return lambda p: write(p / "manifest.json", json.dumps({k: v for k, v in base.items() if v is not None}))

        cases = {
            "not json": lambda p: write(p / "manifest.json", "{not json"),
            "string schema": manifest(schemaVersion="1"),
            "bool schema": manifest(schemaVersion=True),
            "no version": manifest(version=None),
            "reserved id": manifest(id="omarchy.picker"),
            "empty kinds": manifest(kinds=[]),
            "missing entry file": manifest(entryPoints={"barWidget": "Gone.qml"}),
            "escaping entry": manifest(entryPoints={"barWidget": "../Main.qml"}),
            "kind without entry": manifest(kinds=["bar-widget", "panel"]),
            "bad section": manifest(barWidget={"defaultSection": "middle"}),
            "symlink": lambda p: (manifest()(p), os.symlink("Main.qml", p / "Link.qml")),
        }
        for name, change in cases.items():
            with self.subTest(name), TempHome() as env:
                plugin, ours, _ = self._diverged_with_target_manifest(env, change)
                with self.assertRaises(cs.SyncError):
                    cs.cmd_checkout_plugin(env.ctx, argparse_ns(args=[self.PID]))
                self._assert_checkout_untouched(plugin, ours)

        # jq's `.schemaVersion == 1` accepts the JSON number 1.0 too.
        for name, change in {"schema 1": manifest(), "schema 1.0": manifest(schemaVersion=1.0)}.items():
            with self.subTest(name), TempHome() as env:
                plugin, _, theirs = self._diverged_with_target_manifest(env, change)
                out = cs.cmd_checkout_plugin(env.ctx, argparse_ns(args=[self.PID]))
                self.assertTrue(out["ok"], out)
                self.assertEqual(git(plugin, "rev-parse", "HEAD").stdout.strip(), theirs)

    def test_checkout_rolls_back_when_omarchy_validate_rejects_the_result(self) -> None:
        with TempHome() as env:
            plugin, ours, _ = self._diverged_checkout(env)
            theirs = git(plugin, "rev-parse", "picker-fix").stdout.strip()
            self._list_and_connect(env, theirs)
            rejected = subprocess.CompletedProcess([], 1, "", "omarchy-plugin-validate: nope\n")
            with patch.object(cs, "run_plugin_validator", return_value=rejected):
                with self.assertRaises(cs.SyncError) as caught:
                    cs.cmd_checkout_plugin(env.ctx, argparse_ns(args=[self.PID]))
            self.assertIn("nope", str(caught.exception))
            self._assert_checkout_untouched(plugin, ours)

    def test_unlisted_checkout_shows_the_diff_against_the_repos_copied_files(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "0.3.0", self.SOURCE)
            write(repo / "plugins" / self.PID / "manifest.json", (env.ctx.config_plugins / self.PID / "manifest.json").read_text(encoding="utf-8"))
            write(repo / "plugins" / self.PID / "Main.qml", "import QtQuick\nItem { /* other machine */ }\n")
            commit_all(repo, "vendored copy from the other machine")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            row = self._row(env)
            self.assertEqual(row["status"], "added-local")
            self.assertIn("differ from this checkout in 1 file", row["summary"])
            self.assertIn("── Main.qml", row["preview"])
            self.assertIn("-Item { /* other machine */ }", row["preview"])
            self.assertIn("+Item { /* 0.3.0 */ }", row["preview"])

    def _unlisted_row_with_remote_refs(self, refs: dict[str, str]) -> tuple[dict, str]:
        """An unlisted checkout whose remote-tracking refs are set by hand (no fetch)."""
        with TempHome() as env:
            make_config_repo(env.home / "cfg")
            plugin = make_git_plugin(env.ctx.config_plugins / self.PID, self.PID, "0.3.0", self.SOURCE)
            first = git(plugin, "rev-parse", "HEAD").stdout.strip()
            git(plugin, "switch", "-q", "-c", "feat/zoom")
            write(plugin / "Main.qml", "import QtQuick\nItem { /* zoom */ }\n")
            commit_all(plugin, "zoom")
            head = git(plugin, "rev-parse", "HEAD").stdout.strip()
            for ref, which in refs.items():
                git(plugin, "update-ref", f"refs/remotes/{ref}", head if which == "head" else first)
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(env.home / "cfg")]))
            return self._row(env), head

    def test_commit_only_on_a_fork_warns_that_other_machines_cannot_check_it_out(self) -> None:
        row, head = self._unlisted_row_with_remote_refs(
            {"origin/main": "first", "origin/HEAD": "head", "fork/feat/zoom": "head"}
        )
        self.assertEqual(row["status"], "added-local")
        self.assertTrue(row["commit_not_on_origin"])
        self.assertFalse(row["default_publish"])
        for text in (f"Commit {head[:7]} is on no origin branch", "only fork has it", "Check out cannot find it"):
            self.assertIn(text, row["summary"])
            self.assertIn(text, row["effect"])

    def test_commit_on_an_origin_branch_has_no_warning(self) -> None:
        row, _ = self._unlisted_row_with_remote_refs({"origin/feat/zoom": "head", "fork/feat/zoom": "head"})
        self.assertFalse(row["commit_not_on_origin"])
        self.assertTrue(row["default_publish"])
        self.assertNotIn("origin branch", row["effect"])

    def test_checkout_that_never_fetched_has_no_warning(self) -> None:
        row, _ = self._unlisted_row_with_remote_refs({})
        self.assertFalse(row["commit_not_on_origin"])
        self.assertNotIn("origin branch", row["summary"])

    def test_resync_from_this_machine_leaves_a_diverged_fork_only_commit_unticked(self) -> None:
        with TempHome() as env:
            plugin, ours, theirs = self._diverged_checkout(env)
            git(plugin, "update-ref", "refs/remotes/origin/main", theirs)
            git(plugin, "update-ref", "refs/remotes/fork/feature", ours)
            self._list_and_connect(env, theirs)
            row = self._row(env)
            self.assertTrue(row["diverged"])
            self.assertTrue(row["commit_not_on_origin"])
            self.assertFalse(row["default_publish"])
            listed = lambda: json.loads((env.home / "cfg" / cs.PLUGIN_LIST_REL).read_text(encoding="utf-8"))["plugins"][0]

            seen: list = []
            real_publish = cs.publish_changes
            with patch.object(cs, "publish_changes", side_effect=lambda ctx, a, *rest: (seen.append(list(a.list_plugin)), real_publish(ctx, a, *rest))[1]):
                cs.cmd_resync(env.ctx, argparse_ns(side="local", dry_run=True))
                self.assertEqual(seen, [])  # nothing else to publish, so no publish at all
                cs.cmd_resync(env.ctx, argparse_ns(side="local"))
                self.assertEqual(seen, [])
                self.assertEqual(listed()["commit"], theirs)

                out = cs.cmd_resync(env.ctx, argparse_ns(side="local", list_plugin=[self.PID]))
            self.assertTrue(out["ok"], out)
            self.assertEqual(seen, [[self.PID]])
            self.assertEqual(listed()["commit"], ours)

    def test_publishing_a_diverged_row_lists_this_machines_commit_and_branch(self) -> None:
        with TempHome() as env:
            repo = make_config_repo(env.home / "cfg")
            _, ours, theirs = self._diverged_checkout(env)
            write_plugin_list(
                repo,
                [{"id": self.PID, "name": "Browser Picker", "version": "0.3.0", "commit": theirs, "source": self.SOURCE}],
            )
            commit_all(repo, "list browser picker")
            cs.cmd_connect(env.ctx, argparse_ns(args=[str(repo)]))
            published = cs.cmd_publish(env.ctx, argparse_ns(explicit=True, files="", list_plugin=[self.PID]))
            self.assertTrue(published["ok"], published)
            entry = json.loads((repo / cs.PLUGIN_LIST_REL).read_text(encoding="utf-8"))["plugins"][0]
            self.assertEqual((entry["commit"], entry["branch"]), (ours, "main"))


if __name__ == "__main__":
    unittest.main()
