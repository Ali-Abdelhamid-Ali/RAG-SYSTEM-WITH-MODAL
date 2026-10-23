# Dedicated RAG VM: A0 bring-up and recovery

This replaces the topology in the historical `RUNBOOK.md` (owned by WP8).
Use a **new university tailnet VM**, initially 16 vCPU / 64 GiB RAM / NVMe
>=250 GiB. Never run this stack or its builds on ERP or db-server. Press
installs only `raven_chat_bridge`; these containers belong on the third host.
No connection or deployment was performed while implementing these files.

## Release prerequisites

WP3 supplies the one-way API/dispatcher and file loaders; WP4 supplies sandbox,
mediated writer, provisioning and restore reconciliation. Their exact integration
contract is in [INTEGRATION.md](INTEGRATION.md). Until those entry points exist,
startup must fail. WP5 supplies the permit-enforcing university Modal gateway
and `MODAL_PROXY_TOKEN_FILE`; unknown/unapproved data classes remain denied.
Generation is university MedMo 8B FP8, L4, min1/max4/buffer0/concurrency1; the
approved Modal manifest owns compute/routing region and class policy.

WP7 builds and exports the API, gateway and retrieval images from one reviewed
commit, with SBOM/digests and the retrieval dependency lock/wheels. Do not build
on a production host. Model weights and dependency wheels are absent here;
network was unavailable during implementation. [Retrieval preparation](../retrieval/README.md)
includes the offline download/import and benchmark steps. Do not invent model
file hashes or infer successful inference from the contract tests.

## First bring-up

1. Provision the VM, encrypted NVMe filesystems, encrypted off-host backup
   destination, swap disabled, no core dumps, time synchronization, Docker
   Engine/Compose, Python >=3.12 and OpenSSL 3. Confirm independent storage/IO
   from native SQL. Record measured sustained NVMe throughput and container
   block device path. Set each batch read/write rate to <=20% of the measured
   rate. Use filesystem/project quotas for sandbox input/output/originals and
   encrypted scratch; compose block IO caps do not impose capacity quotas.
2. Load the reviewed images from WP7's release archive, verify image IDs, then
   install it at `/opt/rag-assistant/releases/<commit>` and atomically point
   `/opt/rag-assistant/current` to it. Nothing builds or pulls in compose.yml.
   Third-party defaults retain reviewed repository image digests. Registry
   credentials and Modal deployment tokens never enter runtime mounts.
3. Create `/opt/rag-assistant/secrets` via the generator as the service owner:
   ```sh
   python3 tools/production/prepare_secrets.py --site motc.albasarcamp.org \
     --api-host rag.your-tailnet.ts.net --bind-ip 100.100.100.10 \
     --out-dir /opt/rag-assistant/secrets
   ```
   Use the VM's actual tailnet IPv4 address. The generator refuses wildcard,
   LAN/public and loopback addresses, legacy callback secrets, unsafe file
   modes/symlinks and inconsistent identities. Copy `bench/` over an approved
   secure channel to the university app's private mounted directory; it alone
   receives the vault key. Remove the local bench bundle (the only generated vault key copy on this host;
   there is no RAG keys/vault.json) and use `--no-bench` on later runs. Offline-escrow the
   backup key and CA signing key separately from every backup archive. Retain
   a recoverable offline CA copy; the generator needs it for renewals.
4. Owner-populate `runtime/gateway/modal-proxy-token` without putting it in a
   command line/history. Run `prepare_secrets.py` again with `--final` before
   changing ownership. It exits 3 while the runtime token is missing. All
   generated directories are 0700, files 0600. Chown runtime service files and
   API/gateway/retrieval TLS keys to UID 10001; chown the two MariaDB password
   files to UID 999. Keep host-only `keys/`, `backup/`, `ca/` inaccessible to
   containers. Common CA cert and DR marker/journal need read permission for
   the non-root service UID. Runtime bind mounts are selective and read-only;
   Qdrant alone receives both verifying keys, and mediated-writer is the only
   client holding its write credential. Renew leaf certificates before their
   90-day expiry; coordinate keyring rotation and revocation with WP1/3/5.
5. Copy `.env.production.example` to a private config directory. Fill the real
   tailnet bind/TLS authority, offline model path + reviewed manifest SHA256,
   immutable image references, approved `MEDMO_SERVER_URL`, measured IO caps.
   `RAG_DR_STATE_DIR` is a **different** persistent encrypted filesystem/root
   outside backups and every restored volume. It stores append-only
   `tombstones.jsonl` and the readiness marker. Create an empty 0600 journal
   only for a genuinely new installation. Never replace it on an upgrade or
   restore. Replicate this journal separately off-host with monotonic sequence
   checks; preserve it longer than the oldest restorable backup/in-flight job.
6. Review [firewall.rules.example](firewall.rules.example). It is documentation,
   never executed by Compose. The host firewall must deny NEW flows to every
   ERP/db-server address from Docker forwarding **and host OUTPUT**, preserving
   replies to ERP-initiated API requests. Drop NEW container-to-host flows for
   every RAG bridge. Admit API8443 from ERP's tailnet address only; HMAC/site
   purpose remains required because ERP runs multiple benches. Give only
   gateway routed egress to approved Modal443 destinations; DNS/NTP/metrics and
   encrypted backup replication are explicit host-operation exceptions. Docker
   internal networks supply no external route for API/workers/datastores.
   Mirror IPv6 controls, or disable it pending a reviewed address inventory.
   Pin gateway's address on its routed subnet when installing its allow rule.
   Persist and test these controls after reboot before admitting data.
7. Define a local wrapper with the **same env file** on every invocation:
   ```sh
   dc() { docker compose --env-file /opt/rag-assistant/config/.env.production \
     -f /opt/rag-assistant/current/infrastructure/production/compose.yml "$@"; }
   dc config --quiet
   dc --profile init run --rm keys-init
   dc --profile init run --rm originals-init
   dc up -d mariadb-rag qdrant redis auth-replay
   dc --profile migrate run --rm migrate
   ```
   Migration stays an explicit operator step. Qdrant collection/payload index
   creation is mediated-writer's provisioning mode, never an API write key.
8. With all readers/writers stopped, run the WP4 reconciliation command. It
   must provision collections on first install, replay the **current external**
   journal, drain stale producers, reconcile and verify deletion readback:
   ```sh
   umask 077
   dc run --rm --no-deps mediated-writer python -m scr.integrations.library_writer \
     --restore-reconcile --journal /run/rag-dr/tombstones.jsonl > /dev/shm/replay-receipt.json
   python3 infrastructure/production/dr.py approve /srv/rag-tombstones /dev/shm/replay-receipt.json
   rm /dev/shm/replay-receipt.json
   dc up -d
   ```
   Approval independently inspects the stopped target via a mediated-writer
   one-shot (`python -m infrastructure.production.dr attest /run/rag-dr`).
   It requires the current Alembic head, every current ledger/ciphertext/job
   column, matching approved assistant/retrieval pins and schema registry, and
   no active/unknown producer slots or claimed jobs, even with an empty journal.
   Legacy receipts alone cannot create readiness. The `RAG-READY/3` marker binds
   journal hash/sequence, schema revision and both manifest hashes. Old markers
   are refused; repeat reconciliation/approval after this upgrade. Missing/stale
   receipts fail startup. Do not synthesize a receipt on production. Runtime guard validates
   the actual API bind as well. Fresh live authorization is still WP2/3/4's
   responsibility; the marker is never an authorization grant.
