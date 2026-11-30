import io
import logging
import unittest

import _bootstrap  # noqa: F401

from meshcore.redact import MASK, RedactingFilter, redact

PEM = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\nAAAA\n-----END OPENSSH PRIVATE KEY-----"


class RedactTests(unittest.TestCase):
    def test_pem_block(self):
        out = redact(f"key follows:\n{PEM}\ntail")
        self.assertNotIn("b3BlbnNzaC1rZXk", out)
        self.assertIn("tail", out)

    def test_unterminated_pem_is_cut(self):
        self.assertNotIn("AAAA", redact("-----BEGIN PRIVATE KEY-----\nAAAA"))

    def test_assignments(self):
        cases = [
            "PrivateKey = 8Kc3zJQ0fKexampleKEYvalue=",
            "password=hunter2",
            "ansible_become_password: hunter2",
            '"token": "hunter2"',
            "PresharedKey=hunter2",
            "api_key: 'hunter2'",
        ]
        for text in cases:
            out = redact(text)
            self.assertNotIn("hunter2", out, text)
            self.assertNotIn("Kexample", out, text)
            self.assertIn(MASK, out, text)

    def test_harmless_text_is_untouched(self):
        text = "TASK [nebula : install package] ok: [node1] listen port 4242"
        self.assertEqual(redact(text), text)

    def test_logging_filter_masks_message_and_args(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter())
        logger = logging.getLogger("meshcore.test_redact")
        logger.handlers[:] = [handler]
        logger.propagate = False
        logger.warning("connect with %s", "password=hunter2")
        try:
            raise RuntimeError("token=hunter2")
        except RuntimeError:
            logger.exception("boom")
        self.assertNotIn("hunter2", stream.getvalue())
        self.assertIn(MASK, stream.getvalue())


if __name__ == "__main__":
    unittest.main()
