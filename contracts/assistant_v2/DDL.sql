-- Specification sketch only, NOT an executable migration. WP3 owns Alembic.
-- MariaDB 11.8 on Host3, utf8mb4, UTC DATETIME(3); digest columns store hex.
-- Composite FKs below require equivalent unique keys on existing job bindings.
CREATE TABLE rag_checkpoint_requests (
  site VARCHAR(255) NOT NULL,
  checkpoint_id VARCHAR(128) NOT NULL,
  job_id VARCHAR(128) NOT NULL,
  source_revision BIGINT NOT NULL,
  owner_pseudonym VARCHAR(128) NOT NULL,
  channel_id VARCHAR(128) NOT NULL,
  stage VARCHAR(24) NOT NULL,
  dependency_hash CHAR(64) NOT NULL,
  dependencies_json JSON NOT NULL, -- IDs/digests/versions only, never chunks
  policy_version VARCHAR(128) NOT NULL,
  state VARCHAR(24) NOT NULL, -- pending/allowed/denied/expired/cancelled
  event_id VARCHAR(128) NOT NULL,
  stream_sequence BIGINT NOT NULL,
  created_at DATETIME(3) NOT NULL,
  deadline_at DATETIME(3) NOT NULL,
  decided_at DATETIME(3) NULL,
  refusal_code VARCHAR(40) NULL,
  PRIMARY KEY (site, checkpoint_id),
  UNIQUE KEY checkpoint_event (site, event_id),
  UNIQUE KEY checkpoint_stream (site, owner_pseudonym, channel_id, stream_sequence),
  KEY pending_checkpoint (site, state, deadline_at),
  KEY checkpoint_job (site, job_id, source_revision)
);

CREATE TABLE rag_stage_permits (
  site VARCHAR(255) NOT NULL,
  permit_id VARCHAR(128) NOT NULL,
  checkpoint_id VARCHAR(128) NOT NULL,
  job_id VARCHAR(128) NOT NULL,
  source_revision BIGINT NOT NULL,
  owner_pseudonym VARCHAR(128) NOT NULL,
  channel_id VARCHAR(128) NOT NULL,
  stage VARCHAR(24) NOT NULL,
  dependency_hash CHAR(64) NOT NULL,
  policy_version VARCHAR(128) NOT NULL,
  consumer VARCHAR(16) NOT NULL,
  issued_at DATETIME(3) NOT NULL,
  start_before DATETIME(3) NOT NULL,
  consumed_at DATETIME(3) NULL,
  consumption_id VARCHAR(128) NULL,
  PRIMARY KEY (site, permit_id),
  UNIQUE KEY permit_checkpoint (site, checkpoint_id),
  CHECK (start_before > issued_at AND TIMESTAMPDIFF(MICROSECOND, issued_at, start_before) <= 1000000),
  FOREIGN KEY (site, checkpoint_id) REFERENCES rag_checkpoint_requests (site, checkpoint_id),
  KEY permit_expiry (start_before, consumed_at)
);

CREATE TABLE rag_result_outbox (
  site VARCHAR(255) NOT NULL,
  result_id VARCHAR(128) NOT NULL,
  event_id VARCHAR(128) NOT NULL,
  job_id VARCHAR(128) NOT NULL,
  source_revision BIGINT NOT NULL,
  owner_pseudonym VARCHAR(128) NOT NULL,
  channel_id VARCHAR(128) NOT NULL,
  dependency_hash CHAR(64) NOT NULL,
  manifest_json JSON NOT NULL, -- complete immutable metadata manifest
  algorithm VARCHAR(24) NOT NULL,
  key_id VARCHAR(128) NOT NULL,
  nonce BINARY(12) NOT NULL,
  ciphertext LONGBLOB NOT NULL, -- includes 16-byte GCM authentication tag
  ciphertext_digest CHAR(64) NOT NULL,
  aad_digest CHAR(64) NOT NULL,
  state VARCHAR(24) NOT NULL, -- pending/receipted/refused/expired
  stream_sequence BIGINT NOT NULL,
  receipt_event_id VARCHAR(128) NULL,
  vault_id VARCHAR(128) NULL,
  card_id VARCHAR(128) NULL,
  created_at DATETIME(3) NOT NULL,
  expires_at DATETIME(3) NOT NULL,
  receipted_at DATETIME(3) NULL,
  next_attempt_at DATETIME(3) NOT NULL,
  PRIMARY KEY (site, result_id),
  UNIQUE KEY result_event (site, event_id),
  UNIQUE KEY result_revision (site, job_id, source_revision),
  UNIQUE KEY result_nonce (site, key_id, nonce),
  KEY result_poll (site, owner_pseudonym, channel_id, state, next_attempt_at),
  KEY result_expiry (expires_at),
  CHECK (expires_at > created_at AND TIMESTAMPDIFF(SECOND, created_at, expires_at) <= 2592000)
);

CREATE TABLE rag_prompt_dependencies (
  site VARCHAR(255) NOT NULL,
  job_id VARCHAR(128) NOT NULL,
  source_revision BIGINT NOT NULL,
  dependency_hash CHAR(64) NOT NULL, -- manifest hash, not citation hash
  ordinal INT NOT NULL,
  dependency_id VARCHAR(128) NOT NULL,
  kind VARCHAR(16) NOT NULL,
  digest CHAR(64) NOT NULL,
  dependency_version BIGINT NOT NULL,
  resource_kind VARCHAR(16) NULL,
  resource_id VARCHAR(128) NULL,
  resource_version BIGINT NULL,
  owner_pseudonym VARCHAR(128) NULL,
  course_id VARCHAR(128) NULL,
  lesson_id VARCHAR(128) NULL,
  placement_id VARCHAR(128) NULL,
  semester_id VARCHAR(128) NULL,
  derived_from_json JSON NOT NULL,
  expires_at DATETIME(3) NOT NULL,
  PRIMARY KEY (site, job_id, source_revision, dependency_hash, dependency_id),
  UNIQUE KEY dependency_order (site, job_id, source_revision, dependency_hash, ordinal),
  KEY dependency_resource (site, resource_id, resource_version),
  KEY dependency_expiry (expires_at),
  CHECK (resource_kind <> 'academic' OR
    (resource_id IS NOT NULL AND resource_version IS NOT NULL AND course_id IS NOT NULL
     AND lesson_id IS NOT NULL AND placement_id IS NOT NULL AND semester_id IS NOT NULL)),
  CHECK (resource_kind <> 'private' OR
    (resource_id IS NOT NULL AND resource_version IS NOT NULL AND owner_pseudonym IS NOT NULL))
);
-- Atomic permit CAS (same DB time source and binding checks under job lock):
-- UPDATE rag_stage_permits SET consumed_at=UTC_TIMESTAMP(3), consumption_id=:attempt
-- WHERE site=:site AND permit_id=:permit AND consumed_at IS NULL
-- AND job_id=:job AND source_revision=:revision AND stage=:stage
-- AND dependency_hash=:hash AND consumer=:consumer
-- AND issued_at <= UTC_TIMESTAMP(3) AND UTC_TIMESTAMP(3) < start_before;
-- Require affected_rows=1; failed start does NOT make a permit reusable.
