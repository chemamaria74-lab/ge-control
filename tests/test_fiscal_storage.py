import unittest
import gzip

from services.fiscal_storage import encode_document, decode_document


class FiscalStorageTests(unittest.TestCase):
    def test_exact_roundtrip(self):
        original = '<?xml version="1.0" encoding="UTF-8"?>\r\n<cfdi>José</cfdi>'.encode("utf-8")
        compressed, digest = encode_document(original)
        self.assertEqual(decode_document(compressed, digest), original)

    def test_deterministic_encoding(self):
        self.assertEqual(encode_document(b"example"), encode_document(b"example"))

    def test_reject_wrong_hash(self):
        compressed, _ = encode_document(b"example")
        with self.assertRaises(ValueError):
            decode_document(compressed, "0" * 64)

    def test_reject_changed_document(self):
        _, digest = encode_document(b"original")
        with self.assertRaises(ValueError):
            decode_document(gzip.compress(b"changed"), digest)

    def test_reject_empty(self):
        with self.assertRaises(ValueError):
            encode_document(b"")


if __name__ == "__main__":
    unittest.main()
