#!/usr/bin/env python3
"""Seeded, stdlib-only fuzz harness for the AppStream, OCI, registry and catalog parsers.

Usage: python3 tests/fuzz_parsers.py [--iterations N] [--seed S]

A deterministic corpus plus seeded mutations is fed to _parse_appdata,
screenshot_count, read_oci_layout, build_image_entry, check_entry_contract, merge_entry,
check_has_latest, check_coverage, check_readme and oci.Registry (token, manifest and
config responses, with the curl subprocess mocked). Only the documented exceptions
may escape; anything else (or any DTD / entity expansion) is a failure. Also run by
tests/test_fuzz_parsers.py.
"""

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import catalog  # noqa: E402
import oci  # noqa: E402
from oci import RegistryError  # noqa: E402

ALLOWED = (ValueError, RegistryError, FileNotFoundError, json.JSONDecodeError)


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


enrich = _load("enrich_index", "enrich-index.py")
update = _load("update_index", "update-index.py")

XML_CORPUS = [
    b"",
    b"<component/>",
    b"<components><component><screenshots><screenshot/><screenshot/></screenshots>"
    b"</component></components>",
    b'<?xml version="1.0" encoding="UTF-8"?><components/>',
    b'<?xml version="1.0" encoding="UTF-16"?><components/>',
    b'<?xml version="1.0" encoding="bogus"?><components/>',
    b"\xff\xfe<\x00c\x00/\x00>\x00",
    b"\xef\xbb\xbf<components/>",
    b"<a><b></a></b>",
    b"<a>&undefined;</a>",
    b"<a>&#0;</a>",
    b"<a>&#xFFFFFFFF;</a>",
    b'<!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>',
    b'<!DOCTYPE a SYSTEM "file:///etc/passwd"><a/>',
    b'<!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/passwd">]><a>&x;</a>',
    b'<!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
    b"<l>&b;&b;&b;</l>",
    b"<a " + b'x="1" ' * 50 + b"/>",
    b"<a>" * 200 + b"</a>" * 200,
    b"\x00\x01\x02",
    "<components>é\U0001f41f</components>".encode(),
]

# Label values arrive as JSON-decoded str, which can hold lone surrogates.
XML_JSON_CORPUS = [
    r'"<components/>"',
    r'"\ud800"',
    r'"<components>\ud800</components>"',
    r'"<components a=\"\udfff\"/>"',
    r'"<components><!--\udc00--></components>"',
    r'"<?xml version=\"1.0\" encoding=\"UTF-16\"?><components>\udbff</components>"',
]
SURROGATES = ["\ud800", "\udbff", "\udc00", "\udfff"]

LABELS_CORPUS = [
    {},
    {"org.flatpak.ref": "app/org.x.A/x86_64/stable"},
    {
        "org.flatpak.ref": "app/org.x.A/x86_64/stable",
        "org.flatpak.commit": "a" * 64,
        "org.flatpak.timestamp": "1",
        "org.flatpak.installed-size": "10",
        "org.flatpak.download-size": "5",
    },
    {"org.flatpak.ref": "app/org.x.A/x86_64/stable", "org.flatpak.commit": "a" * 64 + "\n"},
    {"org.flatpak.ref": "app/org.x.A/x86_64/stable", "org.flatpak.commit": int("1" * 64)},
    {"org.flatpak.ref": None},
    {"org.flatpak.ref": 5},
    {"org.flatpak.ref": ""},
    {"org.flatpak.ref": "a/b/c/d/e", "org.flatpak.commit": ["x"]},
    {"org.flatpak.ref": "app//x86_64/", "org.flatpak.installed-size": "٣"},
    {"org.flatpak.ref": "app/x/y/z", "org.flatpak.installed-size": "-1"},
]

