"""No network or services. Exercise the decision to activate a candidate."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import publish
else:
    import publish

OLD = {"backend": "a" * 40, "frontend": "b" * 40}
NEW = {**OLD, "backend": "c" * 40}


class UpdateTests(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(publish, STATE=state, RELEASES=state))
        self.enterContext(patch.object(publish, "current", return_value=OLD))
        self.heads = self.enterContext(patch.object(publish.github_gate, "heads", return_value=NEW))
        self.ready = self.enterContext(patch.object(publish.github_gate, "ready", return_value=True))
        self.build = self.enterContext(patch.object(publish, "build"))
        self.activate = self.enterContext(patch.object(publish, "activate"))

    def test_idle_avoids_api(self):
        self.heads.return_value = OLD
        publish.update()
        self.ready.assert_not_called()
        self.build.assert_not_called()

    def test_waits_for_green_and_backs_off_until_new_push(self):
        self.ready.return_value = False
        publish.update()
        publish.update()
        self.ready.assert_called_once_with(NEW)
        self.build.assert_not_called()
        self.activate.assert_not_called()
        self.heads.return_value = {**NEW, "frontend": "d" * 40}
        self.ready.return_value = True
        publish.update()
        self.activate.assert_called_once()

    def test_superseded_build_does_not_deploy(self):
        self.heads.side_effect = [NEW, {**NEW, "frontend": "d" * 40}]
        publish.update()
        self.build.assert_called_once()
        self.activate.assert_not_called()

    def test_ci_restarted_during_build_does_not_deploy(self):
        self.ready.side_effect = [True, False]
        publish.update()
        self.build.assert_called_once()
        self.activate.assert_not_called()

    def test_build_only_changed_part_then_publish_once(self):
        publish.update()
        self.assertEqual(self.ready.call_count, 2)
        target, changes = self.build.call_args.args
        self.assertEqual(changes, {"backend": NEW["backend"]})
        self.activate.assert_called_once_with(NEW, {"backend": target / "backend"})
        self.assertFalse((publish.STATE / "retry.json").exists())
