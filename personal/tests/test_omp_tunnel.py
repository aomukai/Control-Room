"""Tests for the explicitly mapped Oh My Pi model tunnel.

A mapping in ``~/.config/control-room/omp-tunnels.json`` may name any endpoint
the operator lists — loopback or remote, plain http or https — and its systemd
user unit is started only when the endpoint is not already answering.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from omp_tunnel import mapped_tunnel, prepare_tunnel


class _Probe:
    """A stand-in for an http.client connection yielding scripted probe outcomes."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    def __call__(self, *args, **kwargs):
        return _ProbeConnection(self)


class _ProbeConnection:
    def __init__(self, probe):
        self._probe = probe
        self._outcome = None

    def request(self, method, path):
        self._outcome = self._probe.outcomes.pop(0)
        if isinstance(self._outcome, Exception):
            raise self._outcome

    def getresponse(self):
        return type("Response", (), {"status": self._outcome})()

    def close(self):
        pass


class MappedTunnelTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_home = Path(directory.name)
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_home)})
        env.start()
        self.addCleanup(env.stop)

    def write_mapping(self, mapping):
        location = self.config_home / "control-room" / "omp-tunnels.json"
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_text(json.dumps(mapping))

    def test_an_unlisted_endpoint_needs_no_tunnel(self):
        self.write_mapping({"http://127.0.0.1:9000/v1": "model.service"})
        self.assertIsNone(mapped_tunnel({"family": "oh-my-pi", "endpoint": "http://127.0.0.1:11434/v1"}))

    def test_remote_and_https_endpoints_are_mapped_like_any_other(self):
        self.write_mapping({"http://192.168.1.9:9000/v1": "lan.service",
                            "https://models.example.com/v1": "vpn.service"})
        self.assertEqual(mapped_tunnel({"family": "oh-my-pi", "endpoint": "http://192.168.1.9:9000/v1"}), "lan.service")
        self.assertEqual(mapped_tunnel({"family": "oh-my-pi", "endpoint": "https://models.example.com/v1"}), "vpn.service")

    def test_non_omp_family_and_unusable_endpoints_are_ignored(self):
        self.write_mapping({"ftp://host/v1": "x.service", "https://models.example.com/v1": "vpn.service"})
        self.assertIsNone(mapped_tunnel({"family": "codex", "endpoint": "https://models.example.com/v1"}))
        self.assertIsNone(mapped_tunnel({"family": "oh-my-pi", "endpoint": "ftp://host/v1"}))
        self.assertIsNone(mapped_tunnel({"family": "oh-my-pi", "endpoint": None}))

    def test_a_malformed_unit_name_is_refused(self):
        self.write_mapping({"https://models.example.com/v1": "not a unit"})
        with self.assertRaises(ValueError):
            mapped_tunnel({"family": "oh-my-pi", "endpoint": "https://models.example.com/v1"})

    def test_a_malformed_mapping_file_is_refused(self):
        location = self.config_home / "control-room" / "omp-tunnels.json"
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_text("[]")
        with self.assertRaises(ValueError):
            mapped_tunnel({"family": "oh-my-pi", "endpoint": "https://models.example.com/v1"})


class PrepareTunnelTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_home = Path(directory.name)
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_home)})
        env.start()
        self.addCleanup(env.stop)
        location = self.config_home / "control-room" / "omp-tunnels.json"
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_text(json.dumps({"https://models.example.com/v1": "tunnel.service"}))
        self.config = {"family": "oh-my-pi", "endpoint": "https://models.example.com/v1"}

    def test_an_answering_endpoint_is_left_alone(self):
        with patch("omp_tunnel.HTTPSConnection", _Probe([200])), \
                patch("omp_tunnel.subprocess.run") as run:
            prepare_tunnel(self.config, lambda: False)
        run.assert_not_called()

    def test_a_silent_endpoint_starts_the_mapped_unit_and_waits(self):
        with patch("omp_tunnel.HTTPSConnection", _Probe([OSError("refused"), 200])), \
                patch("omp_tunnel.time.sleep"), \
                patch("omp_tunnel.subprocess.run") as run:
            prepare_tunnel(self.config, lambda: False)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0],
                         ["systemctl", "--user", "--no-block", "start", "tunnel.service"])

    def test_cancelling_before_start_skips_systemctl(self):
        with patch("omp_tunnel.HTTPSConnection", _Probe([OSError("refused")])), \
                patch("omp_tunnel.subprocess.run") as run:
            prepare_tunnel(self.config, lambda: True)
        run.assert_not_called()

    def test_a_changed_destination_is_refused(self):
        with self.assertRaises(ValueError):
            prepare_tunnel(self.config, lambda: False, expected_unit="other.service")


if __name__ == "__main__":
    unittest.main()