CONFIG_CORPUS = [
    {},
    {"config": None},
    {"config": []},
    {"config": "x"},
    {"config": {}},
    {"config": {"Labels": None}},
    {"config": {"Labels": []}},
    {"config": {"Labels": "x"}},
    {"architecture": "arm64", "os": "linux", "config": {"Labels": LABELS_CORPUS[2]}},
    {"architecture": 5, "config": {"Labels": {**LABELS_CORPUS[2], "org.flatpak.metadata": "m"}}},
]

DECLARATION = {
    "apps": [
        {"name": "tuna-os/a", "ids": ["org.x.A", "org.x.B"], "archs": ["amd64", "arm64"]},
        {"name": "tuna-os/b", "id": "org.x.C", "archs": ["amd64"]},
    ]
}
INDEX = {
    "Results": [
        {
            "Name": "tuna-os/a",
            "Images": [
                {
                    "Architecture": "amd64",
                    "Labels": {"org.flatpak.ref": "app/org.x.A/x86_64/stable"},
                }
            ],
        }
    ]
}
PUBLISH_INDEX = {
    "Registry": "https://ghcr.io",
    "Results": [
        {
            "Name": "tuna-os/a",
            "Images": [
                {
                    "Architecture": "amd64",
                    "Tags": ["latest"],
                    "Labels": {"org.flatpak.ref": "app/org.x.A/x86_64/stable"},
                }
            ],
        }
    ],
}
PUBLISH_ENTRY = {
    "Architecture": "amd64",
    "Tags": ["latest"],
    "Labels": {"org.flatpak.ref": "app/org.x.A/x86_64/stable"},
}
# Placeholders: fuzz_layout replaces them with the real digests of the blobs.
MANIFEST_HEX = "d" * 64
CONFIG_HEX = "c" * 64
README = (
    "# R\n\n## Available apps\n\n- `flatpak install tuna-os org.x.A`\n"
    "- `flatpak install tuna-os org.x.B`\n\n## Other\n"
)

# Whole response bodies that mutating a good response is unlikely to produce.
RESPONSE_CORPUS = [
    b"",
    b"null",
    b"[]",
    b"{}",
    b"\xff",
    b"1" * 5000,
    b"[" * 100_000,
    b'{"a":' * 100_000,
    # Closed objects: some of these depths parse, but cannot be serialised again.
    *(b'{"a":' * n + b"1" + b"}" * n for n in range(10_000, 50_001, 10_000)),
]

# Valid JSON token responses whose token cannot, or should not, go into a header.
# Byte mutation breaks the JSON instead, and JUNK is shared with other targets.
TOKEN_CORPUS = [
    rb'{"token": "a\u0000b"}',
    rb'{"token": "\ud800"}',
    rb'{"token": "\udc80"}',
    rb'{"token": "a\r\nb"}',
    rb'{"access_token": "a b"}',
    rb'{"token": "\u00e9"}',
    rb'{"token": {"a": 1}}',
    b'{"token": "' + b"x" * 200_000 + b'"}',
]
# Linux's limit on the length of a single exec argument (MAX_ARG_STRLEN).
MAX_ARG = 131_072

JUNK = [None, 0, -1, 2**70, 1.5, "", "x", "app/a/b/c", [], {}, [None], {"a": 1}, True]
XML_SNIPPETS = [b"<", b">", b"&", b"&x;", b"<!DOCTYPE a>", b"\x00", b"\xff", b"]]>", b"<!--"]
MD_SNIPPETS = ["\n## ", "`", "flatpak install tuna-os ", "## Available apps\n", "\x00", "é"]


def mutate_bytes(rng, data, snippets):
    data = bytearray(data)
    for _ in range(rng.randint(1, 4)):
        op = rng.randrange(4)
        pos = rng.randint(0, len(data))
        if op == 0 and data:
            del data[min(pos, len(data) - 1)]
        elif op == 1:
            data[pos:pos] = rng.choice(snippets)
        elif op == 2:
            data[pos:pos] = bytes(rng.randrange(256) for _ in range(rng.randint(1, 4)))
        elif data:
            data[min(pos, len(data) - 1)] ^= 1 << rng.randrange(8)
    return bytes(data)


