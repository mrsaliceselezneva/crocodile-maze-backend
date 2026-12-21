from io import StringIO
from runpy import run_path
from unittest import skipUnless
from unittest.mock import Mock, call, patch

from django.conf import settings
from django.db import OperationalError, connection
from django.test import SimpleTestCase, TestCase, override_settings

from . import worker
from .management.commands import sync_solutions as command


class StopWorker(Exception):
    pass


class StartupTests(SimpleTestCase):
    @override_settings(CODEFORCES_AUTOSTART=True)
    def test_web_entry_points_share_one_thread_and_do_not_query_on_start(self):
        with (
            patch.object(worker, "_thread", None),
            patch.object(worker, "Thread") as thread,
            patch("django.core.wsgi.get_wsgi_application"),
            patch("django.core.asgi.get_asgi_application"),
        ):
            for entry_point in ("wsgi.py", "asgi.py"):
                run_path(str(settings.BASE_DIR / "config" / entry_point))
            thread.assert_called_once_with(target=worker._run, name="codeforces-rewards", daemon=True)
            thread.return_value.start.assert_called_once()

    @override_settings(CODEFORCES_AUTOSTART=False)
    def test_disabled_on_demo(self):
        with patch.object(worker, "Thread") as thread:
            worker.start_worker()
            thread.assert_not_called()

    def test_unexpected_error_is_logged_and_retried_off_the_request_thread(self):
        with (
            patch.object(worker, "call_command", side_effect=[RuntimeError("ошибка"), None]) as run,
            patch.object(worker, "connections") as db,
            patch.object(worker.time, "sleep", side_effect=[None, StopWorker]) as sleep,
            self.assertLogs("django.codeforces", "ERROR"),
            self.assertRaises(StopWorker),
        ):
            worker._run()
        self.assertEqual(run.call_args_list, [call("sync_solutions", watch=True)] * 2)
        self.assertEqual(db.close_all.call_count, 2)
        sleep.assert_called_with(30)

    def test_lost_session_stops_queue_before_request(self):
        session = Mock()
        session.is_usable.return_value = False
        start = command.day_start()
        with (
            patch.object(command, "schedule", return_value=[(start, 1)]),
            patch.object(command, "sync") as sync,
            self.assertRaises(OperationalError),
        ):
            command.Command().run_queue(start, watch=True, session=session)
        sync.assert_not_called()


@skipUnless(connection.vendor == "postgresql", "Сеансовая блокировка PostgreSQL")
class WorkerLockTests(TestCase):
    def test_only_one_watcher_across_connections_and_takeover_after_close(self):
        with command.watch_lock() as active:
            self.assertTrue(active.is_usable())
            with command.watch_lock() as other:
                self.assertIsNone(other)
        with command.watch_lock() as replacement:
            self.assertTrue(replacement.is_usable())

    def test_standby_does_not_schedule_and_retries_after_release(self):
        runner = command.Command(stdout=StringIO())
        with command.watch_lock() as active:
            with (
                patch.object(command, "pause", side_effect=lambda seconds: active.close()) as pause,
                patch.object(runner, "watch", side_effect=StopWorker) as watch,
                self.assertRaises(StopWorker),
            ):
                runner.handle(watch=True)
            pause.assert_called_once_with(30)
            watch.assert_called_once()
            self.assertIsNone(watch.call_args.args[0].connection)
