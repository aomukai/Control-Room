import datetime as dt
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

import dream_scheduler as ds


class DreamTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.seconds = 0
        self.start = dt.datetime(2026, 7, 9, 2, 59, tzinfo=ds.JST)
        self.calls = []
        self.blocked = False
        self.checked = Event()
        clock = patch.object(ds, 'time')
        clock.start().monotonic.side_effect = lambda: self.seconds
        self.addCleanup(clock.stop)
        wall = patch.object(ds, '_now', self.now)
        wall.start()
        self.addCleanup(wall.stop)
        self.open()

    def now(self):
        return self.start + dt.timedelta(seconds=self.seconds)

    def open(self):
        self.s = ds.DreamScheduler(self.root, self.work, self.busy)
        self.addCleanup(self.s.close)

    def busy(self):
        self.checked.set()
        return self.blocked

    def work(self, settings, stop):
        self.calls.append(settings)
        return str(len(self.calls))

    def advance(self, seconds):
        self.seconds += seconds
        self.s._wake.set()

    def completed(self, n):
        for _ in range(200):
            if self.s.status()['detail'] == str(n):
                break
            time.sleep(.005)
        self.assertEqual(self.s.status()['state'], 'complete', self.s.status())
        self.assertEqual(len(self.calls), n)

    def test_daily_jst_claim_survives_restart(self):
        settings = dict(ds.DEFAULTS, enabled=True, mode='daily', cardId='chosen')
        self.s.configure(settings)
        self.assertFalse(self.s._due(self.now()))
        self.advance(60)
        self.completed(1)
        status = self.s.status()
        self.assertEqual(status['lastRun'], '2026-07-09T03:00:00+09:00')
        self.s.close()
        if sys.platform != 'win32':
            self.assertEqual(next(self.root.iterdir()).stat().st_mode & 0o777, 0o600)
        self.open()
        self.assertEqual(self.s.settings(), settings)
        self.assertEqual(self.s.status(), status)
        self.assertFalse(self.s._due(self.now()))
        self.advance(86400)
        self.completed(2)

    def test_daily_idle_requires_both_and_waits_for_busy(self):
        self.blocked = True
        self.s.configure(dict(ds.DEFAULTS, enabled=True, mode='daily-idle', idleMinutes=2))
        self.advance(60)
        self.assertFalse(self.s._due(self.now()))
        self.advance(60)
        self.assertTrue(self.checked.wait(1))
        self.assertFalse(self.calls)
        self.blocked = False
        self.advance(120)
        self.completed(1)
        self.advance(3600)
        self.assertFalse(self.s._due(self.now()))

    def test_idle_once_per_quiet_period(self):
        self.s.configure(dict(ds.DEFAULTS, enabled=True))
        self.advance(3599)
        self.assertFalse(self.s._due(self.now()))
        self.advance(1)
        self.completed(1)
        self.advance(7200)
        self.assertFalse(self.s._due(self.now()))
        self.s.touch()
        self.assertFalse(self.s._due(self.now()))
        self.advance(3600)
        self.completed(2)

    def test_disabled_manual_reentrant_yield(self):
        self.assertEqual(self.s.settings(), ds.DEFAULTS)
        done = Event()
        results = []

        def work(settings, stop):
            results.extend([self.s.status()['state'], self.s.request_run(), stop()])
            self.s.touch()
            results.append(stop())
            done.set()
            return 'paused'

        self.s._run = work
        self.assertTrue(self.s.request_run())
        self.assertTrue(done.wait(1))
        self.s.close()
        self.assertEqual(results, ['running', False, False, True])
        self.assertEqual(self.s.status()['state'], 'yielded')
        self.assertFalse(self.s.request_run())

    def test_deadline_and_manual_only(self):
        self.s.configure(dict(ds.DEFAULTS, enabled=True, mode='manual', maxMinutes=1))
        self.advance(86400)
        self.assertFalse(self.s._due(self.now()))
        done = Event()
        results = []

        def work(settings, stop):
            self.advance(59)
            results.append(stop())
            self.advance(1)
            results.append(stop())
            done.set()
            return 'budget'

        self.s._run = work
        self.s.request_run()
        self.assertTrue(done.wait(1))
        self.assertEqual(results, [False, True])

    def test_invalid_config_does_not_replace_settings(self):
        for change in (dict(time='24:00'), dict(mode='unknown'), dict(maxMinutes=False)):
            with self.assertRaises(ValueError):
                self.s.configure(dict(ds.DEFAULTS, **change))
        self.assertEqual(self.s.settings(), ds.DEFAULTS)