def mutate_json(value, rng, depth=0):
    """Replace, drop or recurse into a random node of a JSON-like value."""
    if isinstance(value, dict) and value and depth < 6 and rng.random() < 0.7:
        key = rng.choice(list(value))
        if rng.random() < 0.2:
            del value[key]
        else:
            value[key] = mutate_json(value[key], rng, depth + 1)
        return value
    if isinstance(value, list) and value and depth < 6 and rng.random() < 0.7:
        i = rng.randrange(len(value))
        value[i] = mutate_json(value[i], rng, depth + 1)
        return value
    return copy.deepcopy(rng.choice(JUNK))


class Failure(Exception):
    """An undocumented exception, or a DTD accepted."""


def guarded(label, sample, func, *args):
    """Call func; allowed exceptions are fine, any other is a Failure."""
    try:
        return func(*args)
    except ALLOWED:
        return None
    except Exception as exc:  # noqa: BLE001
        raise Failure(
            f"{label}: {type(exc).__name__}: {exc}\n  input: {sample!r:.300}"
        ) from exc


def fuzz_xml(data):
    # screenshot_count documents no exceptions, so not even ALLOWED may escape.
    try:
        result = enrich.screenshot_count(data)
    except Exception as exc:  # noqa: BLE001
        raise Failure(
            f"screenshot_count: {type(exc).__name__}: {exc}\n  input: {data!r:.300}"
        ) from exc
    if result is not None and not isinstance(result, int):
        raise Failure(f"screenshot_count returned {result!r} for {data!r:.200}")
    try:
        enrich._parse_appdata(data)
    except (ElementTree.ParseError, enrich.expat.ExpatError, LookupError, *ALLOWED):
        pass
    except Exception as exc:  # noqa: BLE001
        raise Failure(
            f"_parse_appdata: {type(exc).__name__}: {exc}\n  input: {data!r:.300}"
        ) from exc
    else:
        raw = data.encode() if isinstance(data, str) else data
        visible = re.sub(rb"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>", b"", raw, flags=re.S)
        if b"<!DOCTYPE" in visible or b"<!ENTITY" in visible:
            raise Failure(f"DOCTYPE accepted by _parse_appdata: {data!r:.300}")


def fuzz_labels(labels, arch):
    try:
        update.check_entry_contract(labels, arch)
    except ALLOWED:
        pass
    except Exception as exc:  # noqa: BLE001
        raise Failure(
            f"check_entry_contract: {type(exc).__name__}: {exc}\n  input: {labels!r:.300}"
        ) from exc


def fuzz_index(index, repo_name):
    """merge_entry/check_has_latest on an existing index of any shape.

    Only ValueError may escape, and a rejected index must be left unchanged.
    """
    for label, func, args in (
        ("merge_entry", update.merge_entry, (index, repo_name, copy.deepcopy(PUBLISH_ENTRY))),
        ("check_has_latest", update.check_has_latest, (index, repo_name)),
    ):
        before = json.dumps(index, sort_keys=True, default=repr)
        try:
            func(*args)
        except ValueError:
            if json.dumps(index, sort_keys=True, default=repr) != before:
                raise Failure(f"{label} modified a rejected index: {before!r:.300}") from None
        except Exception as exc:  # noqa: BLE001
            raise Failure(
                f"{label}: {type(exc).__name__}: {exc}\n  input: {index!r:.300}"
            ) from exc


def fuzz_config(config, require_appstream):
    guarded(
        "build_image_entry",
        config,
        update.build_image_entry,
        "sha256:" + "a" * 64,
        config,
        ["latest"],
        require_appstream,
    )


def fuzz_catalog(declaration, index, readme):
    for label, func, args in (
        ("check_coverage", catalog.check_coverage, (declaration, index)),
        ("check_readme", catalog.check_readme, (declaration, readme)),
    ):
        result = guarded(label, (declaration, index, readme), func, *args)
        if result is not None and not (
            isinstance(result, list) and all(isinstance(e, str) for e in result)
        ):
            raise Failure(f"{label} returned non-error-list {result!r:.200}")


