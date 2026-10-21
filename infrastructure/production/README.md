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
tools/production/backup.sh --label pre-upgrade --min-free-mb 5120
tools/production/backup.sh --prune-only --keep 96
tools/production/restore.sh --verify-only /encrypted/backups/20261019T030000Z
# On an empty isolated recovery stack, with ALL app readers/writers stopped:
tools/production/restore.sh /encrypted/backups/20261019T030000Z
```

Every backup pauses API/dispatcher/sandbox/mediated-writer, dumps only local
MariaDB-RAG, snapshots Qdrant, archives originals/reports and verifies row,
point and file hashes. An unpublished partial is atomically renamed only after
encryption succeeds. Ciphertext is AES-256-CBC/PBKDF2 with independent
HMAC-SHA256 (encrypt-then-MAC); verify authentication before decryption. The
key is passed by private file path, never by value. Ciphertext has no plaintext
manifest or original filenames. Unknown/plaintext/modified archives fail before
any target call. Counts alone cannot prove semantic correctness; the drill
also verifies deletion of an original that existed in the older snapshot.

Run an external host scheduler for 15-minute RPO targets and **daily retention
pruning even during backup failures**. Every derivative backup expires by age
<=30 days, including `--label` backups; count retention may remove it sooner.
The source student's native Raven messages are never touched. Do not archive
the external tombstone journal, readiness marker, replay Redis state or keys
inside this rollback set. Archives of derivatives on off-host destinations must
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

`scheduled` creates the existing authenticated encrypted format, runs the full
offline dump/snapshot/archive verifier, and always attempts retention pruning,
including when backup or verification fails. It returns nonzero on any failure.
The backup shell command already serializes concurrent backups. No keys, journal,
readiness markers, or production credentials enter the archive. Scheduler setup
belongs to operations; this patch does not install or enable a job. Example root
crontab (the private environment file contains exported paths, never key values):

```cron
*/15 * * * * cd /srv/rag/current && . /srv/rag/config/backup-host.env && /usr/bin/python3 -m tools.production.dr_backup scheduled
7 2 * * * cd /srv/rag/current && . /srv/rag/config/backup-host.env && tools/production/backup.sh --prune-only
```

Monitor nonzero exits and the last successful verified backup timestamp. This
command does not establish independent key/journal escrow or off-host replication.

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
OpenSSL, Docker Compose, Python 3.12+, and sufficient encrypted/no-swap scratch.
No image pull, build, production Compose file, production env, production volume,
published port, application endpoint or routed network is used. The MariaDB UID
is 999 for the reviewed image; scratch-only password files are owned accordingly.
The two datastore containers and one-shot app are capped at 0.5 CPU/768 MiB each;
datastore storage is bounded tmpfs. Large recovery sets require a separately
reviewed capacity profile; this bounded drill refuses/fails rather than falling
back to production storage. Inputs must be private files, including the manifests.

```sh
python3 infrastructure/production/dr.py drill \
  --backup /encrypted/backups/20261021T030000Z --backup-key /private/backup.key \
  --journal /replicated-current/tombstones.jsonl --scratch /private-tmpfs/dr \
  --app-image rag-assistant-app:reviewed-dr-fix \
  --db-image mariadb:11.8@sha256:6422478cb8e159f080fb1d8ccf65101e26fe51385787fde7d16c3b165a331f15 \
  --qdrant-image qdrant/qdrant:v1.13.6@sha256:bd67306b6cc77c98122cada2321eb60b20d00b19d26cb61c86681e7bd5951498 \
  --site motc.albasarcamp.org --pins /private/pins.json --retrieval-pins /private/retrieval.json \
  --text-keyring /private/text-recovery.keyring --parts-keyring /private/parts-recovery.keyring \
  --result-keyring /private/result-recovery.keyring
```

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

For DRD1 diagnosis only, `--legacy` accepts a checksum-validated plaintext legacy
set **inside this isolated drill**. Normal restore still refuses plaintext. A
legacy run or zero-ciphertext/empty-journal run always reports `recovery_proven:
false`. Global recovery requires an authenticated current set with real encrypted
rows plus a later nonempty tombstone replay/deletion readback, and independently
verified native/off-host recovery. No run authorizes erasing old decrypt keys.

### Release propagation

`dr.py` is used by host backup/restore tools and by the new in-container readiness
attestation. It is copied into the application image, so **rebuild/release the app
image** before approval/drills; the drill bind-mounts its reviewed re-encryption
tool. `runtime_guard.py` is bind-mounted at `/opt/rag/runtime_guard.py` for API,
dispatcher, mediated-writer, library-worker and gateway. Recreate these services
after replacing the file (atomic replacement leaves existing bind inodes stale).
Retrieval/datastores do not load it. Host tools/README require checkout deployment;
no Press/Frappe image change is required. Gateway uses the same host guard mount;
no gateway image rebuild is needed solely for this change.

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
