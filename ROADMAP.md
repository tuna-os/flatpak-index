# Flatpak Index Roadmap

**Last updated**: 2026-12-11 | **Status**: Retired (superseded by #268)

> **Retired.** TunaOS no longer uses this Flatpak remote; it uses
> [FlatPark](https://dl.flatpark.org/flatpark.flatpakrepo) only (retired in
> [#268](https://github.com/tuna-os/flatpak-index/issues/268)). The served index
> stays online, frozen, for existing installs, and TunaOS publishes nothing new
> to it. No new work is planned here. The plan below is kept as history, and
> every item carries a disposition. Revoking the publish token is tracked in
> [#275](https://github.com/tuna-os/flatpak-index/issues/275).
>
> **Awaiting maintainer:** when, or whether, the frozen index at
> `https://tunaos.org/flatpak/` is taken down, and what would trigger removal.
> No date is set.

The text below is the pre-retirement plan, as of 2026-12-03. It describes the
former goal of a single, reviewable distribution service covering index
ownership and publication.

## Current state (as of 2026-12-03, before retirement)

The production remote at `https://tunaos.org/flatpak/` is served from
`tuna-os/docs` by the `tunaos-org` Cloudflare Worker.
Application repositories publish OCI images and push index updates directly to
`docs` with a `FLATPAK_INDEX_TOKEN`.

Per issues #171 and #173, `tuna-os/docs` is the canonical catalog owner, and the
historical snapshot and GitHub Pages deployment in this repository have been
retired. Metadata checks in this repository validate the live served catalog at
`https://tunaos.org/flatpak/index/static`.

## Near term: decide and make drift visible

Target: one planning cycle.

- ~~Name an accountable owner and choose the source repository.~~ Decided in
  #171: `tuna-os/docs` (see the decision record below).
- Inventory every documented app ID, OCI reference, supported architecture,
  and publisher workflow against the served production index.
  **Disposition: superseded by retirement.**
- Define a freshness SLO from a successful app publish to remote availability.
  **Disposition: superseded by retirement** (nothing new is published).
- Add a production check that installs or inspects every catalog entry from the
  served URL and reports catalog, digest, architecture, and metadata drift.
  **Disposition: superseded by retirement.** Existing metadata checks against
  the served index remain as monitoring of the frozen catalog; whether to keep
  them is awaiting maintainer.
- Document an incident owner and a tested rollback procedure for a bad index
  publication. The owner and the procedure are in
  [Respond to a bad publication](docs/APP-LIFECYCLE.md#respond-to-a-bad-publication)
  (#197). The live rollback exercise is not done.
  **Disposition: done** (owner and procedure); the live exercise is superseded
  by retirement.

Exit gate: the ownership decision is recorded (done), the production source is
named in both repositories, and drift is measured from the user-facing endpoint.

## Mid term: consolidate publication

Target: the cycle after the ownership decision.

- Route index changes through one reviewed publisher contract rather than
  giving every application repository a long-lived cross-repository write
  credential.
  **Disposition: superseded by retirement.** Token revocation is tracked in #275.
- Require publisher input to identify the app ID, immutable OCI digest,
  architecture set, source revision, and intended channel.
  **Disposition: superseded by retirement.**
- Validate the candidate index before publication and the served index after
  deployment.
  **Disposition: superseded by retirement.**
- **Disposition: done.** Retired the non-authoritative Pages deployment and deleted the historical
  snapshot (completed in #173).
- ~~Provide a contributor runbook for adding, updating, pausing, and retiring an
  application.~~ Done in #154: [`docs/APP-LIFECYCLE.md`](docs/APP-LIFECYCLE.md).

Exit gate: one repository owns production, one automation path publishes it,
and non-authoritative copies cannot be mistaken for the live remote.
**Disposition: superseded by retirement**; the ownership and copy-retirement
parts were completed.

## Long term: operate the remote as a product

- Publish availability and freshness history against the defined SLO.
  **Disposition: superseded by retirement.**
- Review catalog health and unsupported architectures each release cycle.
  **Disposition: superseded by retirement.**
- Track install success or another privacy-preserving adoption signal so the
  catalog roadmap is informed by user outcomes rather than repository activity.
  **Disposition: superseded by retirement.**
- Establish lifecycle states and time-bounded removal notices for applications
  and channels.
  **Disposition: superseded by retirement.** Any removal notice for the frozen
  index is awaiting maintainer.

## Success measures (historical)

These measured the remote as an active service. They are no longer targets
because the service is retired. Kept for history only.

| Outcome | Measure |
| --- | --- |
| Unambiguous ownership | One documented production repository and owner |
| Controlled publishing | Zero per-app long-lived cross-repository write credentials |
| Catalog integrity | Zero unexplained differences between declared and served entries |
| Freshness | Successful publications meet the agreed publish-to-availability SLO |
| Recoverability | A rollback exercise succeeds within the documented recovery target |
| Contributor clarity | One tested runbook covers add, update, pause, and retire workflows |

## Decision record (historical, dated 2026-12-03)

Recorded before retirement in #268. The retirement supersedes the publishing
parts; the ownership and tooling-only split is kept as history.

**Catalog ownership (#171, decided by the maintainer):**

- Canonical catalog: `static/flatpak/` in `tuna-os/docs` (entry point
  `static/flatpak/index/static`), served by the `tunaos-org` Cloudflare Worker
  at `https://tunaos.org/flatpak/`. It was already production, so this carries
  the least migration risk.
- `tuna-os/flatpak-index` is tooling and checks only. It keeps no hand-maintained
  or generated copy of the catalog (retired in #173).
- Application publish workflows write only to `tuna-os/docs`.
- Owner and rollback: `tuna-os/docs` maintainers own the catalog and perform
  rollback, as in [docs/APP-LIFECYCLE.md](docs/APP-LIFECYCLE.md).
