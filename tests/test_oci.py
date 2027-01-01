"""Unit tests for scripts/oci.py — the OCI registry client helper.

All HTTP and subprocess interactions are mocked to enable fast, offline,
deterministic testing.
"""

import hashlib
import json
import unittest
from unittest.mock import MagicMock, patch

from scripts import oci


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


class LabelFilterTests(unittest.TestCase):
    def test_keep_label(self):
        self.assertTrue(oci.keep_label("org.flatpak.ref"))
        self.assertTrue(oci.keep_label("org.flatpak.metadata"))
        self.assertTrue(oci.keep_label("org.freedesktop.appstream.appdata"))
        self.assertTrue(oci.keep_label("org.freedesktop.appstream.icon-64"))
        self.assertFalse(oci.keep_label("org.opencontainers.image.created"))
        self.assertFalse(oci.keep_label("maintainer"))

    def test_filter_labels(self):
        labels = {
            "org.flatpak.ref": "app/org.tunaos.letters/x86_64/master",
            "org.freedesktop.appstream.appdata": "<components/>",
            "custom.label": "ignored",
        }
        filtered = oci.filter_labels(labels)
        self.assertEqual(
            filtered,
            {
                "org.flatpak.ref": "app/org.tunaos.letters/x86_64/master",
                "org.freedesktop.appstream.appdata": "<components/>",
            },
        )

    def test_filter_labels_none_or_empty(self):
        self.assertEqual(oci.filter_labels(None), {})
        self.assertEqual(oci.filter_labels({}), {})


class ParseJsonTests(unittest.TestCase):
    def test_too_deeply_nested_response_is_a_registry_error(self):
        with self.assertRaisesRegex(oci.RegistryError, "manifest is not valid JSON"):
            oci._parse_json(b"[" * 100_000, "manifest")


class CurlTests(unittest.TestCase):
    @patch("subprocess.run")
    def test_curl_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout=b'{"token": "xyz"}\n')
        out = oci._curl("https://ghcr.io/token", headers=["Accept: application/json"])
        self.assertEqual(out, b'{"token": "xyz"}\n')
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        self.assertIn("https://ghcr.io/token", cmd)
        self.assertIn("-H", cmd)
        self.assertIn("Accept: application/json", cmd)

    @patch("time.sleep")
    @patch("subprocess.run")
    def test_curl_retry_and_failure(self, mock_run, mock_sleep):
        mock_run.return_value = MagicMock(
            returncode=22, stdout=b"", stderr=b"404 Not Found"
        )
        with self.assertRaises(oci.RegistryError) as ctx:
            oci._curl("https://ghcr.io/missing", attempts=3)
        self.assertIn("404 Not Found", str(ctx.exception))
        self.assertEqual(mock_run.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("time.sleep")
    @patch("subprocess.run")
    def test_curl_retries_on_empty_stdout_with_rc0(self, mock_run, mock_sleep):
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=b"  \n", stderr=b""),
            MagicMock(returncode=0, stdout=b"{}", stderr=b""),
        ]
        self.assertEqual(oci._curl("https://x/y"), b"{}")
        self.assertEqual(mock_run.call_count, 2)
        mock_sleep.assert_called_once_with(1)

    @patch("time.sleep")
    @patch("subprocess.run")
    def test_curl_empty_stdout_rc0_exhausts_attempts(self, mock_run, mock_sleep):
        mock_run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
        with self.assertRaises(oci.RegistryError):
            oci._curl("https://x/y", attempts=2)
        self.assertEqual(mock_run.call_count, 2)


