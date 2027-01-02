"""Check advertised apps and served coverage against the production declaration."""

import argparse
import json
import re
import sys
from pathlib import Path

ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}


def declared_apps(declaration):
    apps = {}
    if not isinstance(declaration, dict) or not isinstance(declaration.get("apps"), list):
        raise ValueError("invalid declaration: 'apps' must be a list")
    for app in declaration["apps"]:
        if not isinstance(app, dict):
            raise ValueError(f"invalid declaration entry: {app!r}")
        name = app.get("name")
        raw_ids = app["ids"] if "ids" in app else [app.get("id")]
        archs = app.get("archs")
        if (not isinstance(name, str) or name in apps
                or not isinstance(raw_ids, list) or not isinstance(archs, list)
                or not raw_ids or not archs
                or not all(isinstance(i, str) and i.strip() for i in raw_ids)
                or not all(isinstance(a, str) and a.strip() for a in archs)):
            raise ValueError(f"invalid or duplicate declaration: {name}")
        apps[name] = (set(raw_ids), set(archs))
    return apps


def check_readme(declaration, readme):
    apps = declared_apps(declaration)
    if not isinstance(readme, str):
        raise ValueError("README must be text")
    expected = {app_id for ids, _ in apps.values() for app_id in ids}
    if "## Available apps\n" not in readme:
        return ["README missing Available apps section"]
    section = readme.split("## Available apps\n", 1)[1].split("\n## ", 1)[0]
    ids = re.findall(r"`flatpak install tuna-os ([^`]+)`", section)
    errors = []
    if len(ids) != len(set(ids)):
        errors.append("README contains duplicate app IDs")
    if set(ids) != expected:
        errors.append(f"README missing {sorted(expected - set(ids))}; "
                      f"extra {sorted(set(ids) - expected)}")
    return errors


def check_coverage(declaration, index):
    apps = declared_apps(declaration)
    seen = {name: set() for name in apps}
    errors = []
    results = index.get("Results") if isinstance(index, dict) else None
    if not isinstance(results, list):
        raise ValueError("invalid index: 'Results' must be a list")
    for entry in results:
        if not isinstance(entry, dict) or not isinstance(entry.get("Name"), str):
            raise ValueError(f"invalid index entry: {entry!r}")
        name = entry["Name"]
        if name not in apps:
            errors.append(f"undeclared registry entry: {name}")
            continue
        ids, _ = apps[name]
        images = entry.get("Images") or []
        if not isinstance(images, list):
            raise ValueError(f"{name}: 'Images' must be a list")
        for image in images:
            if not isinstance(image, dict):
                errors.append(f"{name}: invalid image entry {image!r}")
                continue
            arch = image.get("Architecture")
            if not isinstance(arch, str):
                errors.append(f"{name}: invalid architecture {arch!r}")
                continue
            labels = image.get("Labels")
            ref = labels.get("org.flatpak.ref") if isinstance(labels, dict) else None
            ref = (ref if isinstance(ref, str) else "").split("/")
            if (len(ref) != 4 or ref[0] != "app" or ref[1] not in ids
                    or ref[2] != ARCHES.get(arch, arch) or not ref[3]):
                errors.append(f"{name}: invalid or undeclared ref {'/'.join(ref)!r}")
                continue
            app_arch = (ref[1], arch)
            if app_arch in seen[name]:
                errors.append(f"{name}: duplicate {ref[1]} on {arch}")
            else:
                seen[name].add(app_arch)
    for name, (ids, archs) in apps.items():
        for app_id in sorted(ids):
            for arch in sorted(archs):
                if (app_id, arch) not in seen[name]:
                    errors.append(f"{name}: missing {app_id} on {arch}")
    return errors


def read_input(path, parse=str):
    """Return ``parse(text of path)``, or exit 1 with one line naming the file."""
    try:
        return parse(path.read_text())
    except (OSError, ValueError) as error:  # ValueError: bad JSON or bad encoding
        print(f"cannot read {path}: {error}", file=sys.stderr)
        raise SystemExit(1) from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("declaration", type=Path)
    parser.add_argument("--readme", type=Path)
    parser.add_argument("--index", type=Path)
    args = parser.parse_args()
    if not args.readme and not args.index:
        parser.error("provide --readme and/or --index")
    declaration = read_input(args.declaration, json.loads)
    errors = []
    if args.readme:
        errors.extend(check_readme(declaration, read_input(args.readme)))
    if args.index:
        errors.extend(check_coverage(declaration, read_input(args.index, json.loads)))
    for error in errors:
        print(error)
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