def fuzz_layout(index_json, manifest_json, config_json):
    """index_json/manifest_json/config_json are raw bytes or None (file absent).

    The placeholder digests are relinked to the mutated bytes, so the fuzzing
    gets past the digest check and reaches the parsing behind it.
    """
    config_hex, manifest_hex = CONFIG_HEX, MANIFEST_HEX
    if config_json is not None:
        config_hex = hashlib.sha256(config_json).hexdigest()
    if manifest_json is not None:
        manifest_json = manifest_json.replace(CONFIG_HEX.encode(), config_hex.encode())
        manifest_hex = hashlib.sha256(manifest_json).hexdigest()
    if index_json is not None:
        index_json = index_json.replace(MANIFEST_HEX.encode(), manifest_hex.encode())
    with tempfile.TemporaryDirectory() as tmp:
        oci = Path(tmp)
        blobs = oci / "blobs" / "sha256"
        blobs.mkdir(parents=True)
        if index_json is not None:
            (oci / "index.json").write_bytes(index_json)
        if manifest_json is not None:
            (blobs / manifest_hex).write_bytes(manifest_json)
        if config_json is not None:
            (blobs / config_hex).write_bytes(config_json)
        guarded("read_oci_layout", (index_json, manifest_json, config_json),
                update.read_oci_layout, oci)


def good_layout():
    index = {"manifests": [{"digest": f"sha256:{MANIFEST_HEX}"}]}
    manifest = {"config": {"digest": f"sha256:{CONFIG_HEX}"}}
    config = {"architecture": "amd64", "config": {"Labels": {}}}
    return index, manifest, config


def good_responses():
    token = {"token": "t"}
    manifest = {"config": {"digest": f"sha256:{CONFIG_HEX}"}}
    config = {"config": {"Labels": {"org.flatpak.ref": "app/org.x.A/x86_64/stable"}}}
    return token, manifest, config


def fuzz_registry(token_body, manifest_body, config_body, by_digest=False):
    """Feed raw response bodies to Registry.image_labels; only RegistryError may escape.

    As in fuzz_layout, the placeholder config digest is relinked to the mutated
    config, so the fuzzing reaches the parsing behind the digest check.
    """
    config_hex = hashlib.sha256(config_body).hexdigest()
    manifest_body = manifest_body.replace(CONFIG_HEX.encode(), config_hex.encode())
    reference = "sha256:" + hashlib.sha256(manifest_body).hexdigest() if by_digest else "latest"

    def fake_curl(cmd, **_kwargs):
        # Stands in for subprocess.run, so that the real _curl builds the command
        # from the token; rejects the arguments that the real one would.
        for arg in cmd:
            raw = os.fsencode(arg)
            if b"\0" in raw:
                raise ValueError("embedded null byte")
            if len(raw) >= MAX_ARG:
                raise OSError("Argument list too long")
            if arg.startswith("Authorization:") and not re.fullmatch(
                r"Authorization: Bearer [!-~]+", arg
            ):
                raise AssertionError(f"unsafe header sent: {arg!r:.100}")
        url = cmd[-1]
        if "/token?" in url:
            body = token_body
        else:
            body = manifest_body if "/manifests/" in url else config_body
        return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr=b"")

    # _curl retries an empty body with a backoff.
    with patch.object(oci.subprocess, "run", fake_curl), patch.object(oci.time, "sleep"):
        try:
            labels = oci.Registry("https://ghcr.io").image_labels("tuna-os/a", reference)
        except RegistryError:
            return
        except Exception as exc:  # noqa: BLE001
            sample = (token_body[:80], manifest_body[:80], config_body[:80])
            raise Failure(
                f"image_labels: {type(exc).__name__}: {exc}\n  input: {sample!r:.300}"
            ) from exc
    if not isinstance(labels, dict):
        raise Failure(f"image_labels returned {labels!r:.200}")


