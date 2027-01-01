import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from codegraph_local import server


class CodeGraph(TestCase):
    def test_only_indexed_native_grants(self):
        with TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            root = Path(tmp)
            session = SimpleNamespace(native=True, profile="ide", path=tmp)
            self.assertIsNone(server(session))
            config = root / ".config/codegraph-local/projects.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps(dict(command="/bin/true", projects={"test": tmp})))
            self.assertIsNone(server(session))
            (root / ".codegraph").mkdir()
            (root / ".codegraph/codegraph.db").touch()
            self.assertIn("--no-telemetry", server(session)["args"])
            session.native = False
            self.assertIsNone(server(session))
            session.native = True
            session.path = str(root.parent)
            self.assertIsNone(server(session))
