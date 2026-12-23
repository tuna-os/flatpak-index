# AGENTS.md — agent guide for tuna-os/flatpak-index

The **TunaOS Flatpak remote**: the OCI index that existing installs of the
`tuna-os` remote resolve against, plus the scripts that maintain it.

**The remote is retired and frozen** (#293). Do not start new remote features
here; new apps go to FlatPark. This repo keeps only tooling and checks for the
frozen index.

Human docs: [`README.md`](README.md) (app list, and the step-by-step for adding
a new Flatpak), [`docs/`](docs/).

## This repo builds the index; it does not serve it

The remote is served **from [`tuna-os/docs`](https://github.com/tuna-os/docs)**
via the `tunaos-org` Cloudflare Worker, which deploys that repository's static
assets at `https://tunaos.org/flatpak/`. So publishing is a two-repo operation,
and a correct index here can still be stale in production.

That matters for CI: `check-metadata.yml` **curls the live served index** —

```yaml
run: curl -sSfL -o served-index.json https://tunaos.org/flatpak/index/static
run: ./scripts/enrich-index.py served-index.json --check
```

— so it validates production, not this branch. **A failure there can mean a
deploy hasn't propagated, not that your change is wrong.** Read it as a
monitoring signal that happens to live in CI.

To read a red run and route a failure, see [docs/check-metadata-failure.md](docs/check-metadata-failure.md).

## The label rule that has already bitten

`scripts/update-index.py` keeps only labels matching:

```python
KEEP_LABEL_PREFIXES = ("org.flatpak.", "org.freedesktop.appstream.")
```

Both prefixes are load-bearing. `flatpak build-bundle --oci` writes the app's
AppStream catalogue and scaled icons into the image config as
`org.freedesktop.appstream.appdata`, `.icon-64` and `.icon-128`, and Flatpak
builds the remote's AppStream catalogue from exactly those. An earlier revision
kept only `org.flatpak.*` and dropped them — the result was apps rendering in
Bazaar, GNOME Software and Discover as a bare `org.tunaos.<app>` string with an
"Unknown" licence and no screenshots, despite a complete catalogue already
being published. Do not narrow that tuple.

`scripts/oci.py` declares the same rule independently as
`FLATPAK_LABEL_PREFIX`/`APPSTREAM_LABEL_PREFIX` and `keep_label()`, used by
`enrich-index.py` to audit the *live* remote against the registry.
`update-index.py` can't import `oci.py` (see below), so this is two
declarations of one invariant. `tests/test_label_policy.py` pins them to each
other — update both together, and let that test tell you if they've drifted.
The digest rule (`_digest()` in `update-index.py`, `_validate_digest()` in `oci.py`) is
duplicated and pinned the same way.

## Three copies of one script

`scripts/update-index.py` is the **canonical** single-file script. The
`update-flatpak-index` composite action in this repository
(`.github/actions/update-flatpak-index`) is **deprecated**: the `tuna-os`
Flatpak remote is retired, so the action emits a deprecation warning and must
not be wired into new publishers (new apps publish to
[FlatPark](https://flatpark.org)). It still runs this file from the same commit
so frozen-index repairs keep working. `tests/test_publisher_action.py` pins the
action to this file and checks the deprecation notice.

Historical copies exist as a vendored `.github/scripts/update-index.py` (for
example in `tuna-os/docs` for manual repairs) or as the retired
`update-flatpak-index` composite action in `tuna-os/.github`. That action
holds a byte-identical synced copy of this file, not a second source of truth.
Do not migrate new or existing apps onto `update-flatpak-index` — migrate them
to FlatPark instead.

The single source of truth is enforced by
`flatpak-tooling-drift-check.yml` in `tuna-os/.github`, which runs weekly and:

- treats `tuna-os/flatpak-index/scripts/update-index.py` as canonical, and
  verifies `.github/actions/update-flatpak-index/update-index.py` is byte-identical
  to it; and
- classifies each flatpak-publishing repo as `migrated` (no local copy, uses the
  shared `publish-flatpak.yml`), `in sync` (local copy byte-identical to canonical),
  `drifted` (local copy differs — error), or `unwired` (no copy and no shared
  tooling — error).

An earlier revision drifted structurally (this copy at 146 lines, the action's
at 118), and this file's "canonical" docstring was unchecked — the drift check
treated the action copy as canonical instead. Both are now reconciled: the copies
are byte-identical and the drift check verifies the link, so the docstring claim
is backed by CI.

When you change this file, keep the action copy in `tuna-os/.github` byte-identical
— the drift check fails on any divergence. A fix landing in only one copy is the
failure mode this arrangement invites.

## Checks

```bash
python3 -m unittest discover -s tests -v
ruff check .                               # config in ruff.toml
```

> **CI enforces Ruff and the unittest suite.** `tests.yml` runs `ruff check .`,
> and the unittest suite. Run both commands locally
> before opening a PR; keep `ruff check .` clean.

`scripts/oci.py` holds the registry plumbing, `enrich-index.py` the validation
used by the live check above.

## Skill: add-flatpak-to-remote (retired)

> **Deprecated.** Do not add new apps to the `tuna-os` Flatpak remote, and do
> not wire up `update-flatpak-index`, `update-index.py`, or
> `FLATPAK_INDEX_TOKEN`. TunaOS ships apps on [FlatPark](https://flatpark.org)
> now.

Historical steps (for context only — do not execute for new apps):

1. Fork the upstream app into `tuna-os/` (`gh repo fork <upstream> --org tuna-os --fork-name <app>`).
2. Add `org.tunaos.<app>.json` at that repo's root. GNOME 50 apps use
   `org.gnome.Platform` / `org.gnome.Sdk` runtime-version `50`.
3. Historically, that repo's publish workflow ran `flatpak build-bundle --oci`
   and `update-index.py`, so the new entry carried both `org.flatpak.*` and
   `org.freedesktop.appstream.*` labels.
4. Added the app to the README table here.
5. Confirmed the served index carried it via
   `curl -sSfL https://tunaos.org/flatpak/index/static`.

## Working alongside Hive

This repository is worked by Hive, an automated agent fleet that claims
issues labelled `stage/010-actionable` + `approved-direction`. If you are
an agent that is not Hive, feed and unblock that pipeline rather than
running a parallel one. Canonical guidance:
<https://github.com/tuna-os/.github/blob/main/AGENTS.md#working-alongside-hive>

- Don't implement or open a PR covering a `stage/010-actionable` +
  `approved-direction` issue unless James explicitly directs you to;
  skip anything with a live `hive:claim`, `stage/020-claimed`, or
  `stage/030-pr-in-progress`.
- Shape Hive-ready issues (problem, evidence, scope, acceptance
  checklist) instead of writing parallel PRs, and never add
  `approved-direction` to your own filings — that is a human signal.
- An open PR covering an issue locks Hive out of it
  (`stage/040-covered-by-pr`), even if red or abandoned: land promptly
  or close it and release the issue. Resolve review threads promptly.
- Be CI-light: never re-run a full suite to check greenness (cancelled
  ≠ failed), don't push no-op branch updates, batch related changes.
- Label honestly (`epic` is never-claim; `stage/045-needs-decision`
  parks for a maintainer ruling) and don't strip Hive's `stage/*`,
  `agent/*`, or `hive/*` labels.
- Security-sensitive work (auth, crypto, canonicalisation,
  account-recovery, sec-check findings) stays human-gated: shape the
  issue, flag the risk, and stop.