class RegistryTests(unittest.TestCase):
    def test_init_parses_host(self):
        reg = oci.Registry("https://ghcr.io")
        self.assertEqual(reg.host, "ghcr.io")

        reg2 = oci.Registry("https://registry.example.com/v2")
        self.assertEqual(reg2.host, "registry.example.com")

    def test_auth_header_static_token(self):
        reg = oci.Registry("https://ghcr.io", token="secret-token")
        self.assertEqual(reg._auth_header("tuna-os/letters"), "Authorization: Bearer secret-token")

    @patch.object(oci, "_curl")
    def test_auth_header_fetch_token(self, mock_curl):
        mock_curl.return_value = json.dumps({"token": "bearer-123"}).encode("utf-8")
        reg = oci.Registry("https://ghcr.io")
        header = reg._auth_header("tuna-os/letters")
        self.assertEqual(header, "Authorization: Bearer bearer-123")
        # Ensure cached token is reused
        header2 = reg._auth_header("tuna-os/letters")
        self.assertEqual(header2, "Authorization: Bearer bearer-123")
        mock_curl.assert_called_once()

    @patch.object(oci, "_curl")
    def test_auth_header_access_token_fallback(self, mock_curl):
        mock_curl.return_value = json.dumps({"access_token": "acc-1"}).encode("utf-8")
        reg = oci.Registry("https://ghcr.io")
        self.assertEqual(reg._auth_header("tuna-os/x"), "Authorization: Bearer acc-1")

    @patch.object(oci, "_curl")
    def test_auth_header_missing_token_raises(self, mock_curl):
        mock_curl.return_value = json.dumps({"error": "denied"}).encode("utf-8")
        reg = oci.Registry("https://ghcr.io")
        with self.assertRaises(oci.RegistryError) as ctx:
            reg._auth_header("tuna-os/letters")
        self.assertIn("refused an anonymous pull token", str(ctx.exception))

    @patch.object(oci, "_curl")
    def test_manifest_and_blob(self, mock_curl):
        reg = oci.Registry("https://ghcr.io", token="tok")
        mock_curl.return_value = json.dumps({"schemaVersion": 2}).encode("utf-8")

        manifest = reg.manifest("tuna-os/letters", "latest")
        self.assertEqual(manifest, {"schemaVersion": 2})

        body = mock_curl.return_value
        self.assertEqual(reg.manifest("tuna-os/letters", digest(body)), manifest)
        self.assertEqual(reg.blob("tuna-os/letters", digest(body)), manifest)

    @patch.object(oci, "_curl")
    def test_checks_raw_manifest_and_config_bytes_before_parsing(self, mock_curl):
        config = b'{"config":{"Labels":{"org.flatpak.ref":"app/example/x86_64/stable"}}}'
        manifest = json.dumps({"config": {"digest": digest(config)}}).encode()
        reg = oci.Registry("https://ghcr.io", token="tok")
        mock_curl.side_effect = [manifest, config]
        self.assertEqual(
            reg.image_labels("tuna-os/example", digest(manifest)),
            {"org.flatpak.ref": "app/example/x86_64/stable"},
        )

        # The same parsed JSON with different whitespace must not pass a digest check.
        mock_curl.side_effect = [manifest + b" "]
        with self.assertRaisesRegex(oci.RegistryError, "Digest mismatch"):
            reg.image_labels("tuna-os/example", digest(manifest))
        self.assertEqual(mock_curl.call_count, 3)  # config was never fetched

        mock_curl.side_effect = [manifest, config + b" "]
        with self.assertRaisesRegex(oci.RegistryError, "Digest mismatch"):
            reg.image_labels("tuna-os/example", digest(manifest))

    @patch.object(oci, "_curl")
    def test_rejects_bad_or_unsupported_blob_digests(self, mock_curl):
        reg = oci.Registry("https://ghcr.io", token="tok")
        for bad in ("sha256:abc", "sha512:" + "a" * 128, "sha256:" + "A" * 64, None):
            with self.subTest(digest=bad), self.assertRaises(oci.RegistryError):
                reg.blob("tuna-os/example", bad)
        mock_curl.assert_not_called()

    @patch.object(oci, "_curl")
    def test_rejects_malformed_or_unsupported_manifest_digests(self, mock_curl):
        reg = oci.Registry("https://ghcr.io", token="tok")
        for bad in ("sha256:abc", "sha512:" + "a" * 128):
            with self.subTest(digest=bad), self.assertRaises(oci.RegistryError):
                reg.manifest("tuna-os/example", bad)
        mock_curl.assert_not_called()

    @patch.object(oci, "_curl", return_value=b"not json")
    def test_digest_failure_precedes_json_parsing(self, mock_curl):
        reg = oci.Registry("https://ghcr.io", token="tok")
        with self.assertRaisesRegex(oci.RegistryError, "Digest mismatch"):
            reg.manifest("tuna-os/example", "sha256:" + "0" * 64)
        with self.assertRaisesRegex(oci.RegistryError, "Digest mismatch"):
            reg.blob("tuna-os/example", "sha256:" + "0" * 64)

    @patch.object(oci.Registry, "manifest")
    @patch.object(oci.Registry, "blob")
    def test_image_labels_success(self, mock_blob, mock_manifest):
        mock_manifest.return_value = {
            "config": {"digest": "sha256:1111", "size": 100}
        }
        mock_blob.return_value = {
            "config": {
                "Labels": {
                    "org.flatpak.ref": "app/org.tunaos.letters/x86_64/master"
                }
            }
        }
        reg = oci.Registry("https://ghcr.io", token="tok")
        labels = reg.image_labels("tuna-os/letters", "latest")
        self.assertEqual(
            labels,
            {"org.flatpak.ref": "app/org.tunaos.letters/x86_64/master"},
        )

    @patch.object(oci.Registry, "manifest")
    def test_image_labels_manifest_list_error(self, mock_manifest):
        mock_manifest.return_value = {
            "manifests": [{"digest": "sha256:2222"}]
        }
        reg = oci.Registry("https://ghcr.io", token="tok")
        with self.assertRaises(oci.RegistryError) as ctx:
            reg.image_labels("tuna-os/letters", "latest")
        self.assertIn("manifest list, not an image manifest", str(ctx.exception))


