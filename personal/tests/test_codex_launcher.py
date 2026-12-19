import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from native_runtime import Runtime
from tests.support import symlinks_available


class Launcher(TestCase):
    @skipUnless(symlinks_available(), "creating symlinks is not permitted")
    @patch('platform.machine', return_value='x86_64')
    def test_npm_and_explicit_binary(self, _):
        with TemporaryDirectory() as tmp:
            runtime = Runtime(tmp)
            pkg = Path(tmp)/'@openai/codex'
            js = pkg/'bin/codex.js'
            binary = pkg/'node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex'
            for path in (js,binary):
                path.parent.mkdir(parents=True)
                path.touch(mode=0o700)
            link = Path(tmp)/('codex.exe' if sys.platform == 'win32' else 'codex')
            link.symlink_to(js)
            with patch.dict(os.environ, CONTROL_ROOM_CODEX_BIN=str(link)):
                self.assertEqual(runtime._command(),str(binary))
                binary.unlink()
                self.assertEqual(runtime._command(),str(link))
            explicit = sys.executable if sys.platform == 'win32' else '/bin/true'
            with patch.dict(os.environ, CONTROL_ROOM_CODEX_BIN=explicit):
                self.assertEqual(runtime._command(),explicit)
