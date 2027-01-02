#!/usr/bin/env python3
"""Add or replace one application's entry in a Flatpak OCI index.

This is the canonical single-file Python script. Application repositories vendor it at
``.github/scripts/update-index.py`` (or invoke the ``update-flatpak-index`` composite
action from this repository, pinned to a full commit SHA) and run it from their publish
workflow after ``flatpak build-bundle --oci``. It is deliberately self-contained: one file, standard
library only.

Unlike earlier revisions, this keeps the ``org.freedesktop.appstream.*``
labels that ``flatpak build-bundle --oci`` writes into the image config.
Flatpak builds the remote's AppStream catalogue from those labels, so
dropping them leaves software centres with nothing to show but the
application ID.

This is the *publish* half of one contract. It decides what *enters* the
index; scripts/enrich-index.py is the *repair/audit* half -- it re-reads the
same labels from the registry and fills gaps in an already-published index
(see scripts/enrich-index.py). The label rule each applies is one invariant
with two independent implementations (update-index.py must stay a single file,
so it cannot import oci.py), and tests/test_label_policy.py asserts the two
copies agree -- a divergence fails there, not as a silent publish/audit mismatch.

The publisher also enforces the entry contract the audit applies to the served
index (64-hex commit, positive timestamp and size labels, a ref whose arch matches
the image, and a ``latest`` tag in the result), so tests/test_entry_contract.py
pins the two together.

--require-appstream is off by default: without it a build with no metainfo
writes an incomplete entry and warns. Pass --require-appstream
to fail instead, so a build must ship metainfo before it is published at all.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

REQUIRED_LABELS = ("org.flatpak.ref", "org.flatpak.metadata")

# Labels that must survive into the index. Flatpak resolves and installs a ref
# from the org.flatpak.* labels, and builds the remote's AppStream catalogue --
# app name, icon, licence, screenshots, release notes -- from the
# org.freedesktop.appstream.* ones.
KEEP_LABEL_PREFIXES = ("org.flatpak.", "org.freedesktop.appstream.")

# The entry contract the production audit enforces (tests/test_index.py and
# scripts/catalog.py). The publisher rejects what the audit would reject, so a
# bad publish fails in the author's workflow and not a day later in production.
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SIZE_LABELS = ("org.flatpak.installed-size", "org.flatpak.download-size")
ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}

APPSTREAM_LABELS = (
    "org.freedesktop.appstream.appdata",
    "org.freedesktop.appstream.icon-64",
    "org.freedesktop.appstream.icon-128",
)


def filter_labels(labels):
    """Keep only the labels the index is required to carry."""
    return {
        key: value
        for key, value in (labels or {}).items()
        if key.startswith(KEEP_LABEL_PREFIXES)
    }


def read_oci_layout(oci_dir):
    """Return (manifest_digest, config) for the single image in an OCI layout."""
    index_path = oci_dir / "index.json"
    if not index_path.exists():
        raise FileNotFoundError(f"index.json not found in {oci_dir}")

    index = json.loads(index_path.read_text())
    manifests = index.get("manifests", []) if isinstance(index, dict) else None
    if not isinstance(manifests, list):
        raise ValueError(f"Malformed manifests in {index_path}")
    if not manifests:
        raise ValueError(f"No manifests listed in {index_path}")

    manifest_digest = _digest(manifests[0], index_path)
    blobs = oci_dir / "blobs" / "sha256"
    manifest = json.loads(_read_blob(blobs, manifest_digest))
    config_ref = manifest.get("config") if isinstance(manifest, dict) else None
    config_digest = _digest(config_ref, "manifest")
    config = json.loads(_read_blob(blobs, config_digest))
    if not isinstance(config, dict):
        raise ValueError("Malformed image config: not an object")
    return manifest_digest, config


def _digest(descriptor, where):
    # Same rule as _validate_digest() in scripts/oci.py; tests/test_label_policy.py
    # pins the two together.
    digest = descriptor.get("digest") if isinstance(descriptor, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"Unsupported or invalid sha256 digest in {where}: {digest!r}")
    return digest


def _read_blob(blobs, digest):
    """Return a blob's bytes; ValueError if unreadable or not hashing to digest."""
    path = blobs / digest.split(":")[-1]
    try:
        body = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"Cannot read blob {digest} at {path}: {exc.strerror}") from exc
    actual = "sha256:" + hashlib.sha256(body).hexdigest()
    if actual != digest:
        raise ValueError(f"Digest mismatch: expected {digest}, got {actual}")
    return body


