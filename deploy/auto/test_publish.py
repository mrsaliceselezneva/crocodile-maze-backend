"""Проверка смены версий на временных каталогах без служб и базы данных."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import publish
else:
    import publish


OLD = {"backend": "a" * 40, "frontend": "b" * 40}
NEW = {"backend": "c" * 40, "frontend": "d" * 40}


def version_text(versions):
    return "".join(f"{part} {versions[part]}\n" for part in OLD)


class PublishTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        live, state, releases = root / "maze", root / "state", root / "releases"
        self.enterContext(patch.multiple(publish, LIVE=live, STATE=state, RELEASES=releases))
        self.systemctl = self.enterContext(patch.object(publish, "systemctl"))
        self.migrate = self.enterContext(patch.object(publish, "migrate"))
        self.verify = self.enterContext(patch.object(publish, "verify"))
        live.mkdir()
        state.mkdir()
        self.old = {part: releases / "old" / part for part in OLD}
        self.new = {part: releases / "new" / part for part in NEW}
        for part in OLD:
            self.old[part].mkdir(parents=True)
            self.new[part].mkdir(parents=True)
            (live / part).symlink_to(self.old[part], target_is_directory=True)
        self.pending = state / "pending.json"
        self.versions = live / "VERSIONS"
        self.marker = live / "frontend" / "release.json"
        self.versions.write_text(version_text(OLD))
        self.marker.write_text(json.dumps(OLD))

    def assert_links(self, targets):
        for part, destination in targets.items():
            link = publish.LIVE / part
            self.assertTrue(link.is_dir())
            self.assertEqual(link.readlink(), destination)

    def assert_pending(self, targets):
        self.assert_links(targets)
        self.assertTrue(self.pending.is_file())
        self.assertEqual(self.versions.read_text(), version_text(OLD))
        if self.marker.exists():
            self.assertEqual(json.loads(self.marker.read_text()), OLD)

    def assert_published(self, targets, versions):
        self.assert_links(targets)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.versions.read_text(), version_text(versions))
        self.assertEqual(json.loads(self.marker.read_text()), versions)

    def services(self):
        return [(args[0], unit) for args, _ in self.systemctl.call_args_list for unit in args[1:]]

    def test_joint_update_backs_up_before_migration_and_marks_after_verification(self):
        def migrate(candidate):
            self.assertEqual(candidate, self.new["backend"])
            self.assert_links(self.old)
            calls = self.services()
            backup = calls.index(("start", "maze-backup.service"))
            for unit in ("maze.service", "maze-rewards.service"):
                self.assertLess(calls.index(("stop", unit)), backup)

        def verify():
            self.assert_pending(self.new)
            self.migrate.assert_called_once_with(self.new["backend"])
            for unit in ("maze.service", "maze-rewards.service"):
                self.assertIn(("start", unit), self.services())

        self.migrate.side_effect = migrate
        self.verify.side_effect = verify
        publish.activate(NEW, self.new)
        self.verify.assert_called_once_with()
        self.assert_published(self.new, NEW)
        self.assertEqual(json.loads((self.old["frontend"] / "release.json").read_text()), OLD)

    def test_failed_verification_restores_both_links_and_old_versions(self):
        def verify():
            if self.verify.call_count == 1:
                self.assert_pending(self.new)
                raise RuntimeError("smoke failed")
            self.assert_links(self.old)

        self.verify.side_effect = verify
        with self.assertRaisesRegex(RuntimeError, "smoke failed"):
            publish.activate(NEW, self.new)
        self.assertTrue(self.verify.called)
        self.assert_published(self.old, OLD)
        self.assertGreaterEqual(self.services().count(("start", "maze.service")), 2)

    def test_migration_error_brings_the_old_service_back(self):
        self.migrate.side_effect = RuntimeError("migration failed")
        with self.assertRaisesRegex(RuntimeError, "migration failed"):
            publish.activate(NEW, self.new)
        self.migrate.assert_called_once_with(self.new["backend"])
        self.assertIn(("start", "maze.service"), self.services())
        self.assert_published(self.old, OLD)

    def test_interruption_between_the_two_switches_can_be_recovered_once(self):
        # Воспроизводим прерывание с настоящим журналом, не дублируя его формат.
        journal = []
        self.verify.side_effect = lambda: journal.append(self.pending.read_bytes())
        publish.activate(NEW, self.new)
        self.verify.reset_mock(side_effect=True)
        self.migrate.reset_mock()
        self.systemctl.reset_mock()
        self.pending.write_bytes(journal.pop())
        self.versions.write_text(version_text(OLD))
        frontend = publish.LIVE / "frontend"
        frontend.unlink()
        frontend.symlink_to(self.old["frontend"], target_is_directory=True)

        publish.recover()
        self.assert_published(self.old, OLD)
        self.migrate.assert_not_called()
        self.assertIn(("start", "maze.service"), self.services())
        self.systemctl.reset_mock()
        publish.recover()
        self.systemctl.assert_not_called()

    def test_frontend_only_keeps_the_api_running(self):
        frontend = {"frontend": self.new["frontend"]}
        versions = {**OLD, "frontend": NEW["frontend"]}
        targets = {**self.old, **frontend}
        self.verify.side_effect = lambda: self.assert_pending(targets)
        publish.activate(versions, frontend)
        self.verify.assert_called_once_with()
        self.migrate.assert_not_called()
        self.systemctl.assert_not_called()
        self.assert_published(targets, versions)

    def test_assets_for_open_tabs_are_preserved_for_one_extra_release(self):
        old = self.old["frontend"] / "assets"
        new = self.new["frontend"] / "assets"
        old.mkdir()
        new.mkdir()
        (old / "game-aaaaaaaa.js").write_bytes(b"first")
        (new / "game-bbbbbbbb.js").write_bytes(b"second")
        publish.preserve_assets(self.new["frontend"].parent)
        self.assertEqual((new / "game-aaaaaaaa.js").read_bytes(), b"first")
        self.assertFalse((new.parent / "release.json").exists())

        publish.switch("frontend", new.parent)
        latest = publish.RELEASES / "latest" / "frontend" / "assets"
        latest.mkdir(parents=True)
        (latest / "game-cccccccc.js").write_bytes(b"third")
        publish.preserve_assets(latest.parent.parent)
        self.assertEqual((latest / "game-bbbbbbbb.js").read_bytes(), b"second")
        self.assertFalse((latest / "game-aaaaaaaa.js").exists())
        self.assertEqual((latest / "game-cccccccc.js").read_bytes(), b"third")

    def test_rejects_asset_conflicts_and_symlinks_without_touching_live_files(self):
        old = self.old["frontend"] / "assets"
        new = self.new["frontend"] / "assets"
        old.mkdir()
        new.mkdir()
        asset = old / "game-aaaaaaaa.js"
        asset.write_bytes(b"live")
        collision = new / asset.name
        collision.write_bytes(b"different")
        with self.assertRaises(ValueError):
            publish.preserve_assets(new.parent.parent)
        collision.unlink()
        collision.symlink_to(asset)
        with self.assertRaises(ValueError):
            publish.preserve_assets(new.parent.parent)
        self.assertEqual(asset.read_bytes(), b"live")
        self.assert_published(self.old, OLD)
