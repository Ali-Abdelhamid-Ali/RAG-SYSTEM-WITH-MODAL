"""Pure synthetic wire proof. No native ACL, GPU, billing or runtime acceptance."""
from copy import deepcopy
import hashlib

import pytest
from pydantic import ValidationError
from contracts.assistant_v21 import models as m, rules as r
from contracts.assistant_v21.goldens.build_vectors import vectors
from .fixtures import academic, D, E, F, NOW, W

VECTORS = vectors()


def raw(cls):
    return deepcopy(next(v['value'] for v in VECTORS if m.SCHEMA_MODELS[v['schema']] is cls))


def typed(cls):
    return cls.model_validate(raw(cls))


@pytest.mark.parametrize('code', ['revoked', 'not-authorized', 'conflict'])
def test_rejected_native_ack_cannot_authorize_ready_or_reuse(code):
    ack = m.PrivateOwnershipAck.model_validate(raw(m.PrivateOwnershipAck) | {'accepted': False, 'code': code})
    receipt = typed(m.PrivateStorageReceipt)
    with pytest.raises(r.Refusal, match='ownership-not-accepted'):
        r.validate_ownership_ack(ack, receipt)
    with pytest.raises(r.Refusal):
        r.validate_private_ready(typed(m.PrivateReady), ack=ack, storage_receipt=receipt)
    with pytest.raises(r.Refusal):
        r.validate_private_reuse(typed(m.PrivateReuseAuthority), typed(m.PrivateReady), ack=ack,
            storage_receipt=receipt, now_ms=NOW, current_epoch=1, family_revoked=False)


def test_ready_requires_exact_accepted_storage_ack():
    r.validate_private_ready(typed(m.PrivateReady), ack=typed(m.PrivateOwnershipAck), storage_receipt=typed(m.PrivateStorageReceipt))
    for field, value in [('storage_receipt_id', 'different'), ('original_sha256', E), ('byte_length', 10)]:
        receipt = m.PrivateStorageReceipt.model_validate(raw(m.PrivateStorageReceipt) | {field: value})
        with pytest.raises(r.Refusal):
            r.validate_private_ready(typed(m.PrivateReady), ack=typed(m.PrivateOwnershipAck), storage_receipt=receipt)


def lesson():
    text = 'Public lesson \u0646\u0635'
    data = text.encode()
    resource = academic() | {'source_kind': 'native-lesson-text', 'native_file_id': None, 'page_count': None,
        'public_field': 'body', 'canonicalizer_digest': D, 'text_codepoint_count': len(text),
        'media_type': 'text/plain; charset=utf-8', 'byte_length': len(data), 'original_sha256': hashlib.sha256(data).hexdigest()}
    return resource, data


def test_public_lesson_has_text_provenance_without_fake_file_or_page():
    resource, data = lesson()
    source = m.AcademicResource.model_validate(resource)
    r.validate_academic_original(source, data)
    citation = raw(m.SourceCitation)
    citation.update(resource=resource, span={'kind': 'lesson-span', 'unit': 'unicode-codepoint',
        'text_start': 0, 'text_end': source.text_codepoint_count, 'section_id': None,
        'canonical_text_sha256': source.original_sha256, 'canonicalizer_digest': D})
    citation['taxonomy']['file_display_name'] = None
    m.SourceCitation.model_validate(citation)
    catalog = raw(m.AcademicCatalog) | {'resource': resource, 'taxonomy': citation['taxonomy'],
        'original_authority': 'native-lms-public-lesson-body'}
    m.AcademicCatalog.model_validate(catalog)
    for mutation in [{'native_file_id': 'fake'}, {'page_count': 1}, {'public_field': 'instructor_content'},
                     {'public_field': 'instructor_notes'}, {'source_kind': 'native-pdf'}, {'semester_id': 'invented'}]:
        with pytest.raises(ValidationError):
            m.AcademicResource.model_validate(resource | mutation)
    with pytest.raises(ValidationError):
        m.SourceCitation.model_validate(citation | {'span': raw(m.TextSpan)})
    with pytest.raises(ValidationError):
        m.SourceCitation.model_validate(citation | {'taxonomy': citation['taxonomy'] | {'file_display_name': 'fake.pdf'}})
    with pytest.raises(r.Refusal):
        r.validate_academic_original(source, data + b'x')