9. Run synthetic acceptance and security canaries, the int8/fp32 benchmarks
   (including batch ingestion), writer isolation and firewall probes, replay
   state-loss quarantine, and the off-host DR drill. Keep Bridge generation,
   files, view and admission disabled until WP8 accepts the evidence. There is
   no facade, streaming, shared answer cache, history, LMS pull reader or
   LangSmith export switch in this profile that an env file can reopen.

## Resource envelope

| Role | vCPU ceiling | RAM ceiling |
|---|---:|---:|
| API / dispatcher / writer / gateway total | 4 | 6 GiB |
| Local retrieval, two resident lanes | 6 | 12 GiB |
| MariaDB-RAG 11.8 | 2 | 8 GiB |
| Qdrant | 2 | 16 GiB |
| Extraction sandbox | 1 | 2 GiB |
| Events + replay Redis total | 0.5 | 4 GiB |

Steady RAM caps total 48 GiB, leaving >=16 GiB for OS/cache; init jobs are
transient and must not overlap a saturated workload. All services have read-only
roots, bounded noexec tmpfs, PID/FD limits, no core dumps and no swap allowance.
Caps are not a throughput guarantee. The sandbox has no network/secrets and
receives only job-scoped spool input, never the full originals store. The trusted
writer validates its manifest and publishes it; API stages bounded originals and
spool inputs. Queue/spool capacity and encrypted-volume retention remain WP4's
responsibility. Replay Redis uses always-fsync AOF and noeviction; state loss
still requires quarantine/key epoch handling (WP3), even if Redis is healthy.

## Backup, retention and restore

Set host-only variables: `RAG_BACKUP_KEY_FILE` (escrowed independent 64-byte
random key, hex file, 0600), `RAG_BACKUP_DIR` (0700), `RAG_DR_STATE_DIR`,
`RAG_DR_SCRATCH_DIR` (private encrypted filesystem or sufficiently sized tmpfs;
default `/dev/shm`), and Compose config/release env paths as in backup-lib.sh.
Use a Python3.12+ host PATH. Scratch may contain plaintext during a run and
must be encrypted/no-swap, capacity-limited and cleaned after interrupted runs.
It is never included in an off-host backup. Do not use an unencrypted /tmp.

```sh
python3 -m tools.production.dr_backup backup --min-free-mb 61440
python3 -m tools.production.dr_backup prune
python3 -m tools.production.dr_backup verify /encrypted/backups/20261021T030000Z
# On an empty isolated recovery stack, with ALL app readers/writers stopped:
python3 -m tools.production.dr_backup restore /encrypted/backups/20261021T030000Z
# Explicit maintenance-only legacy mode (stops five services):
python3 -m tools.production.dr_backup offline-backup --label pre-upgrade
```

`backup` and `scheduled` are online: they issue no service stop/start/restart,
including during retries and failure cleanup. Only `offline-backup`/`backup.sh`
use the old maintenance outage. The online SQL dump uses `--single-transaction`
and requires InnoDB/current schema. Outboxes, inboxes, receipts, parts, jobs and
writer ledgers are included by dumping the complete local RAG database.
Qdrant uses its snapshot API. Originals/reports and both sandbox input/output
volumes are archived with content listings. A private `online-fence.json`
observation marker and journal copy are included; live `readers-ready.json`
is never removed or archived by capture.

Cross-store consistency uses an optimistic certificate spanning the entire
dump/snapshot/file capture: no incomplete/unknown writer slots, no deleting
catalogs, no extracting/indexing library jobs, and unchanged durable completed
slot IDs, catalog generations, tombstones and library job revisions. Completed
slots survive 30 days; a same-count upsert/delete pair still changes the
certificate. File hashes are compared before/after copy and again at completion;
journal hash/sequence and marker must remain unchanged. A changed fence discards
**all** components and retries at most three times (configurable `--attempts
1..10`). It never stops admission or holds SQL locks across file/HTTP work.
Chat traffic can continue; sustained indexing/purge can exhaust retries and must
alert. Unknown slots require investigation, never lease-expiry-based approval.
This relies on the enforced mediated-writer-only Qdrant credential boundary and
monotonic SQL publication/deletion fences; out-of-band index writes are unsupported.
Deployments/DDL must hold `$RAG_BACKUP_DIR/.backup.lock` (the same kernel flock
as offline backups). No lock is broken automatically.

An unpublished partial is atomically renamed only after validation, encryption,
fsync and disk-floor checks. Ciphertext is AES-256-CBC/PBKDF2 with independent
HMAC-SHA256 (encrypt-then-MAC); verify authentication before decryption. The
key is passed by private file path, never by value. Ciphertext has no plaintext
manifest or original filenames. Unknown/plaintext/modified archives fail before
any target call. Counts alone cannot prove semantic correctness; the drill
also verifies deletion of an original that existed in the older snapshot.

Run an external host scheduler for 15-minute RPO targets and **daily retention
pruning even during backup failures**. Every derivative backup expires by age
<=30 days, including `--label` backups; count retention may remove it sooner.
The source student's native Raven messages are never touched. The archived journal
is checkpoint evidence only: **never overwrite the current external journal on
restore**. Replicate a complete current journal independently, including deletes
after the snapshot. Readiness markers, replay Redis and keys stay outside archives.
Archives of derivatives on off-host destinations must
follow the same deadline. RTO<=4h, RPO<=15min and purge<=24h after drain are
acceptance targets, not measurements from the fake drill.

Restore first authenticates/validates the backup and refuses running data
readers/writers. It removes the external readiness marker **before** loading
SQL, snapshots or originals; failure leaves it absent. After content readback it
runs WP4's tombstone reconciliation command and accepts only its receipt for
the current hash/sequence, with `reconciled`, `writers_drained`, and
`readback_verified` all true. Only then is startup permitted. **Restore never
starts any service.** Require a final live-policy reconciliation before enabling
Bridge. Test an old snapshot followed by a later delete and a failed replay.
An interrupted component restore may use the printed `--only`/replace flags;
a tombstone replay failure requires rerunning the complete restore with the
appropriate replace flags while retaining the journal and fence.

### Scheduled encrypted backups

From the reviewed checkout, with the same exported `RAG_*` file-path settings
as the commands above:

```sh
python3 -m tools.production.dr_backup scheduled
python3 -m tools.production.dr_backup verify /encrypted/backups/20261021T030000Z
python3 -m tools.production.dr_backup restore /encrypted/backups/20261021T030000Z
```

`scheduled` creates an online snapshot, authenticates/decrypts and validates it,
and attempts retention pruning even if capture or verification fails. `verify
BACKUP` retains its CLI and fail-closed behavior, accepts both manifest versions,
and requires no Docker access. Online manifests are `rag-assistant-backup/2`
inside the unchanged `RAG-DR/2` encryption envelope. Old shell restore/verify
refuse /2 before target access, preventing a partial restore that omits sandbox
state. Use the Python commands for online archives.

`RAG_BACKUP_KEEP=96` retains a dense 24-hour window at 15-minute cadence;
`RAG_BACKUP_RETENTION_DAYS=30` is an unconditional maximum, not an extended TTL.
This snapshot-based strategy has no incremental chain to lose. Provision disk
capacity for the dense window; the 60 GiB floor applies before and after capture.
Never substitute the old daily/weekly bucket-only pruner: it discards intraday
recovery points. Extra daily/weekly copies, if retained by operations, also expire
within 30 days. Prune local and ERP stores independently even during failures.