def check_entry_contract(labels, architecture):
    """Raise ValueError if the audit would reject an entry with these labels."""
    if not isinstance(labels, dict):
        raise ValueError("Entry rejected by the index contract: labels must be an object")
    problems = []
    commit = labels.get("org.flatpak.commit")
    if not (isinstance(commit, str) and COMMIT_PATTERN.fullmatch(commit)):
        problems.append("org.flatpak.commit must be 64 lowercase hex characters")
    for name in ("org.flatpak.timestamp", *SIZE_LABELS):
        value = labels.get(name)
        if not (
            isinstance(value, str)
            and value.isascii()
            and value.isdigit()
            and int(value) > 0
        ):
            problems.append(f"{name} must be a string holding a positive integer")
    raw_ref = labels.get("org.flatpak.ref")
    ref = (raw_ref if isinstance(raw_ref, str) else "").split("/")
    expected_arch = ARCHES.get(architecture, architecture)
    if len(ref) != 4 or ref[0] != "app" or not ref[1] or not ref[3]:
        problems.append(
            f"org.flatpak.ref {raw_ref!r} is not app/<id>/<arch>/<branch>"
        )
    elif ref[2] != expected_arch:
        problems.append(
            f"org.flatpak.ref arch {ref[2]!r} does not match image architecture "
            f"{architecture!r} ({expected_arch!r})"
        )
    if problems:
        raise ValueError("Entry rejected by the index contract: " + "; ".join(problems))


def validate_index(index_data):
    """Raise ValueError naming the first malformed part of an existing index.

    Checks only what merge_entry() and check_has_latest() read: Results is a
    list of objects with a string Name and an Images list of objects, each with
    a string Architecture, and Tags (list) and Labels (object) when present.
    A missing ``Results`` key is accepted (it is created); a null one is not.
    """
    if not isinstance(index_data, dict):
        raise ValueError("Malformed index: top level is not an object")
    results = index_data.get("Results", [])
    if not isinstance(results, list):
        raise ValueError("Malformed index: Results is not a list")
    for i, result in enumerate(results):
        where = f"Results[{i}]"
        if not isinstance(result, dict):
            raise ValueError(f"Malformed index: {where} is not an object")
        if not isinstance(result.get("Name"), str):
            raise ValueError(f"Malformed index: {where} has no string Name")
        where = f"{where} ({result['Name']!r})"
        images = result.get("Images")
        if not isinstance(images, list):
            raise ValueError(f"Malformed index: {where} has no Images list")
        for j, image in enumerate(images):
            at = f"{where} Images[{j}]"
            if not isinstance(image, dict):
                raise ValueError(f"Malformed index: {at} is not an object")
            if not isinstance(image.get("Architecture"), str):
                raise ValueError(f"Malformed index: {at} has no string Architecture")
            if not isinstance(image.get("Tags", []), list):
                raise ValueError(f"Malformed index: {at} Tags is not a list")
            if not isinstance(image.get("Labels", {}), (dict, type(None))):
                raise ValueError(f"Malformed index: {at} Labels is not an object")


def check_has_latest(index_data, repo_name):
    """Raise ValueError unless the repository has an image tagged ``latest``."""
    validate_index(index_data)
    for result in index_data.get("Results", []):
        if result["Name"] == repo_name:
            if any("latest" in image.get("Tags", []) for image in result["Images"]):
                return
            break
    raise ValueError(
        f"{repo_name} has no image tagged 'latest' after this publish; "
        "pass 'latest' in --tags"
    )


