"""Minimal read-only OCI registry client used by the index scripts.

Only supports what the index needs: anonymous (or token-authenticated) pulls of
a manifest and its config blob, so the image's labels can be read back.
"""

import hashlib
import json
import re
import subprocess
import time
import urllib.parse

MANIFEST_ACCEPT = ",".join(
    [
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    ]
)

# Labels that must survive into index/static. Flatpak reads the org.flatpak.*
# labels to resolve and install a ref, and the org.freedesktop.appstream.*
# labels to build the remote's AppStream catalogue -- which is what gives
# software centres (Bazaar, GNOME Software, KDE Discover) an app name, summary,
# icon, licence, screenshots and release notes. Dropping the appstream labels
# leaves users looking at a bare application ID.
FLATPAK_LABEL_PREFIX = "org.flatpak."
APPSTREAM_LABEL_PREFIX = "org.freedesktop.appstream."

# A token goes into a curl argument: printable ASCII without spaces, and well
# under the length the kernel allows for one argument.
TOKEN_PATTERN = re.compile(r"[!-~]{1,65536}")

APPSTREAM_LABELS = (
    "org.freedesktop.appstream.appdata",
    "org.freedesktop.appstream.icon-64",
    "org.freedesktop.appstream.icon-128",
)


class RegistryError(RuntimeError):
    pass


def _validate_digest(digest):
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RegistryError(f"Unsupported or invalid sha256 digest: {digest!r}")


def _check_digest(body, digest):
    """Check raw bytes against a canonical sha256 OCI digest before parsing."""
    _validate_digest(digest)
    actual = "sha256:" + hashlib.sha256(body).hexdigest()
    if actual != digest:
        raise RegistryError(f"Digest mismatch: expected {digest}, got {actual}")


def _parse_json(body, what):
    """Parse a registry response as a JSON object, or raise RegistryError."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as error:  # ValueError covers bad encoding
        raise RegistryError(f"{what} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise RegistryError(f"{what} is not a JSON object")
    return data


def keep_label(name):
    """Return True for labels that belong in the published index."""
    return name.startswith(FLATPAK_LABEL_PREFIX) or name.startswith(APPSTREAM_LABEL_PREFIX)


def filter_labels(labels):
    return {k: v for k, v in (labels or {}).items() if keep_label(k)}


def _curl(url, headers=(), attempts=4):
    cmd = ["curl", "-sSL", "--fail-with-body"]
    for header in headers:
        cmd += ["-H", header]
    cmd.append(url)
    last = None
    for attempt in range(attempts):
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout
        last = result
        if attempt + 1 < attempts:
            time.sleep(2 ** attempt)
    stderr = (last.stderr or b"").decode("utf-8", "replace").strip()
    stdout = (last.stdout or b"").decode("utf-8", "replace").strip()
    raise RegistryError(f"GET {url} failed: rc={last.returncode} {stderr or stdout}")


class Registry:
    """Reads manifests and config blobs from one OCI registry."""

    def __init__(self, registry_url, token=None):
        parsed = urllib.parse.urlparse(registry_url)
        self.host = parsed.netloc or parsed.path
        self.static_token = token
        self._tokens = {}

    def _auth_header(self, repository):
        if self.static_token:
            return f"Authorization: Bearer {self.static_token}"
        if repository not in self._tokens:
            url = (
                f"https://{self.host}/token"
                f"?scope=repository:{repository}:pull&service={self.host}"
            )
            body = _curl(url)
            payload = _parse_json(body, f"token response from {self.host}")
            token = payload.get("token") or payload.get("access_token")
            if not token:
                raise RegistryError(
                    f"{self.host} refused an anonymous pull token for {repository}: "
                    f"{body[:200]!r}"
                )
            if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
                # The token is a credential, so it is not echoed.
                raise RegistryError(
                    f"{self.host} returned an unusable token for {repository}"
                )
            self._tokens[repository] = token
        return f"Authorization: Bearer {self._tokens[repository]}"

    def manifest(self, repository, reference):
        if ":" in reference:
            _validate_digest(reference)
        headers = (self._auth_header(repository), f"Accept: {MANIFEST_ACCEPT}")
        url = f"https://{self.host}/v2/{repository}/manifests/{reference}"
        body = _curl(url, headers)
        # Tags are mutable and cannot be validated against their own name.
        # A digest reference, however, must match the exact response bytes.
        if ":" in reference:
            _check_digest(body, reference)
        return _parse_json(body, f"manifest {repository}@{reference}")

    def blob(self, repository, digest):
        # Reject unsupported or malformed descriptors before constructing a URL.
        _validate_digest(digest)
        headers = (self._auth_header(repository),)
        url = f"https://{self.host}/v2/{repository}/blobs/{digest}"
        body = _curl(url, headers)
        _check_digest(body, digest)
        return _parse_json(body, f"blob {repository}@{digest}")

    def image_labels(self, repository, reference):
        """Return the config labels of the image at ``reference``."""
        manifest = self.manifest(repository, reference)
        if "config" not in manifest:
            raise RegistryError(
                f"{repository}@{reference} is a manifest list, not an image manifest"
            )
        descriptor = manifest["config"]
        if not isinstance(descriptor, dict) or not isinstance(descriptor.get("digest"), str):
            raise RegistryError(f"{repository}@{reference} has no config digest")
        config = self.blob(repository, descriptor["digest"])
        inner = config.get("config")
        if inner is None:
            return {}
        if not isinstance(inner, dict):
            raise RegistryError(f"{repository}@{reference} config is not an object")
        labels = inner.get("Labels")
        if labels is None:
            return {}
        if not isinstance(labels, dict):
            raise RegistryError(f"{repository}@{reference} Labels is not an object")
        return labels