def run(iterations, seed):  # noqa: PLR0915
    rng = random.Random(seed)
    failures = []

    def attempt(func, *args):
        try:
            func(*args)
        except Failure as exc:
            failures.append(str(exc))

    for data in XML_CORPUS:
        attempt(fuzz_xml, data)
    for text in XML_JSON_CORPUS:
        attempt(fuzz_xml, json.loads(text))
    for labels in LABELS_CORPUS:
        for arch in ("amd64", "arm64", "", None, 5):
            attempt(fuzz_labels, labels, arch)
    attempt(fuzz_catalog, DECLARATION, INDEX, README)
    for config in CONFIG_CORPUS:
        attempt(fuzz_config, config, False)
    for index in (PUBLISH_INDEX, {}, [], None, {"Results": None}, {"Results": {}}):
        attempt(fuzz_index, copy.deepcopy(index), "tuna-os/a")
    for body in RESPONSE_CORPUS:
        for i in range(3):
            responses = [json.dumps(r).encode() for r in good_responses()]
            responses[i] = body
            attempt(fuzz_registry, *responses)
    for body in TOKEN_CORPUS:
        responses = [json.dumps(r).encode() for r in good_responses()]
        attempt(fuzz_registry, body, *responses[1:])

    for _ in range(iterations):
        kind = rng.randrange(7)
        if kind == 0:
            data = mutate_bytes(rng, rng.choice(XML_CORPUS), XML_SNIPPETS)
            if rng.random() < 0.5:
                text = data.decode("utf-8", "replace")
                pos = rng.randint(0, len(text))
                text = text[:pos] + rng.choice(SURROGATES) + text[pos:]
                data = json.loads(json.dumps(text))  # escaped, as in a registry reply
            attempt(fuzz_xml, data)
        elif kind == 1:
            base = {"org.flatpak.ref": "app/a/x86_64/s", **rng.choice(LABELS_CORPUS)}
            labels = mutate_json(base, rng)
            attempt(fuzz_labels, labels, rng.choice(["amd64", "arm64", "", None, 5]))
        elif kind == 2:
            decl = mutate_json(copy.deepcopy(DECLARATION), rng)
            index = mutate_json(copy.deepcopy(INDEX), rng)
            readme = mutate_bytes(rng, README.encode(), [s.encode() for s in MD_SNIPPETS])
            attempt(fuzz_catalog, decl, index, readme.decode("utf-8", "replace"))
        elif kind == 3:
            config = mutate_json(copy.deepcopy(rng.choice(CONFIG_CORPUS)), rng)
            if isinstance(config, dict):  # read_oci_layout guarantees an object
                attempt(fuzz_config, config, rng.random() < 0.5)
        elif kind == 4:
            index = mutate_json(copy.deepcopy(PUBLISH_INDEX), rng)
            attempt(fuzz_index, index, rng.choice(["tuna-os/a", "tuna-os/new", ""]))
        elif kind == 5:
            responses = [json.dumps(r).encode() for r in good_responses()]
            i = rng.randrange(3)
            if rng.random() < 0.5:
                responses[i] = mutate_bytes(rng, responses[i], XML_SNIPPETS)
            else:
                responses[i] = json.dumps(mutate_json(good_responses()[i], rng)).encode()
            attempt(fuzz_registry, *responses, rng.random() < 0.5)
        else:
            parts = [mutate_json(p, rng) if rng.random() < 0.5 else p for p in good_layout()]
            raw = [json.dumps(p).encode() for p in parts]
            if rng.random() < 0.3:
                raw[rng.randrange(3)] = mutate_bytes(rng, raw[0], XML_SNIPPETS)
            if rng.random() < 0.15:
                raw[rng.randrange(3)] = None
            attempt(fuzz_layout, *raw)
    return failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--iterations", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    failures = run(args.iterations, args.seed)
    unique = sorted(set(failures))
    for failure in unique:
        print("FAIL:", failure, file=sys.stderr)
    print(f"{args.iterations} iterations, seed {args.seed}: "
          f"{len(failures)} failures ({len(unique)} unique)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