Use a **separate pinned tools checkout**, for example
`/srv/rag/src-tools/RAG-SYSTEM-MVP-UNI`; do not fetch/change `/srv/rag/current` or
any checkout supplying live code binds. In the root-only `backup-host.env`, set
absolute paths for `RAG_ROOT`, `RAG_COMPOSE_FILE`, `RAG_ENV_FILE`, `RAG_RELEASE_ENV`,
`RAG_DR_STATE_DIR`, `RAG_DR_SCRATCH_DIR`, `RAG_BACKUP_KEY_FILE`, `RAG_BACKUP_DIR`,
`RAG_JOURNAL_BACKUP_DIR`, `RAG_ORIGINALS_VOLUME`, `RAG_LMS_REPORTS_VOLUME`,
`RAG_SANDBOX_INPUT_VOLUME` and `RAG_SANDBOX_OUTPUT_VOLUME` to the **actual** host
resources. Production has host-specific volume names; defaults are not discovery.
Scratch/root/journal backup directories must exist with mode 0700. Scratch must
be a bounded private tmpfs (1 GiB initially), or an encrypted/no-swap filesystem
explicitly attested by `RAG_DR_ENCRYPTED_SCRATCH=1`. Set `RAG_BACKUP_KEEP=96`.
Do not place secret values in this file; only paths and nonsecret settings.
Preload the reviewed helper image; these tools do not install dependencies.

Example replacement `rag-backup.service` (retain the installed isolation,
read-only mounts, free-space preflight and alert integration):

```ini
[Unit]
Description=Online encrypted RAG snapshot and verified ERP copy
OnFailure=rag-backup-alert@%n.service
[Service]
Type=oneshot
WorkingDirectory=/srv/rag/src-tools/RAG-SYSTEM-MVP-UNI
EnvironmentFile=/srv/rag/config/backup-host.env
UMask=0077
Slice=rag.slice
CPUQuota=100%
MemoryMax=2G
MemorySwapMax=0
TimeoutStartSec=720
ExecStart=/usr/bin/python3 -m tools.production.dr_backup scheduled
ExecStartPost=/usr/local/sbin/rag-dr-copy-verified main
```

`rag-dr-copy-verified` is an operator-owned script to install/review, **not** a
shipped executable. Its required ERP steps are below. An absent/failing script
must fail the service. Do not reuse the old runner containing `backup.sh`.

```ini
# /etc/systemd/system/rag-backup.timer.d/online.conf
[Timer]
OnCalendar=
OnCalendar=*-*-* *:00/15:00 UTC
AccuracySec=1s
RandomizedDelaySec=0
Persistent=true
```

For independent later-delete coverage, a `rag-journal.service` uses the same
working directory, EnvironmentFile, limits and alert unit, with
`ExecStart=/usr/bin/python3 -m tools.production.dr_backup journal` and
`ExecStartPost=/usr/local/sbin/rag-dr-copy-verified journal`. Its timer is:

```ini
[Unit]
Description=Replicate current encrypted tombstone journal every minute
[Timer]
OnCalendar=*-*-* *:*:00 UTC
AccuracySec=1s
Persistent=true
[Install]
WantedBy=timers.target
```

`journal` authenticates its encrypted full-journal checkpoint separately from
the main archive; it never truncates the authoritative journal. Its archived
copies default to `RAG_JOURNAL_BACKUP_KEEP=1440`, maximum 30 days; every new
copy retains the entire journal prefix, including tombstones older than 30 days.
Preserve that live complete journal longer than every restorable backup/job,
including legacy sets not covered by automated pruning.

Add an independent daily `rag-backup-prune.service` with
`ExecStart=/usr/bin/python3 -m tools.production.dr_backup prune` and the same
environment/working directory, plus ERP pruning even if capture fails. Its timer
can use `OnCalendar=*-*-* 02:07:00 Africa/Cairo`. Keep weekly authenticated
verification, changing its runner to Python `verify` for online /2 archives.

ERP copy contract for `/usr/local/sbin/rag-dr-copy-verified`:

1. Acquire the source backup lock while selecting/validating the point and copying
   it (main `/srv/rag/backups/.backup.lock`, journal equivalent). Select only a
   complete timestamp directory; authenticate main with Python `verify`, journal
   with `dr.py unseal` into private tmpfs and `dr.journal_state`. Reject stale,
   nonmonotonic journal prefixes and missing payload/envelope files.
2. Check **both hosts** have at least 62 GiB free before transfer and 60 GiB after.
   Over authenticated tailnet SSH, copy only `payload.enc` and `envelope.json` to
   a root-only `/srv/backups/rag/TIMESTAMP.partial/` on ERP (journal destination
   `/srv/backups/rag-journals/TIMESTAMP.partial/`). Use bounded bandwidth/IO and
   a timeout; never copy plaintext scratch, keys, readiness or native credentials.
3. Compare SHA256 and size of **both files** on both hosts, fsync remote files,
   then atomically rename the remote partial to `TIMESTAMP` and fsync its parent.
   Recheck remote digests. A transfer/hash/space failure exits nonzero without a
   success receipt or advancing the last-off-host timestamp. Retry the same point
   idempotently; never overwrite a different completed pair.
4. Record a private metadata-only receipt tying source timestamp, both hashes,
   journal sequence/hash and remote verification time. Count a recovery point only
   after **both** its main pair and a current complete journal are durable on ERP.
   Prune main ERP copies using the same dense count/30-day maximum; do not delete
   legacy/native/Press archives through this policy. Prune journal archives only
   while retaining a verified complete current journal and required recovery horizon.

Exact switch order (operations; these commands are not run by this patch):

1. Install the reviewed pinned tools checkout, private environment, copy/prune
   runners, alert unit and systemd files. Review actual Compose/volume mappings.
   Have deployments use the shared flock. Do not update runtime binds/images here.
2. `systemctl stop rag-backup.timer rag-backup-verify.timer`; let any active
   backup/verify service finish naturally. Do not interrupt a held lock.
3. Run one Python `backup`, `verify`, `journal`, both ERP copy modes, and the
   isolated `drill` below using the reviewed DR-capable app image and independent
   escrow. Check all production container IDs/start times/readiness unchanged.
4. `systemctl daemon-reload`; `systemctl start rag-backup.service`; require
   successful authenticated ERP copy/receipt. Then
   `systemctl enable --now rag-backup.timer rag-journal.timer rag-backup-prune.timer rag-backup-verify.timer`.
5. `systemctl list-timers --all 'rag-*'`; confirm the daily calendar was cleared,
   next 15-minute/minutely triggers and retained weekly verification. Observe at
   least two runs under chat/indexing load with unchanged production containers.
   On failure, stop the new timers and investigate; re-enabling the old daily
   outage runner requires an explicit maintenance window.

Alarm on nonzero exits and the age of the last **verified off-host** main point
and journal (main 900 seconds, journal 120 seconds), not file mtimes or timer
activation. Install/test delivery of `rag-backup-alert@.service`; journald alone
does not prove notification. A 15-minute *start interval* plus capture/copy time
can exceed a 15-minute RPO: shorten the timer (e.g. `*:00/10:00`) to leave a measured
completion budget before claiming RPO≤15min. Sustained retry exhaustion, missing
escrow or an empty-journal drill leaves D-04/D-05 open; no local test certifies
production RPO/RTO, ERP replication, Native/Press recovery or key retirement.