def chain(kind='history', *, first_job=None):
    """Leaf B -> A -> C; every new digest is recomputed from actual prior nodes."""
    seed = raw(m.HistoryItem)
    nodes = []
    for number in range(3):
        prompt = deepcopy(seed['original_manifest'])
        job = first_job if number == 0 and first_job else f'90000000-0000-4000-8000-{number + 1:012d}'
        prompt['binding'].update(job_id=job, source_id=f'prior-question-{number}')
        links = []
        if nodes:
            parent = nodes[-1]
            ref = parent['items'][0]
            dep = {'dependency_id': f'prior-{number}', 'kind': kind, 'digest': ref['content_sha256'],
                'version': ref['native_revision'], 'resource': None, 'span': None,
                'origin_binding': parent['manifest']['binding'], 'ancestor_manifest_digest': ref['manifest_digest'],
                'provenance_ref': ref['item_id'], 'derived_from': ['synthetic-chunk']}
            if kind != 'history':
                link = {'receipt_id': f'derivation-{number}', 'kind': kind, 'content_sha256': D, 'generation': 1,
                    'forget_revision': 1, 'parents': [ref], 'ancestry_digest': r.digest([ref])}
                links.append(link)
                dep.update(digest=D, version=1, provenance_ref=link['receipt_id'], ancestor_manifest_digest=link['ancestry_digest'])
            prompt['dependencies'].append(dep)
        manifest = m.PromptManifest.model_validate(prompt)
        reference = {'item_id': f'prior-item-{number}', 'manifest_digest': r.wire_digest(manifest),
            'native_message_id': prompt['binding']['source_id'], 'native_revision': 1, 'kind': 'question',
            'result_id': None, 'result_version': None, 'content_sha256': prompt['dependencies'][0]['digest'], 'created_at_ms': NOW - 1}
        nodes.append({'manifest': prompt, 'items': [reference], 'derivations': links})
    proof = m.AncestryProof.model_validate({'root_manifest_digest': nodes[-1]['items'][0]['manifest_digest'], 'nodes': nodes})
    item = seed | {'proof': proof.model_dump(mode='json'), 'item_id': reference['item_id'],
        'native_message_id': reference['native_message_id'], 'original_manifest': prompt,
        'source_bindings': [b.model_dump(mode='json') for b in proof.bindings()],
        'source_closure': [x.model_dump(mode='json') for x in proof.resources()]}
    return m.HistoryItem.model_validate(item)


@pytest.mark.parametrize('kind', ['history', 'summary', 'memory'])
def test_derived_ancestry_multigeneration_and_recomputed_cycle(kind):
    item = chain(kind)
    trusted = {r.wire_digest(n.manifest): n for n in item.proof.nodes}
    r.validate_ancestry_item(item, current_binding=typed(m.Binding), trusted_nodes=trusted)
    with pytest.raises(r.Refusal, match='unverified'):
        r.validate_ancestry_item(item, current_binding=typed(m.Binding), trusted_nodes=None)
    omitted = item.model_dump(mode='json')
    omitted['source_bindings'] = omitted['source_bindings'][1:]
    with pytest.raises(ValidationError):
        m.HistoryItem.model_validate(omitted)
    missing = item.proof.model_dump(mode='json')
    missing['nodes'] = missing['nodes'][1:]
    with pytest.raises(ValidationError):
        m.AncestryProof.model_validate(missing)
    # Valid prior DAG but current J appears transitively: J -> A -> C -> J.
    cycle = chain(kind, first_job=W)
    authoritative = {r.wire_digest(n.manifest): n for n in cycle.proof.nodes}
    with pytest.raises(r.Refusal, match='current-job-cycle'):
        r.validate_ancestry_item(cycle, current_binding=typed(m.Binding), trusted_nodes=authoritative)