class MalformedResponseTests(unittest.TestCase):
    def _labels(self, *bodies):
        reg = oci.Registry("https://ghcr.io", token="tok")
        with patch.object(oci, "_curl", side_effect=list(bodies)):
            return reg.image_labels("tuna-os/demo", "latest")

    def test_invalid_json_manifest(self):
        with self.assertRaises(oci.RegistryError):
            self._labels(b"<html>bad gateway</html>")

    def test_non_object_manifest(self):
        with self.assertRaises(oci.RegistryError):
            self._labels(b"[]")

    def test_null_config(self):
        with self.assertRaises(oci.RegistryError):
            self._labels(b'{"config": null}')

    def test_config_without_digest(self):
        with self.assertRaises(oci.RegistryError):
            self._labels(b'{"config": {}}')

    def test_blob_config_null_is_empty(self):
        d = "sha256:" + "1" * 64
        manifest = json.dumps({"config": {"digest": d}}).encode()
        with patch.object(oci, "_curl", side_effect=[manifest, b'{"config": null}']), \
                patch.object(oci, "_check_digest"):
            reg = oci.Registry("https://ghcr.io", token="tok")
            self.assertEqual(reg.image_labels("tuna-os/demo", "latest"), {})

    def test_blob_bad_shapes(self):
        d = "sha256:" + "1" * 64
        manifest = json.dumps({"config": {"digest": d}}).encode()
        for blob in (b'{"config": 5}', b'{"config": {"Labels": []}}', b"nope"):
            with patch.object(oci, "_curl", side_effect=[manifest, blob]), \
                    patch.object(oci, "_check_digest"):
                reg = oci.Registry("https://ghcr.io", token="tok")
                with self.assertRaises(oci.RegistryError):
                    reg.image_labels("tuna-os/demo", "latest")

    def test_token_not_json(self):
        reg = oci.Registry("https://ghcr.io")
        with patch.object(oci, "_curl", return_value=b"<html>"), \
                self.assertRaises(oci.RegistryError):
            reg._auth_header("tuna-os/demo")

    def test_deeply_nested_token_response_without_a_token_is_a_registry_error(self):
        # Some depths parse but are too deep to serialise again. Which ones
        # depends on the stack size and Python version, so try a range.
        for depth in range(10_000, 60_001, 5_000):
            with self.subTest(depth=depth):
                body = b'{"a":' * depth + b"1" + b"}" * depth
                reg = oci.Registry("https://ghcr.io")
                with patch.object(oci, "_curl", return_value=body), \
                        self.assertRaises(oci.RegistryError):
                    reg.image_labels("tuna-os/demo", "latest")

    def test_unusable_token_is_a_registry_error(self):
        # None of these can, or should, be sent in an Authorization header.
        for token in (
            "a\0b", "\ud800", "\udc80", "a\r\nb", "a b", "caf\u00e9",
            "x" * 200_000, 5, True, ["secret"], {"a": "secret"},
        ):
            for key in ("token", "access_token"):
                with self.subTest(token=repr(token)[:40], key=key):
                    body = json.dumps({key: token}).encode()
                    reg = oci.Registry("https://ghcr.io")
                    with patch.object(oci, "_curl", return_value=body) as curl, \
                            self.assertRaisesRegex(oci.RegistryError, "unusable token") as ctx:
                        reg.image_labels("tuna-os/demo", "latest")
                    curl.assert_called_once()  # the token was never sent
                    self.assertNotIn("secret", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