Online `restore BACKUP` requires empty SQL/Qdrant/volumes with all app services
stopped beforehand. Mount the supplied overlap recovery rings read-only at
`/run/config/{text,parts,result}-recovery.keyring` in the operator's recovery
Compose; it bind-mounts the reviewed reencrypt tool and uses the DR-capable app
image. It restores all four volumes, upgrades schema, terminally fences lost
in-flight chat attempts, rotates/verifies AES and replays the **current** external
journal before approval. It refuses a current journal that does not extend the
archived prefix. It never starts services. Use a fresh isolated target after a
partial failure; there is no implicit destructive replace flag for online sets.

### Schema and AES migration after restore

DRD1 restored a ten-table plaintext legacy snapshot. Re-encryption queried
`rag_writer_slots` before discovering that the snapshot predated v2. The committed
replacement validates schema/head **before any ORM data query**, and refuses with
`schema_upgrade_required` and an explicit instruction to keep fenced and run
`alembic upgrade head` on the isolated restore. It never stamps a schema or treats
missing tables as successful zero-row encryption. Upgrade schema explicitly, then
run with v1-retiring/v2-active recovery rings containing the correct purpose keys:

```sh
python3 infrastructure/production/dr.py fence /scratch-current-journal
dc run --rm --no-deps --entrypoint python -e PYTHONPATH=/app \
  -v "$PWD/tools/production/reencrypt.py:/run/reencrypt.py:ro" \
  -v /private/recovery-rings:/run/rotate:ro mediated-writer /run/reencrypt.py \
  --text-keyring /run/rotate/text-recovery.keyring \
  --parts-keyring /run/rotate/parts-recovery.keyring --result-keyring /run/rotate/result-recovery.keyring
# Repeat the same command with --apply, then --verify-only.
```

Here `dc` must refer exclusively to the isolated recovery stack and mount the
same `/scratch-current-journal` at `/run/rag-dr`. All its readers/writers must be
stopped; the CLI refuses a present readiness marker before connecting. The tool
is explicitly mounted because existing app Dockerfiles do not copy it. Never
pass a database password/key value in argv. This
authenticates chunks, derivative registry copies, staged parts and retained result
outbox rows with their original AAD; apply re-seals under active purpose keys with
fresh nonces and updates result digests in one transaction. A failed row rolls
back the transaction; TTLs and bindings stay intact. Verify-only additionally
refuses old-key references. Runtime rings are not rewritten by this tool. Native
Answer Vault and native replay/inbox records are outside its scope: preserve
`result-aes-v1` decrypt-only escrow and coordinate any native rotation separately.
Never infer key retirement from a zero-row report or a legacy diagnostic.

### One-command isolated drill

Run as root on a maintenance host with the reviewed images already loaded,
OpenSSL, Docker Compose, host `/usr/bin/python3` (Python 3.12+; stdlib only),
and sufficient encrypted/no-swap scratch. Run from the separate reviewed tools
checkout `/srv/rag/src-tools/RAG-SYSTEM-MVP-UNI`; no host application venv,
application packages or custom `PYTHONPATH` is required.
No image pull, build, production Compose file, production env, production volume,
published port, application endpoint or routed network is used. The MariaDB UID
is 999 for the reviewed image; scratch-only password files are owned accordingly.
The two datastore containers and one-shot app are capped at 0.5 CPU/768 MiB each;
datastore storage is bounded tmpfs. Large recovery sets require a separately
reviewed capacity profile; this bounded drill refuses/fails rather than falling
back to production storage. Inputs must be private files, including the manifests.

```sh
cd /srv/rag/src-tools/RAG-SYSTEM-MVP-UNI
/usr/bin/python3 infrastructure/production/dr.py drill \
  --backup /encrypted/backups/20261021T030000Z --backup-key /private/backup.key \
  --journal /replicated-current/tombstones.jsonl --scratch /private-tmpfs/dr \
  --app-image rag-assistant-app:reviewed-dr-fix \
  --db-image mariadb:11.8@sha256:6422478cb8e159f080fb1d8ccf65101e26fe51385787fde7d16c3b165a331f15 \
  --qdrant-image qdrant/qdrant:v1.13.6@sha256:bd67306b6cc77c98122cada2321eb60b20d00b19d26cb61c86681e7bd5951498 \
  --site motc.albasarcamp.org --pins /private/pins.json --retrieval-pins /private/retrieval.json \
  --text-keyring /private/text-recovery.keyring --parts-keyring /private/parts-recovery.keyring \
  --result-keyring /private/result-recovery.keyring --synthetic-tombstone
```

Before allocating scratch or starting datastores, the command probes the selected
app image using its own `python`, working directory `/app`, and `PYTHONPATH=/app`.
This network-disabled, read-only probe imports the mounted recovery tool and
replay implementation and executes the real Alembic `env.py` via an empty
current-head SQL interval. It does not open a database, apply DDL or stamp a
revision. `alembic heads` alone does not exercise `env.py` and is insufficient.
A missing import/dependency or incompatible migration environment refuses with
`dr_image_preflight_failed`, before any restore. The actual `alembic upgrade head`
still runs after isolated SQL restore; the probe does not certify live DDL.

The DRH2 failure `ModuleNotFoundError: scr.DB.config` occurred in the scratch
image's migration environment. Git tracks **`scr/DB/config.py`**, case-sensitive
on Linux. Rebuild the reviewed DR-capable app image with that exact path,
Alembic files and recovery dependencies, and rerun this command with its immutable
image ID/digest. Updating host Python, installing host packages or changing host
`PYTHONPATH` cannot fix a missing module inside the image. Never use a case alias,
schema stamp or skipped migration as a workaround. The exact image construction
fault remains to be confirmed by its release owner; a successful fake drill is
not proof that the deployed image or a live restore works.

The command authenticates/validates the recovery set, creates only a random
`rag-dr-*` isolated project with fresh datastore credentials, restores and reads
back SQL/Qdrant/files, explicitly upgrades the scratch schema, dry-runs/applies
AES migration, verifies active-key authentication, runs the real tombstone replay,
independently approves readiness, and destroys scratch containers/network/files.
Cleanup runs on failure and SIGINT/SIGTERM/SIGHUP; interrupted SIGKILL/host loss
still needs operator cleanup of the isolated `rag-dr-*` project/scratch directory.
Logs on scratch containers are disabled; the final JSON contains counts/status
only. Cleanup failure returns nonzero and preserves private scratch for diagnosis.
The external journal is copied outside the rollback tree and checked for source
changes before approval. Use a current independently replicated complete journal.
Each shell helper now supplies its own private `QDRANT_RAW` path, fixing DRH1's
`set -u` refusal. Deterministic helper/configuration errors refuse immediately;
transient readiness failures retry with a bounded timeout and identify the
unavailable scratch datastore. Host tooling cannot supply missing in-image
attestation functions: the reviewed DR-capable image remains required.

For DRD1 diagnosis only, `--legacy` accepts a checksum-validated plaintext legacy
set **inside this isolated drill**. Normal restore still refuses plaintext. A
legacy run or zero-ciphertext run always reports `recovery_proven: false`.
Global recovery requires an authenticated current set with real encrypted rows,
later-delete replay/deletion readback, and independently verified native/off-host
recovery. No run authorizes erasing old decrypt keys. For online archives, real
journal proof requires a sequence **newer** than the captured fence.

`--synthetic-tombstone` supplies the later-delete proof only when the real journal
is empty. It runs after normal migration, real replay and scratch readiness
verification, using only the generated isolated Compose credentials. Inside
scratch it inserts a random synthetic tenant/resource, encrypted chunk and text
registry row, job/dependency and encrypted result with a vault reference. The
result is the **RAG vault projection**; the native Frappe Answer Vault is outside
this drill and is never contacted or modified. The fixture uses ephemeral random
cryptographic material and fixed synthetic text, with no production keys or PII.

