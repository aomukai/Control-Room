"""Images the composer inlines as markdown data-URLs are re-emitted as
first-class ACP `image` content blocks, so a vision-capable core receives the
actual pixels instead of a base64 blob buried in the question text.

Run with PYTHONPATH=personal python3 -B -m pytest personal/tests -q.
"""

import unittest

from acp_runtime import ACPRuntime, _split_inline_images, MAX_INLINE_IMAGE_BASE64
from native_runtime import _Session


class SplitInlineImagesTest(unittest.TestCase):
    def test_lifts_data_url_and_keeps_the_rest_of_the_text(self):
        question = (
            "look at this\n"
            "![shot.png](data:image/png;base64,AAAA)\n"
            "- shot.png (image/png, 1 KB): /p/shot.png"
        )
        text, images = _split_inline_images(question)
        self.assertEqual(images, [("image/png", "AAAA")])
        self.assertNotIn("base64", text)
        self.assertIn("[attached image: image/png]", text)
        self.assertIn("/p/shot.png", text)  # the path reference line survives

    def test_multiple_images_preserve_order(self):
        question = "![a](data:image/png;base64,AA) ![b](data:image/jpeg;base64,BB)"
        _, images = _split_inline_images(question)
        self.assertEqual(images, [("image/png", "AA"), ("image/jpeg", "BB")])

    def test_text_without_images_is_unchanged(self):
        text, images = _split_inline_images("just text, no attachments")
        self.assertEqual(text, "just text, no attachments")
        self.assertEqual(images, [])

    def test_non_image_data_url_is_not_lifted(self):
        text, images = _split_inline_images("![f](data:text/plain;base64,AAAA)")
        self.assertEqual(images, [])
        self.assertIn("data:text/plain", text)

    def test_oversized_payload_is_rejected(self):
        big = "A" * (MAX_INLINE_IMAGE_BASE64 + 1)
        with self.assertRaisesRegex(ValueError, "2 MiB"):
            _split_inline_images(f"![h](data:image/png;base64,{big})")

    def test_full_size_image_and_long_message(self):
        import base64
        from native_runtime import Runtime
        data = base64.b64encode(bytes(2 * 1024 * 1024)).decode()
        message = "x" * 8000 + f"![h](data:image/png;base64,{data})"
        text, images = _split_inline_images(message)
        self.assertEqual(images, [("image/png", data)])
        self.assertNotIn("base64", text)
        # Stop before any I/O, after runtime message validation.
        runtime = Runtime.__new__(Runtime)
        with self.assertRaisesRegex(ValueError, "Unknown conversation"):
            runtime.start("m", None, None, "invalid", message, [])
        with self.assertRaisesRegex(ValueError, "UTF-8 bytes"):
            runtime.start("m", None, None, "invalid", "é" * (2 * 1024 * 1024 + 1), [])


class PromptPartsTest(unittest.TestCase):
    def _runtime(self):
        return ACPRuntime.__new__(ACPRuntime)  # skip __init__ (no data root/db)

    def _session(self):
        session = _Session(
            id="s1", mycelium="m1", workspace="w", path="/w",
            conversation="c", thread_id="t1", status="running", started_turn=True,
        )
        session.identity_text = ""
        session.editor_context = ""
        return session

    def test_inlined_image_becomes_an_image_block(self):
        parts = self._runtime()._prompt_parts(
            self._session(), "see ![s](data:image/png;base64,ZZZZ)", []
        )
        images = [p for p in parts if p["type"] == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["data"], "ZZZZ")
        self.assertEqual(images[0]["mimeType"], "image/png")
        # the raw blob must not survive anywhere in the text parts
        self.assertTrue(all("ZZZZ" not in p.get("text", "") for p in parts))

    def test_question_without_image_stays_text_only(self):
        parts = self._runtime()._prompt_parts(self._session(), "hello there", [])
        self.assertTrue(all(p["type"] == "text" for p in parts))


if __name__ == "__main__":
    unittest.main()
