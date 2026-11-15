"""Capture, remove, and verify a retirement's current-project trace scope."""
from hashlib import sha256
import json
from uuid import UUID
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_trace import (RetirementTraceInventory, RetirementTraceProviderInventory,
    RetirementTraceReceipt, RetirementTraceScopeReceipt)
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_trace_catalog import scan_trace_roots
from scr.stores.access.retirement_trace_evidence import require_trace_scope_receipt
from scr.stores.access.retirement_trace_inventory import capture_trace_inventory
from scr.trace_attempt_ledger import TraceAttemptLedger
from scr.trace_retirement_cleanup import TraceRetirementTarget
from scr.trace_retirement_plan import capture_trace_plan, apply_trace_plan


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def _locked(session, reference, scope):
    subject = lock_retirement_subject(session, site=scope[0], owner_user_id=scope[1])
    op = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
    if op is None or (op.site, op.owner_user_id, op.identity_epoch) != scope or subject.active_reference != reference:
        raise RetirementOperationConflict('retirement subject fence unavailable')
    return op


class TraceRetirementService:
    def __init__(self, *, client, project_name, project_fingerprint, redactor, ledger_root):
        self.client, self.project_name, self.fingerprint = client, project_name, project_fingerprint
        self.redactor, self.ledger = redactor, TraceAttemptLedger(ledger_root)
        self.root = ledger_root

    def run(self, session_factory, *, reference, barrier_token, job_data, library_data):
        if getattr(barrier_token, 'root', None) != self.root:
            raise RetirementOperationConflict('trace barrier root conflicts')
        digest = capture_trace_inventory(session_factory, reference=reference, barrier_token=barrier_token,
                                         ledger_root=self.root, job_data=job_data, library_data=library_data)
        with session_factory() as session:
            op = session.get(IdentityRetirementOperation, reference)
            scope = op.site, op.owner_user_id, op.identity_epoch
            inventory = session.get(RetirementTraceInventory, reference)
            snapshot = json.loads(inventory.snapshot_json)
            prior = session.get(RetirementTraceScopeReceipt, reference)
            if prior is not None:
                require_trace_scope_receipt(session, reference)
                if prior.project_fingerprint != self.fingerprint:
                    raise RetirementOperationConflict('trace provider binding conflicts')
                self.ledger.require_no_unknown(site=scope[0], owner=scope[1], epoch=scope[2])
                if list(self.ledger.list_subject(site=scope[0], owner=scope[1], epoch=scope[2])) != snapshot['attempts']:
                    raise RetirementOperationConflict('trace attempt inventory changed')
                return 'trace_cleanup_completed'
        self.ledger.require_no_unknown(site=scope[0], owner=scope[1], epoch=scope[2])
        project = self.client.read_project(project_name=self.project_name)
        project_id = UUID(str(project.id))
        with session_factory() as session:
            prior = session.get(RetirementTraceProviderInventory, reference)
            if prior:
                if (prior.snapshot_sha256 != digest or prior.project_id != str(project_id)
                        or prior.project_fingerprint != self.fingerprint
                        or sha256(prior.roots_json.encode()).hexdigest() != prior.roots_sha256):
                    raise RetirementOperationConflict('trace provider binding conflicts')
                roots = json.loads(prior.roots_json)
            else:
                roots = None
        if roots is None:
            roots = list(scan_trace_roots(self.client, project_id=project_id, snapshot=snapshot,
                owner=scope[1], site=scope[0], redactor=self.redactor, project_fingerprint=self.fingerprint))
            payload = _json(roots); roots_hash = sha256(payload.encode()).hexdigest()
            with session_factory.begin() as session:
                _locked(session, reference, scope)
                if session.get(RetirementTraceProviderInventory, reference, with_for_update=True) is not None:
                    raise RetirementOperationConflict('trace provider inventory changed')
                session.add(RetirementTraceProviderInventory(reference=reference, snapshot_sha256=digest,
                    project_id=str(project_id), project_fingerprint=self.fingerprint, roots_sha256=roots_hash, roots_json=payload))
        student = self.redactor.student_pseudonym(scope[1])
        processed = 0
        for root in roots:
            target = TraceRetirementTarget(reference, project_id, UUID(root['root_id']), UUID(root['job_id']), student)
            with session_factory() as session:
                prior = session.get(RetirementTraceReceipt, (reference, root['root_id']))
                if prior:
                    if (prior.snapshot_sha256 != digest or prior.project_fingerprint != self.fingerprint
                            or sha256(prior.plan_json.encode()).hexdigest() != prior.plan_sha256):
                        raise RetirementOperationConflict('trace plan binding conflicts')
                    if prior.phase == 'removed': continue
                    if prior.phase != 'prepared': raise RetirementOperationConflict('trace plan state invalid')
                    plan = json.loads(prior.plan_json)
                else: plan = None
            if plan is None:
                plan = capture_trace_plan(self.client, target, accepted_absent=root.get('accepted_marker', False))
                payload = _json(plan)
                with session_factory.begin() as session:
                    _locked(session, reference, scope)
                    session.add(RetirementTraceReceipt(reference=reference, root_id=root['root_id'],
                        project_fingerprint=self.fingerprint, snapshot_sha256=digest, phase='prepared',
                        plan_json=payload, plan_sha256=sha256(payload.encode()).hexdigest()))
            if processed >= 20:
                return 'trace_cleanup_pending'
            apply_trace_plan(self.client, target, plan)
            with session_factory.begin() as session:
                _locked(session, reference, scope)
                saved = session.get(RetirementTraceReceipt, (reference, root['root_id']), with_for_update=True)
                if saved is None or saved.plan_json != _json(plan) or saved.phase != 'prepared':
                    raise RetirementOperationConflict('trace plan changed')
                saved.phase = 'removed'
            processed += 1
        self.ledger.require_no_unknown(site=scope[0], owner=scope[1], epoch=scope[2])
        if list(self.ledger.list_subject(site=scope[0], owner=scope[1], epoch=scope[2])) != snapshot['attempts']:
            raise RetirementOperationConflict('trace attempt inventory changed')
        if scan_trace_roots(self.client, project_id=project_id, snapshot=snapshot, owner=scope[1], site=scope[0],
                redactor=self.redactor, project_fingerprint=self.fingerprint, require_markers=False):
            raise RetirementOperationConflict('trace scope remains visible')
        with session_factory.begin() as session:
            _locked(session, reference, scope)
            provider = session.get(RetirementTraceProviderInventory, reference, with_for_update=True)
            session.add(RetirementTraceScopeReceipt(reference=reference, snapshot_sha256=digest,
                project_fingerprint=self.fingerprint, roots_sha256=provider.roots_sha256))
            session.flush()
            require_trace_scope_receipt(session, reference)
        return 'trace_cleanup_completed'