The tool saves a private `synthetic-incremental.json` delta in scratch, creates a
separate scratch revocation journal, and runs the existing writer reconciliation.
It restores the saved pre-revocation SQL rows and vector point, verifies that the
content is present again, then replays the preserved journal with the same real
reconciliation code. Independent readback requires the encrypted chunk/text rows
to be absent, the result ciphertext to be empty/refused, the catalog to be purged,
and the exact tuple's Qdrant count to be zero. Full row and vector/payload digests
check that unrelated SQL and Qdrant content has not changed. The fixture, delta,
journal and all scratch resources are destroyed even on failure.

JSON reports `later_delete_proof: "synthetic"` and the individual
`synthetic_tombstone` checks when that proof succeeds. A newer real journal takes
precedence (`later_delete_proof: "real-journal"`); any nonempty real journal skips
the synthetic test, and one no newer than the backup fence still leaves recovery
unproven. Without the flag, an empty journal still leaves recovery unproven.
Synthetic coverage never substitutes for the original backup's real ciphertext
coverage, current encrypted archive, or independent native/off-host acceptance.
The external journal, production readiness and production datastores stay intact.
Schema migration is distinct from AES
v2 migration. Lost in-flight chat jobs become terminal `failed` with incremented
lease fences on the isolated restored database; result outboxes/receipts and TTLs
are preserved, and no ambiguous model call is automatically redispatched.

### Release propagation

`runtime_guard.py` and `dr.py` ship at `/opt/rag/` inside both the application
and gateway images. The guard version changes only with the image digest;
moving `/srv/rag/current` or updating a source checkout cannot replace it.
`dr.py` also remains at `/app/infrastructure/production/` in the application
image for readiness attestation and is used by the host backup/restore tools.
The isolated DR drill bind-mounts its reviewed re-encryption tool; that scratch
project is not a production service.

**Rebuild/release both app and gateway images** from the reviewed commit, record
their immutable image digests, and recreate API, dispatcher, mediated-writer,
library-worker and gateway. Retrieval/datastores and the Press bridge need no
image change for this fix. The local build overlay's isolated API Dockerfile
also packages the same guard; release builds use `infrastructure/images/api.Dockerfile`.

Before redeploy, remove guard/source mounts from **every** host override and
redeploy/rollback script, including incident recovery mounts under
`/srv/rag/releases/runtime-*`. Review the merged `docker compose config` and
container `Mounts`: production mounts are data, secrets, approved manifests,
models or external DR state only; no checkout, Python file, `/app` or `/opt/rag`
overlay is permitted. Host redeploy scripts/overrides are external to this repo
and must preserve this boundary. Replacing Compose alone does not remove a
mount from an existing container; recreation is required.

Rollback selects the recorded compatible app **and** gateway image digests and
the matching reviewed Compose configuration, without restoring source mounts.
Keep current secrets, Vault/receipts and the external tombstone journal intact.
The packaged guard's readiness/schema/pin requirements must match the approved
DR state: preflight the image against that state before recreation and retain
fail-closed refusal on mismatch. Never fabricate readiness or weaken the guard
to make a rollback start. Older images lacking `/opt/rag/runtime_guard.py` are
incompatible with this Compose configuration; prepare a reviewed compatible
rollback image before rollout. Host backup/restore tools still require their
reviewed checkout deployment.

API additionally joins an `ingress` bridge: Docker internal-only bridges cannot
provide a general reply route for externally initiated connections. This bridge
is separate from gateway `egress`; firewall drops its NEW outbound flows while
preserving established replies. Validate this path from ERP in the VM acceptance
run. Extraction also checks the external DR marker at startup; journal metadata
is not a credential, and its mount remains read-only.

