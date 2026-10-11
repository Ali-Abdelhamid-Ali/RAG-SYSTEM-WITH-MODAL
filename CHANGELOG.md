# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and releases use
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) tags (`vMAJOR.MINOR.PATCH`).
Every entry names the plan item it delivers.

## [Unreleased]

Nothing has been released yet. This section summarises the state of the
working tree on top of commit `8d70829` (the last pushed commit), as the
baseline the first release will be measured against. Figures are the last
recorded measurements, not guarantees; re-measure before quoting them.

### Added

- A modular-monolith structure of six business slices (library, retrieval,
  conversation, answering, analytics, raven) plus a shared platform module,
  checked on every change by a boundary ratchet that forbids any boundary
  violation count from rising. `make lint-ratchet` on 2026-10-11 measured
  351 violations against a recorded ceiling of 361, and none of the 15
  possible slice pairs mutually dependent any more (it was 9 at the start).
  Other work was still moving this number; re-run the command rather than
  quote it (P1, P4, ق-ي, ق-ك, ق-ل).
- A durable, fail-closed cost ledger in front of every paid model call: with
  no approved budget configured, every call is refused, and no setting turns
  that off (CLAUDE.md §2.2).
- A single redaction boundary for outbound traces; the default mode carries
  identifiers only, never free text (P11).
- An automated API test suite that walks the user journey in order (P15),
  and a MariaDB-backed test run that exercises the real migrations and
  triggers. Last recorded in CLAUDE.md §5 (2026-10-11): 3700 passed,
  0 failed on MariaDB; 3486 passed, 0 failed without it.
- Continuous integration on every pull request and every push to `main`
  and `dev`, as six required checks: the boundary checks (`boundaries`), the
  whole test suite without a database (`acceptance`) and on a throwaway
  MariaDB with a coverage report (`mariadb`), the API image build with an
  offline import check (`api-image`), a blocking secret scan
  (`secret-scan`), and a pull-request title check that requires
  Conventional Commits and a plan ID (`pr-title`). Coverage is reported,
  not yet enforced (P9).
- A tag-triggered release build (`v*`): it builds the API image, checks it
  offline, writes a software bill of materials (SBOM) and keeps both as a
  download on the workflow run. It never pushes the image to a registry and
  never deploys anything, and a static check fails the build if any
  workflow tries to (ق-س).
- Contribution rules, in Arabic: one plan item per branch and pull request,
  branch names `<type>/<plan-id>-<slug>`, Conventional Commits carrying the
  plan ID, squash merges, and the exact steps the owner follows to commit
  and open a pull request (ق-ن). A pull-request template and the branch
  protection settings to apply on GitHub accompany them.

### Changed

- Our database is now fully separate from the university's: no foreign key
  points into any university table, and user identity is resolved through our
  own API instead (ق-ح).
- Native Raven persistence is the only storage mode; a configuration that asks
  for the old mode stops the service at startup instead of running silently.

### Removed

- The legacy chat projection mode, the local anonymous development chat, and
  the legacy retrieval path used when no library runtime was mounted, with the
  modules only they used. Copies of every deleted file are archived locally.

### Security

- Every chat request is authenticated before any part of its body is read;
  only the four health endpoints answer without a credential.
- The application image ships no machine-learning runtime and no model
  weights; models are reached only through the configured gateway.
