# Round-8 tenth attempt: linkage preflight

Run: `c6e5e6fc5b9c3c89df062671a9b8aa5c`, 2026-10-25. Diagnosis:
**undetermined**. A transient HTTP/connection failure is plausible; there is
no retained evidence identifying a 502/503, worker reload, authentication
failure, malformed envelope, or false validator clause.

The local artifacts below were read only, under
`~/.local/state/makka-ai/modal-round8-tenth-launch2-20261025/`.
No remote requests or configuration changes were made for this diagnosis.

- `evidence-journal.jsonl:1` and `partial-journal.jsonl:1` record only
  `linkage / FAIL / missing_or_invalid_evidence` at
  `2026-10-25T19:26:16.463820+00:00`.
- `acceptance-report.json:11` records the start at
  `19:26:16.388160+00:00`: the first failure is approximately **76 ms** later.
  That makes the configured 20-second request timeout unlikely, though it
  does not rule out an immediate connection failure or upstream timeout.
- `flags-on-verified.json:3-9,12` records all four enable flags true,
  policy-lock coverage false, `authorization_mode=fresh_reads`, at
  `19:26:03.123992+00:00` (13 seconds earlier).
- `evidence-journal.jsonl:2-7` records all six subsequent preflight checks
  passing, including settings at `19:26:16.533055+00:00` and both student
  identities at `19:26:18.006185+00:00`. Settings uses the same admin target;
  a persistent missing/invalid admin token is consequently less likely.
- `linkage-readonly-diagnosis.json:3-36` records HTTP 200, the expected
  linkage identity/configuration and all four enable flags. Re-evaluating
  the entire saved `linkage.body` against the harness clauses produces
  **no false clauses**. This later read cannot establish what the failing
  request received.
- `remote-stderr.private` is empty. `remote-stdout.private:1` contains
  only operator failure, return code 1 and output digests.
  `ready-launch.stdout.private:1-4` contains successful stage return codes,
  including flags and launch. `ssh-operation-prechecks.jsonl:48-61` records
  successful SSH operations around the failure, but no HTTP status,
  exception, command identity, or worker-reload event. These artifacts
  cannot establish a reload after `bench set-config`.

Code references below refer to the failing baseline `9085708`:

- `tools/acceptance_v2/run.py:78-79` fixes linkage to the admin GET of
  `/api/method/raven_chat_bridge.commissioning.linkage_status`.
- `tools/raven_linkage/client.py:27-41` loads/validates the API token;
  `tools/acceptance_v2/transport.py:160-182` uses Frappe token authorization,
  returns HTTP failures as status-only `Reply` objects, and converts network
  exceptions into `Refused("transport_unavailable")`.
- `transport.py:187-193` refuses invalid JSON or REST envelopes.
  `harness.py:248-249` then discards any failing reply's HTTP status.
- `harness.py:416-421` collapses caught exceptions and validator false into
  one check code; `harness.py:430-438` contains the linkage clauses.
  `harness.py:116-124` journals only assertion, status, code and timestamp.
  Thus neither a valid response in a nearby read nor this check code can
  identify the failed attempt's cause.

To decide retrospectively, we would need that attempt's exception class,
local refusal code and HTTP status, or the false clause names for a
successful HTTP response. Correlated reverse-proxy/access/error and web
worker lifecycle logs would additionally be needed to attribute a transient
failure to a reload. No response bodies or credentials are needed.

## Diagnostic contract

The journal now emits ordered `probe_detail` records for every preflight
attempt, including success after a retry. The optional report array retains
the same records; `$defs/check` remains unchanged. `cause.exception` is the
caught exception's class name, and `cause.code` is a fixed local Refused code,
`validator_false`, `verified`, or null. Other exception messages and all
response values stay out of evidence. `clauses` contains only local clause
names; `http_status` is a numeric status when available, otherwise null.

Each preflight GET retries exactly once after two seconds on network/HTTP
failures, including a non-success HTTP reply. Parsing, signature, policy,
configuration and validator failures receive no retry. Identity GETs use the
same boundary independently; the legacy aggregate identity check remains
one check. Diagnostic attempts do not count as failed acceptance checks when
the second attempt succeeds. Other execution/cleanup error paths record
diagnostics but do not acquire retries or repeat mutations.