Purpose-key rotation uses a10-minute retiring verification window. Recreate the
services holding rotated file bind mounts (atomic host replacement does not
refresh an existing bind mount's inode), verify both ends within that window,
then revoke old key IDs per the WP1/3/5 contract. The native vault's encryption
key lifecycle/retained ciphertext recovery is managed separately on the native
host; a signing-key expiry must never grant access or erase a retained vault key.

## Guarded image rolls (mandatory)

Use `python3 -m tools.release.roll` from a separate pinned tools checkout. The
host-local `guard_rollout.py` used in redeploy11 is outside this repository;
replace its unconditional upstream assertion/blanket rollback wrapper with this
controller. Do not wrap exit 78 in another automatic rollback. Build/import
images **before** invoking the controller. No image build, pull, native site
change, migration, Modal start or billing change is performed by this command.

The controller holds the same `$RAG_BACKUP_DIR/.backup.lock` as backup/DR for the
whole roll. It requires independently recoverable baseline and candidate
**resolved Compose JSON**, immutable image IDs/digests for every service, and
read-only runtime bind mounts. Runtime code/guards must live in the image;
`/app`, `/opt/rag`, `.py`/`.sh` host mounts and symlinked runtime sources are
refused. Keep each bundle and its runtime inputs in a private release directory;
never point it at a moving `current` checkout. A changed bind fingerprint refuses
the next mutation. Neither sealing nor an old readiness file grants permission
to roll.

Before the first live recreate, the controller runs the image's actual
`/opt/rag/runtime_guard.py` for **both bundles**, for each selected role
(dispatcher before gateway), using its real environment, DR state and pins,
UID/GID10001, a read-only root and read-only volumes, `network_mode=none`, and
`python -c pass` as the guarded child. It never manufactures/migrates a marker.
Any failed guard dry-run refuses the roll without touching live services.

Immediately afterward, it probes from the existing gateway runtime with its
existing proxy-token file and CA: authenticated GET of the manifest's exact
Modal origin `/readyz`, and TLS GET of `https://gateway:8443/readyz?probe=upstream`.
Redirects and ambient proxies are disabled. The controller records a fresh
baseline class: `ready`, `upstream_unavailable`, `auth_failure`, or
`gateway_failure`. Three consecutive observations of the same acceptable class
and stable identity are required. `ready` requires paired 200, Modal's exact
`{"status":"ready"}`, `verified=true`, `generation=enabled`, every expected pool
ready, and deployment metadata equal to the approved runtime manifest projection.
`upstream_unavailable` requires paired 503, only the generation pool `not_ready`
or `circuit_open`, retrieval ready, and the same verified pins/deployment.
Timeouts, TLS errors, unknown evidence and direct 200/gateway 503 never qualify;
401/403 are explicitly `auth_failure` and refuse before mutation or trigger
rollback afterward. Identity changes also trigger rollback.

**Baseline equality is the default for image rolls and config-only reloads.**
An unavailable Modal GPU does not prevent a backend release when packaged guard
dry-runs, gateway-local health, pins, signed self-checks and strict permit
refusals pass. The baseline may remain unavailable or become ready. A ready
baseline followed by a confirmed shared 503 also completes the roll, alerts,
and records `fresh_upstream_gate=upstream_unavailable`; it never causes a
capacity-only rollback. Local/authorization failures still restore baseline.
Permits must remain CLOSED through fail-closed refusal while generation is
unavailable. No fallback, generation request, Modal start or billing change is
performed. Deployment completion is **not production inference acceptance**.

Use `--require-upstream-ready` explicitly before enabling a canary or any
operation requiring fresh inference readiness. In this mode a pre-roll 503
refuses with exit 78 and no mutation. A shared 503 after mutation settles as
`BLOCKED_UPSTREAM_UNAVAILABLE`, alerts and exits 78 without rollback, stopping
the remaining roles. Do not wrap exit 78 in automatic rollback.

```sh
# Routine backend image roll, including confirmed shared 503 baselines:
python3 -m tools.release.roll roll --plan /srv/rag/releases/roll-ID/plan.json
# Explicit readiness requirement before canary enablement:
python3 -m tools.release.roll roll --plan /srv/rag/releases/roll-ID/plan.json --require-upstream-ready --strict-probe-timeout 10
```

Plan `budgets` default to `max_age=120`, `preflight=120`, `postroll=120`,
`retry=10`, `successes=3`, `local=180`, `strict=10`. Each upstream phase has one
monotonic total deadline including request time and sleeps. Gates expire after
120 seconds and repeat before a service if stale. Direct health uses a 3-second
connect/10-second request timeout, also bounded by the phase deadline.
`--strict-probe-timeout SECONDS` overrides the strict adapter deadline. It must
be positive and finite. Partial/late streaks never authorize mutation.

Completed rolls exit 0 with `DEPLOYED`, `baseline_upstream_class`,
`fresh_upstream_gate` (unavailable if any gate saw that class), and local/strict
verification flags. The CLI exposes both classes. Outages alert even when the
roll completes; alert failure records `alert_failed=true` and preserves the
completed deployment. Rollback failure leaves `ROLLBACK_REQUIRED` for recovery.

Prepare a private plan, for example `/srv/rag/releases/roll-ID/plan.json`:

```json
{
  "baseline": "/srv/rag/releases/roll-ID/baseline.json",
  "candidate": "/srv/rag/releases/roll-ID/candidate.json",
  "state": "/srv/rag/releases/roll-ID/state.json",
  "backup_root": "/encrypted/backups",
  "scratch_root": "/dev/shm",
  "roles": ["dispatcher", "gateway", "api", "mediated-writer", "library-worker"],
  "pools": ["medmo", "bge-m3", "bge-reranker-v2-m3"],
  "generation_pool": "medmo",
  "local_check": ["/srv/rag/releases/roll-ID/check-local"],
  "strict_check": ["/srv/rag/releases/roll-ID/check-strict-refusals"],
  "watchdog_check": ["/srv/rag/releases/roll-ID/check-watchdog-armed"],
  "alert": ["/srv/rag/releases/roll-ID/alert-upstream-unavailable"],
  "budgets": {"max_age": 120, "preflight": 120, "postroll": 120,
              "retry": 10, "successes": 3, "local": 180, "strict": 10}
}
```

Use the **actual** pool labels from the approved gateway; the example is not
pool discovery. These four executable adapters are **operator-supplied**, not
shipped scripts. They must be pinned with the release and return nonzero on
missing evidence; a no-op is not a valid adapter. `local_check` verifies running
processes, exact intended image/config/pins, TLS/egress, purpose-key availability
and signed self-checks without requiring Modal availability. It must accept the
expected mixed-role state during a staged roll and restored baseline after a
rollback. `strict_check` proves unavailable generation remains refused/deferred
at the permit boundary, without dispatching generation or enabling fallback.
This includes the signed expired-permit probe. The controller supplies
`RAG_ROLL_UPSTREAM_CLASS` and `RAG_ROLL_PROBE_TIMEOUT_SECONDS` in its environment
and bounds the whole adapter subprocess (default 10 seconds). The adapter must
use a shorter HTTP timeout and test local refusal without waiting for upstream
readiness or GPU allocation. A shared 503 health classification may skip its
upstream-ready assertion, **never** the signed local refusal proof. A timeout
or missing proof fails closed; a timed-out probe is not evidence of refusal.
Remove the external wrapper's 180-second pre-roll expired-permit/ready wait:
run these checks through the controller's bounded `strict_check` adapter.
`watchdog_check` proves an independent host supervisor will invoke `recover`
with this exact sealed plan after controller exit/loss; it must not depend on
the controller's terminal session. `alert` delivers a metadata-only operator
alert. Adapter output and exception strings are suppressed. Alert failure is
recorded as `alert_failed=true` and does not roll back a settled upstream outage.
Never supply secret values in argv or log prompt/chunk/PII data in adapters.

Exact ops sequence, after reviewed image builds/imports and backup:

```sh
umask 077
# The directories/configs below are immutable release paths, not current links.
# Resolve the existing live bundle and the reviewed candidate separately.
docker compose --env-file /srv/rag/releases/roll-ID/baseline.env \
  -f /srv/rag/releases/roll-ID/baseline.compose.yml config --format json \
  > /srv/rag/releases/roll-ID/baseline.json
docker compose --env-file /srv/rag/releases/roll-ID/candidate.env \
  -f /srv/rag/releases/roll-ID/candidate.compose.yml config --format json \
  > /srv/rag/releases/roll-ID/candidate.json
# Ensure every resolved image is its reviewed local sha256 ID or repo@sha256.
# Install/review the four adapters and independent watchdog before proceeding.
python3 -m tools.release.roll seal --plan /srv/rag/releases/roll-ID/plan.json
python3 -m tools.release.roll roll --plan /srv/rag/releases/roll-ID/plan.json
# Independent supervisor, on controller completion/loss (same shared lock):
python3 -m tools.release.roll recover --plan /srv/rag/releases/roll-ID/plan.json
```

`seal` only records runtime bundle fingerprints; review the sealed plan before
arming the watchdog. Keep JSON/env/plan files 0600 under a 0700 directory because
resolved environment values may contain secrets. Scratch is private and removed
on completion. Use a new roll ID/state path for each attempt. A watchdog cannot
acquire the lock while the controller is active; retry later without breaking
it. Missing/corrupt/nonterminal state restores baseline. Only completed states
or explicit `BLOCKED_UPSTREAM_UNAVAILABLE` with all three verified evidence flags
disarm restoration. Recovery validates the sealed baseline independently of the
candidate, which may be damaged. Leave strict settings and permit enforcement
unchanged while the owner resolves upstream capacity/budget; no automatic
provider/region/workspace switch or redeploy loop is allowed.

## Online schema and recovery image checks (DR-SCHEMA)

Online capture uses the real library job lifecycle fields (`lease_fence`,
`attempts`, lease/scheduling/completion timestamps and v2 generation metadata).
`rag_library_jobs` has **no `updated_at` column** at head
`20261023_permit_window` (run `alembic upgrade head` before serving; see
[permit migration rollout](RUNBOOK.md#rag-permit-window-release-migrate-before-serving-redeploy19)). Before selecting the consistency certificate, the
host tool checks its metadata-only projection against live
`information_schema.columns`. Missing fields refuse capture with the exact
required table/column and migration guidance. Never add a guessed production
column, stamp a head, or remove a fence to bypass this check. The host runner
still requires only stdlib; model and actual-migration tests validate its SQL.

The release builder preserves case with `git archive`; the reviewed COPY and
ignore sets already include `scr/DB/config.py`. The observed image defect was
owner-only source directory permissions, preventing recovery's UID 0 from
traversing code with all capabilities dropped. API/gateway Dockerfiles now
normalize read/traverse permissions on their existing code allowlist; no new
source tree or runtime secret is copied. The offline preflight runs as the same
UID 0 as scratch migration, with a read-only root, all capabilities dropped,
no network and a private 64 MiB `/tmp` (required by `qdrant_client`/`portalocker`).

**Rebuild the API/recovery image from the reviewed fix commit.** Use the release
builder's `rag-api:<full-reviewed-fix-commit>` tag (or its verified image digest)
for `dr.py drill --app-image`; rebuilding gateway is needed only when releasing
its permission normalization. A host checkout/PYTHONPATH change cannot repair
an existing image. There is no verified compatible interim recovery tag in the
DR round-2 report: retained `a0-3c6ccc1` and `a0-e7212ad` are rollback images,
not evidence of a passing drill. Keep the daily fallback enabled until fresh
online captures, authenticated ERP receipts and actual online timer runs pass.
A successful preflight alone does not prove restore, RPO or RTO.

On a Linux root test runner, with reviewed images **already loaded**, exercise
real migration DDL under the scratch identity and mounts (no pulls/builds):

```sh
RAG_DR_TEST_APP_IMAGE=rag-api:<full-reviewed-fix-commit> \
RAG_DR_TEST_DB_IMAGE=mariadb@sha256:<reviewed-loaded-digest> \
python -m pytest test/tools/production/test_dr_import.py::test_real_recovery_image_alembic_upgrade_head -q
```

The test creates an isolated internal network and disposable tmpfs MariaDB,
runs the real image preflight and `alembic upgrade head`, checks the head and
always destroys its containers/volumes. Without these explicit images it skips;
that skip must not be reported as image/migration success. The separate guarded
MariaDB test in `test_dr_schema.py` executes the exact certificate SQL against
the repository's actual migrations; SQLite model tests also run by default.

## Config-only reload with unavailable upstream

Set `"mode": "config-only"` in the private roll plan and use the normal `seal`,
`roll`, and independent `recover` commands. The default remains `image-roll`.
A config-only reload permits only the selected roles' environment values and
sources of **read-only regular config-file binds** to differ. All images in
both bundles, service membership, commands/entrypoints, mount targets/options,
networks, volume declarations and unselected services must match. Keep the
original config/key files at separate immutable baseline paths for rollback.
Changes to a readonly directory source need an ordinary roll. Do not point both
bundles at a file that was overwritten in place.

Both bundles' packaged guard dry-runs, local checks and bounded strict
permit-refusal checks remain mandatory. Config-only uses the same baseline
equality policy as image rolls, including identity, pin, retrieval and
consecutive-observation requirements. `--require-upstream-ready` applies to
both modes. Completed reloads record `mode=config-only` with both upstream
classes and verification flags; they do not constitute inference acceptance.

## Acceptance controller volume migration on db-server

This is a coordinated operator operation on **db-server**, not a command to run
on the development host. Do not migrate while acceptance/fault/network journal
writers are active. This storage migration changes mounts and therefore needs
an **ordinary roll** with the baseline equality gates above; it cannot be combined with
a key-only config reload. For the existing legacy baseline that cannot seal,
first perform the separately reviewed, backed-up controller storage recreation
below, then capture that migrated live baseline for future guarded rolls. The
roll tool deliberately offers no bypass for the legacy writable binds.

1. Inventory the exact live gateway/controller/observer units and mount targets.
   Disable new acceptance actions; stop the run's controller/sampler/observer
   units and quiesce gateway writes in a maintenance window. Keep the same
   approved run/action ledger; do not reset consumed IDs. Make a private
   metadata-preserving backup of
   `/srv/rag/.tools/ac4-605d4a81/controllers/{state,journal}` (including hidden
   ledger/lock files), current gateway config, Compose and unit overrides.
   Keep it outside the release rollback tree; do not print journal contents.
2. Choose a currently approved 32-hex `ACCEPTANCE_RUN_ID` with
   `ACCEPTANCE_STARTS_AT`/`ACCEPTANCE_EXPIRES_AT` UTC epoch seconds (<=4h).
   Reusing an expired run requires fresh approval and preservation of the old
   replay ledger, never extension of old signed actions. As the host operator:

   ```sh
   umask 077
   for kind in state journal; do
     volume="rag-acceptance-${ACCEPTANCE_RUN_ID}-${kind}"
     docker volume create --driver local \
       --label org.makka.owner=acceptance-controller "$volume"
     mountpoint=$(docker volume inspect --format '{{.Mountpoint}}' "$volume")
     # Verify Driver=local, Scope=local, no Options, no symlinks, and an EMPTY
     # destination before copying. Abort if the volume already contains data.
     test -z "$(ls -A "$mountpoint")" || exit 1
     cp -a "/srv/rag/.tools/ac4-605d4a81/controllers/$kind/." "$mountpoint/"
     chown -R 10001:10001 "$mountpoint"
     find "$mountpoint" -type d -exec chmod 0700 {} +
     find "$mountpoint" -type f -exec chmod 0600 {} +
     # Independently compare file names/content hashes against the frozen source
     # without logging contents, and reject links/nonregular ledger entries.
   done
   ```

3. Remove **both** old writable binds from every production override, including
   their old absolute container targets. Add the reviewed
   `tools/acceptance_v2/deploy/acceptance-state.compose.yml` overlay. The new
   targets are `/var/lib/acceptance/state` and `/var/lib/acceptance/journal`.
   Update the gateway acceptance config and fault controller config to these
   paths, keeping actions/config/public key read-only. Render
   `acceptance-controller-state.conf.in` with the real inspected mountpoints;
   install it as a systemd drop-in and `systemctl daemon-reload`. Ensure the
   host controller UID/GID10001 retains its narrowly delegated operator rights.
   Render the **separate operator project's** observer journal mount as the
   external journal named volume at `/operator/gateway`, read-only. No Docker
   socket or native private key enters gateway/observers.
4. Resolve and inspect Compose JSON: no legacy writable binds remain, both
   external volumes and the complete `x-acceptance-controller-state` declaration
   survive resolution. Independently inspect volume driver/options/owner label,
   UID/GID10001 and0700. Run the pinned image guard dry-run read-only, local and
   strict checks, then recreate only the gateway/affected operator containers
   with their **unchanged immutable images** under the approved maintenance
   procedure. Never copy runtime Python/guard code into the container.
5. Inspect actual container `Mounts` (Type=volume; correct names/targets), verify
   identical consumed-action ledger and journal hash/count at cutover, gateway
   health, signed refusal of a replayed/expired action, and an authorized
   metadata-only journal append visible to the independent read-only observer.
   Resume only currently approved controllers. Preserve old directories and
   private backups for rollback; do not erase state at run expiry.
6. Capture the migrated live config as the baseline, plus the key/config-only
   candidate with the **same** volume declarations and unchanged images. Set
   plan `mode=config-only`, seal, arm the independent watchdog and roll. The
   actual local Docker metadata is rechecked before every forward recreation;
   mutable ledger bytes never enter bundle fingerprints.

If cutover fails, quiesce writers again and preserve the **newest** volume ledger
and journal before reverting mounts/config/units. Copy those current files back
to the old private directories (or keep the new volumes mounted); never restore
an older consumed-action ledger or replay a fault. Recreate the previous gateway
with unchanged image, verify local/strict checks, and restore the operator
mount configuration. Do not run two journal writers against different copies.
After migration, core rollback/recover use the sealed named-volume baseline.
An expired run window refuses new forward rolls; recovery can still restore
that baseline and never deletes or rewinds acceptance state. Window expiry does
not stop services: signed actions enforce runtime expiry, and the operator must
disarm controllers and archive the journal under the retention policy.


Expired acceptance declarations during backend rolls:
`seal` and subsequent bundle checks preserve the declared external state/journal
volumes, run ID, timestamps and consumed-action ledger. Once the window expires,
an inert gateway (unset `ASSISTANT_GATEWAY_ACCEPTANCE_FILE`) or a configured
controller with an empty actions directory is treated as having no active window;
the tool logs `acceptance_window_expired_disarmed`. This grants no approval and
creates no new acceptance window. Installed actions under an expired window, or
a foreign run, still refuse sealing. The configuration and actions directory must
resolve through read-only binds; missing, ambiguous, linked or unreadable action
storage fails closed. Host controller/sampler units must remain quiesced under
the existing operator preflight checks; the roll tool does not stop or disarm them.

The gateway validates the typed envelope and checks permit time/deadline locally
before admission and MedMo readiness. Invalid time returns 410 without upstream
I/O. A valid permit waits for readiness without being consumed; dispatch rechecks
expiry and performs the existing atomic SQL single-use consumption immediately
before sending. Generation POSTs retain the no-retry/uncertain-result contract.
Durable replay/fence checks currently remain at that SQL consumption boundary:
pre-readiness durable replay refusal needs a non-consuming validation method on
`PermitService` and its `GatewayPermitAdapter` (backend WP ownership).
A gateway image rebuild is required to deploy this ordering change.

## Operator-approved pin transition (ROLL-PIN-TRANSITION)

Use `pin-transition` when only the approved Modal manifest and canonical pin
files change. This is a config-only operation: images, environment, endpoint,
credentials, retrieval pins, commands, networks and data volumes stay identical.
It does not start/deploy Modal, mint permits, run inference, enable native
features or constitute live acceptance. Keep generation/general OFF throughout.
The `--from`/`--to` values are **runtime image identities**, not TOML file hashes
and not the paired probe identities. `--approval` must equal the candidate
manifest **and** canonical deployment approval. `--operator` is the authenticated
operator's audit identifier; running the command is the explicit approval.

Provision a **dedicated** private 0600 key containing 64 lowercase hex characters
(32 random bytes); escrow it independently. Do not reuse backup/permit/token
keys or put key contents in arguments. The operator-held key authenticates
HMAC-SHA256 declarations, domain-separated as `RAG-PIN-TRANSITION/1`. Key holders
are trusted operators; this is not a third-party signature/nonrepudiation claim.
The independent 0700 DR audit directory contains an fsynced, chained,
append-only `pin-transitions.jsonl`; replicate it and the key separately.
Declarations never enter the deletion replay `tombstones.jsonl`.

Prepare immutable resolved baseline/candidate JSON using the normal roll
procedure above. Both initially use the **currently approved marker**, possibly
an earlier transition's file overlay, and the same live `/run/rag-dr` bind.
Only manifest **regular file** sources may differ; do not overwrite old files.
All dispatcher/gateway/mediated-writer services must be running and included in
`roles` in that order. Include other application services in the bundles: all
application readers/writers are stopped during attestation, and previously
running services are restored before the normal roll gates. Review/install the
existing local, strict-refusal, watchdog and alert adapters. The strict adapter
must prove expired permits fail locally even when Modal returns 503.

Add this object to a fresh private plan (with a new `state` path). The marker's
parent must be an existing private **new release directory**; the marker and
`candidate-attested.json` must not exist. Keep audit/marker files outside the
live DR directory and outside baseline bind directories, so the baseline bundle
fingerprint cannot change when they are written. Existing application UID/GID
and marker mode are retained on the new marker.

```json
"pin_transition": {
  "roll_id": "pin-align-56cfbae-1",
  "dr_directory": "/srv/rag/dr-state",
  "journal_directory": "/srv/rag/dr-pin-transitions",
  "signing_key": "/srv/rag/secrets/ops/pin-transition.key",
  "marker": "/srv/rag/releases/pin-align-56cfbae-attested/readers-ready.json"
}
```

Use the actual authoritative DR directory from the resolved baseline, rather
than assuming the example path. Before running, resolve PA-01's acceptance
volume **declaration** mismatch against actual storage and the preserved,
disarmed ledger using the acceptance volume runbook. Do not rename/copy/rewind
state, invent a new acceptance window, or change volume validation to seal it.
The new transition path retains all existing acceptance storage checks.

Exact command sequence on the RAG host, after those reviewed inputs and the
independent watchdog are installed (no manual marker edit or preliminary
candidate `seal`):

```sh
umask 077
# Install reviewed tools/release/roll.py and infrastructure/production/dr.py
# together in the operator checkout. Existing application images are retained:
# their existing packaged dr attest and RAG-READY/3 guard are sufficient.
# Review plan.json, both resolved bundles, file digests, operator key provenance,
# and recovery supervisor. The watchdog calls recover with this same plan.
python3 -m tools.release.roll pin-transition \
  --plan /srv/rag/releases/pin-align-56cfbae/plan.json \
  --from a013ee5e37996ec65f84e1f3eb968318fdc75f2ca5f4b9cf6a621b222e0ca016 \
  --to a813931c20f4451c227e3cb2f3ea4ca24582b93909a9ed84b4c1456d1b528638 \
  --approval 2026-10-21-owner-gpu-fallback \
  --operator reviewed-operator-id
# Independent supervisor on controller exit/loss, after acquiring the same lock:
python3 -m tools.release.roll recover \
  --plan /srv/rag/releases/pin-align-56cfbae/plan.json
```

The command seals baseline recovery information, appends a signed `requested`
declaration and records `ROLLBACK_REQUIRED` **before** stopping services. It uses the candidate
mediated-writer image's existing `dr attest` against the stopped target to check
schema head, drained producers, compatible pins and the unchanged authoritative
tombstone journal. A currently valid baseline marker supplies the prior
reconciliation evidence; a changed journal refuses instead of skipping replay.
Only that proof can issue the isolated candidate `RAG-READY/3` marker. No shared
marker or deletion journal is rewritten. The candidate gets an explicit
read-only marker-file overlay; the baseline remains independently startable.

After attestation, a second signed `attested` declaration references the signed
request; failed attestations retain their signed request. The declaration binds old/new pin-file hashes, runtime identities,
exact probe identities, approval, operator, roll/state, sealed bundles and
marker/attestation hashes. The plan is atomically updated to the new immutable
`candidate-attested.json` and declaration signature. Then the baseline restarts
and the standard config-only roll runs both packaged guard dry-runs, consecutive
baseline observations, local checks and strict permit refusal checks. Only the
exact declared probe change, after **gateway** recreation, is accepted. Every
other change refuses. Actual recreated gateway/dispatcher/writer containers
must load the new identity/approval; worker pin bytes must match the attestation.
Every bundle check revalidates declaration, marker and current journal equality.
The roll state includes the declaration signature for the audit join.

503 upstream is allowed only with complete unchanged retrieval/pin evidence
and strict local refusals; auth/TLS/partial evidence still fails. Controller
failure or interrupt restores the sealed baseline; independent recovery needs
only that baseline, even if candidate/key/audit files are damaged. Failed
restoration retains `ROLLBACK_REQUIRED`. A failed attempt consumes its state/
roll ID; investigate it and prepare a fresh ID/directory rather than rewriting
or deleting audit evidence. No live host test is implied by offline tests.

For an intentional rollback after a completed transition, prepare a **new**
plan/state/roll ID and marker directory. Use the deployed attested candidate as
its baseline; prepare a candidate retaining that marker overlay and current
journal but restoring the previously retained old manifest/pin file sources.
Run `pin-transition` with `--from a813931c... --to a013ee5e...` (full identities)
and `--approval 2026-10-20-owner`, with the reviewed operator ID. This obtains a
fresh stopped-target attestation and a **new signed reverse declaration**;
never edit an old declaration, marker, consumed state or current tombstones.
