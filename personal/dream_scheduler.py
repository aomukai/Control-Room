"""Single-worker dream scheduling. Wall time selects JST days; elapsed time is monotonic."""

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time


DEFAULTS: dict = dict(enabled=False, mode='idle', time='03:00', idleMinutes=60, cardId='',
                structural=True, associative=True, semantic=False, maxMinutes=120)
JST = timezone(timedelta(hours=9), 'JST')


def _now():
    return datetime.now(JST)


def _validated(values):
    if not isinstance(values, dict) or values.keys() != DEFAULTS.keys():
        raise ValueError('Expected complete dream settings')
    for key, default in DEFAULTS.items():
        if type(values[key]) is not type(default):
            raise ValueError(f'Invalid {key}')
    if values['mode'] not in ('idle', 'daily', 'daily-idle', 'manual'):
        raise ValueError('Invalid dream mode')
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', values['time']):
        raise ValueError('Expected HH:MM')
    for key in ('idleMinutes', 'maxMinutes'):
        if not 1 <= values[key] <= 1440:
            raise ValueError(f'{key} must be between 1 and 1440')
    return values.copy()


class DreamScheduler:
    def __init__(self, root, run, busy):
        self._path = Path(root) / 'dream_scheduler.json'
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._run, self._busy = run, busy
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closed = self._pending = self._running = False
        self._activity = time.monotonic()
        self._generation = 0
        self._idle_used = False
        self._settings = DEFAULTS.copy()
        self._day = ''
        self._status = dict(state='idle', detail='', lastRun=None)
        try:
            saved = json.loads(self._path.read_text(encoding='utf-8'))
            settings = _validated({**DEFAULTS, **saved['settings']})
            status = {k: saved['status'][k] for k in self._status}
            if status['state'] == 'running':
                status.update(state='interrupted', detail='Interrupted before completion')
            self._day = str(saved.get('dailyClaim', ''))
            self._settings, self._status = settings, status
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError):
            self._status.update(state='error', detail='Invalid saved dream settings')
        self._worker = threading.Thread(target=self._loop, name='dream-scheduler', daemon=True)
        self._worker.start()

    def _save(self):
        # NamedTemporaryFile is private (0600); replace only a complete snapshot.
        with tempfile.NamedTemporaryFile('w', dir=self._path.parent, delete=False) as out:
            try:
                json.dump(dict(settings=self._settings, status=self._status,
                               dailyClaim=self._day), out)
                out.close()
                os.replace(out.name, self._path)
            finally:
                Path(out.name).unlink(missing_ok=True)

    def settings(self):
        with self._lock:
            return self._settings.copy()

    def status(self):
        with self._lock:
            if self._pending and not self._running:
                return dict(self._status, state="queued", detail="Waiting for a quiet moment.")
            return self._status.copy()

    def configure(self, full_settings_dict):
        settings = _validated(full_settings_dict)
        with self._lock:
            previous = self._settings
            self._settings = settings
            try:
                self._save()
            except OSError:
                self._settings = previous
                raise
            if settings != previous:
                self._generation += 1
            self._wake.set()
            return settings.copy()

    def request_run(self):
        with self._lock:
            if self._closed or self._pending or self._running:
                return False
            self._pending = True
            self._wake.set()
            return True

    def touch(self):
        with self._lock:
            self._activity = time.monotonic()
            self._generation += 1
            self._idle_used = False
            self._wake.set()

    def close(self):
        with self._lock:
            self._closed = True
            self._wake.set()
        if threading.current_thread() is not self._worker:
            self._worker.join(timeout=1)

    def _due(self, now):
        s = self._settings
        if not s['enabled'] or s['mode'] == 'manual':
            return False
        if s['mode'] != 'daily' and time.monotonic() - self._activity < 60 * s['idleMinutes']:
            return False
        if s['mode'] == 'idle':
            return not self._idle_used
        # Catch up after the configured minute, including when foreground work delayed us.
        return now.date().isoformat() > self._day and now.strftime('%H:%M') >= s['time']

    def _loop(self):
        while True:
            self._wake.clear()
            with self._lock:
                if self._closed:
                    return
                due = self._pending or self._due(_now())
                generation = self._generation
            try:
                # Never enter host callbacks with the scheduler lock held.
                if due and not self._busy():
                    self._start_if_due(generation)
            except Exception:
                logging.exception('Dream scheduler check failed')
            self._wake.wait(5)

    def _start_if_due(self, generation):
        with self._lock:
            now = _now()
            automatic = self._due(now)
            if self._closed or generation != self._generation or not (self._pending or automatic):
                return
            settings = self._settings.copy()
            deadline = time.monotonic() + settings['maxMinutes'] * 60
            previous = self._day, self._status
            if automatic and settings['mode'] != 'idle':
                self._day = now.date().isoformat()
            self._status = dict(state='running', detail='', lastRun=now.isoformat())
            try:
                self._save()  # Claim the day before any work, even across a restart.
            except OSError:
                self._day, self._status = previous
                raise
            self._idle_used = True
            self._pending = False
            self._running = True

        yielded = threading.Event()

        def should_yield():
            with self._lock:
                stop = self._closed or generation != self._generation or time.monotonic() >= deadline
            if stop or yielded.is_set() or self._busy():
                yielded.set()
            return yielded.is_set()

        try:
            detail = str(self._run(settings, should_yield))
            state = 'yielded' if yielded.is_set() else 'complete'
        except Exception as exc:
            state, detail = 'error', str(exc)
        with self._lock:
            self._running = False
            self._status.update(state=state, detail=detail)
            self._save()