def write_index_atomic(path, data):
    """Write ``data`` to ``path`` atomically via a temp file + ``os.replace``."""
    payload = json.dumps(data, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(payload)
        try:
            mode = os.stat(path).st_mode
        except FileNotFoundError:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def build_image_entry(manifest_digest, config, tags, require_appstream):
    inner = config.get("config")
    if inner is None:
        inner = {}
    if not isinstance(inner, dict):
        raise ValueError("Malformed image config: 'config' is not an object")
    labels = inner.get("Labels")
    if labels is None:
        labels = {}
    if not isinstance(labels, dict):
        raise ValueError("Malformed image config: 'Labels' is not an object")
    if not isinstance(config.get("architecture", "amd64"), str):
        raise ValueError("Malformed image config: 'architecture' is not a string")
    os_name = config.get("os", "linux")
    if not isinstance(os_name, str):
        raise ValueError("Malformed image config: 'os' is not a string")
    if os_name != "linux":
        raise ValueError(f"Unsupported image config 'os' {os_name!r}: must be 'linux'")

    missing = [name for name in REQUIRED_LABELS if name not in labels]
    if missing:
        raise ValueError(f"Missing required label(s): {', '.join(missing)}")
    check_entry_contract(labels, config.get("architecture", "amd64"))

    missing_appstream = [name for name in APPSTREAM_LABELS if name not in labels]
    if missing_appstream:
        message = (
            "No AppStream metadata on this image ("
            + ", ".join(missing_appstream)
            + "). Software centres will show the bare application ID. Add a "
            "<id>.metainfo.xml under /app/share/metainfo/ -- see "
            "docs/METAINFO.md in tuna-os/flatpak-index."
        )
        if require_appstream:
            raise ValueError(message)
        print(f"WARNING: {message}", file=sys.stderr)

    return {
        "Digest": manifest_digest,
        "MediaType": "application/vnd.oci.image.manifest.v1+json",
        "OS": os_name,
        "Architecture": config.get("architecture", "amd64"),
        "Tags": list(tags),
        "Labels": filter_labels(labels),
    }


def app_ref(image):
    """The application an index image belongs to, via its Flatpak ref label."""
    return (image.get("Labels") or {}).get("org.flatpak.ref")


def merge_entry(index_data, repo_name, image_entry):
    """Insert image_entry, replacing only the same application for the same arch.

    One repository can serve several applications (e.g. the five installer
    frontends under tuna-os/bootc-installer, told apart by org.flatpak.ref).
    Replacing by architecture alone lets concurrent frontend publishes
    overwrite each other until a single frontend is left standing, so the
    replacement key is (architecture, application ref).
    """
    validate_index(index_data)
    for result in index_data.setdefault("Results", []):
        if result["Name"] == repo_name:
            result["Images"] = [
                image
                for image in result["Images"]
                if not (
                    image["Architecture"] == image_entry["Architecture"]
                    and app_ref(image) == app_ref(image_entry)
                )
            ]
            result["Images"].append(image_entry)
            result["Images"].sort(key=lambda image: image["Architecture"])
            return
    index_data["Results"].append({"Name": repo_name, "Images": [image_entry]})
    index_data["Results"].sort(key=lambda result: result["Name"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oci-dir", required=True, help="Local OCI layout directory")
    parser.add_argument("--index-file", default="index/static", help="Index file to update")
    parser.add_argument("--repo-name", required=True, help="GHCR repository, e.g. tuna-os/tavern")
    parser.add_argument("--registry", default="ghcr.io")
    parser.add_argument("--tags", nargs="+", default=["latest"])
    parser.add_argument(
        "--require-appstream",
        action="store_true",
        help="Fail instead of warning when the image carries no AppStream metadata",
    )
    args = parser.parse_args()

    index_file = Path(args.index_file)
    manifest_digest, config = read_oci_layout(Path(args.oci_dir))
    image_entry = build_image_entry(
        manifest_digest, config, args.tags, args.require_appstream
    )

    if index_file.exists():
        index_data = json.loads(index_file.read_text())
    else:
        index_data = {"Registry": f"https://{args.registry}", "Results": []}

    merge_entry(index_data, args.repo_name, image_entry)
    check_has_latest(index_data, args.repo_name)

    index_file.parent.mkdir(parents=True, exist_ok=True)
    write_index_atomic(index_file, index_data)

    has_appstream = "org.freedesktop.appstream.appdata" in image_entry["Labels"]
    print(
        f"Updated {index_file}: {args.repo_name} ({image_entry['Architecture']}), "
        f"appstream={'yes' if has_appstream else 'no'}"
    )


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        sys.exit(f"error: {exc}")
