import unittest
from unittest.mock import Mock, patch

from model_pool import Pool


class ModelPoolTest(unittest.TestCase):
    def test_idle_and_active(self):
        pool = Pool(18190, 900)
        process = pool.process = Mock()
        pool.last = 70
        with patch("model_pool.time.monotonic", return_value=969):
            pool.expire()
        with patch("model_pool.time.monotonic", return_value=970):
            with pool.lock:
                pool.expire()
                process.terminate.assert_not_called()
            pool.expire()
        process.terminate.assert_called_once()
        process.wait.assert_called_once()
        self.assertIsNone(pool.process)

    def test_reuse_then_switch(self):
        pool = Pool(18190, 900)
        first = pool.process = Mock()
        first.poll.return_value = None
        pool.model = "one"
        with patch("model_pool.socket.socket"), patch("model_pool.subprocess.Popen") as spawn:
            pool.load("one", ["one"])
            spawn.assert_not_called()
            def replace(*args, **kwargs):
                first.wait.assert_called_once()
                return Mock(poll=Mock(return_value=1))
            spawn.side_effect = replace
            with self.assertRaises(RuntimeError):
                pool.load("two", ["two"])
            self.assertIsNone(pool.model)
