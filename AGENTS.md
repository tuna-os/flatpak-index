# AGENTS.md — agent guide for tuna-os/flatpak-index

The **TunaOS Flatpak remote**: the OCI index that `flatpak remote-add tuna-os`
resolves against, plus the scripts that maintain it.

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

## Three copies of one script

`scripts/update-index.py` is the **canonical** single-file script. The one
supported interface for application repositories is the `update-flatpak-index`
composite action in this repository (`.github/actions/update-flatpak-index`),
pinned to a full commit SHA. It runs this file from the same commit, so it is
not a copy. `tests/test_publisher_action.py` pins the action to this file.

Existing consumers still use one of the two copies: a vendored
`.github/scripts/update-index.py`, or the `update-flatpak-index` composite action
from `tuna-os/.github`. That action is a byte-identical synced copy of this
file, not a second source of truth. These copies go away when their consumers
move to the action in this repository.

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

## Triaging a check-metadata failure

`check-metadata.yml` curls the **live served** index at
`https://tunaos.org/flatpak/index/static` every 24 hours and runs
`enrich-index.py --check` against it. Because this repo serves nothing, a
failure means the *production* index is wrong, not this branch. On failure the
workflow auto-files a GitHub issue (label `check-metadata-failure`) so the
problem is visible in the backlog instead of living only in the Actions UI;
repeated runs comment on that one issue rather than opening a duplicate.

**What a failure usually means (in order of frequency):**

1. **Stale / not-yet-propagated deploy.** A correct change here or in
   `tuna-os/docs` hasn't reached the Cloudflare Worker yet. Wait for the deploy
   to propagate and re-run the workflow; the next scheduled run clears itself.
2. **Dropped AppStream metadata.** An app published without the
   `org.freedesktop.appstream.*` labels (screenshots, licence, categories) the
   software centres need. Confirm the app republishes with metadata; the check
   repairs and audits the served index on the next successful run.
3. **Registry unreachable.** `enrich-index.py` timed out or got a 503. Re-run
   once the registry is healthy.

**Triage steps:**

1. Open the filed issue and read the linked workflow run for the exact error.
2. Run the check locally against the live index to reproduce:

   ```bash
   curl -sSfL -o served-index.json https://tunaos.org/flatpak/index/static
   ./scripts/enrich-index.py served-index.json --check
   ```

3. If it passes locally, the served index was stale — wait for propagation and
   close the issue. If it fails locally, the index is genuinely broken; fix the
   source (a `tuna-os/docs` deploy or the app's publish workflow) and close the
   issue once the next run is green.

**Not in scope from here:** Slack/Discord paging, dashboard pass-rate metrics,
signed-commit enforcement in `tuna-os/docs`, and real-time validation — those
need maintainer decisions or live in another repo. See issue #141.

## Skill: add-flatpak-to-remote

Adding a new app to the TunaOS remote (the long form is in the README):

1. Fork the upstream app into `tuna-os/` (`gh repo fork <upstream> --org tuna-os --fork-name <app>`).
2. Add `org.tunaos.<app>.json` at that repo's root. GNOME 50 apps use
   `org.gnome.Platform` / `org.gnome.Sdk` runtime-version `50`.
3. Have that repo's publish workflow run `flatpak build-bundle --oci` and then
   the vendored `update-index.py`, so the new entry carries both the
   `org.flatpak.*` and `org.freedesktop.appstream.*` labels.
4. Add the app to the README table here.
5. After publishing, confirm the served index really carries it —
   `curl -sSfL https://tunaos.org/flatpak/index/static` — since this repo is
   not what serves it.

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
