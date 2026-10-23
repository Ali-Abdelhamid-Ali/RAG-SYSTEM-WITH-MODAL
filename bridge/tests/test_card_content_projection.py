# ruff: noqa: F811 -- imported pytest fixture
"""Raven's searchable content follows the same reference as its rendered text."""
import copy
import importlib
import json

import pytest

from bridge.tests.test_card_creation_metadata import cards, evidence
from bridge.tests.test_general_status import general_result
from bridge.tests.test_v2_runtime import question_outbox, sealed
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site


def assert_reference(site, status, state):
    assert len(cards(site)) == 1
    card = cards(site)[0]
    assert card['text'] == card['content']
    reference = json.loads(card['content'])
    assert reference['status'] == state
    assert reference['type'] in ('assistant_question_reference', 'assistant_answer_reference')
    assert not any(value in card['content'] for value in (
        'ANSWER CANARY', 'TEST general answer', 'question a', A, B,
    ))
    assert status.verify_creation_metadata(card)['text_digest'] == status._digest(card['content'])
    return card, reference


@pytest.mark.parametrize('state', ['received', 'searching', 'warming', 'generating', 'deferred', 'refused'])
@pytest.mark.parametrize('answer_mode', ['grounded', 'general'])
def test_first_projection_and_republish_keep_both_reference_fields(site, state, answer_mode):
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    control = importlib.import_module('raven_chat_bridge.control')
    binding = control.binding_for(question_outbox(site))
    status.publish(binding, A, state, answer_mode=answer_mode, backend_sequence=1)
    card, reference = assert_reference(site, status, state)
    assert reference['type'] == 'assistant_question_reference'
    assert reference['answer_id'] is None
    if answer_mode == 'general':
        assert reference['warning'] == 'إجابة عامة غير مستندة إلى مواد الجامعة'
    before = copy.deepcopy((card, evidence(site), site.realtime))
    status.publish(binding, A, state, answer_mode=answer_mode, backend_sequence=2)
    assert (cards(site)[0], evidence(site), site.realtime) == before


@pytest.mark.parametrize('answer_mode', ['grounded', 'general'])
def test_status_transitions_and_delivery_update_both_fields_once(site, tmp_path, monkeypatch, answer_mode):
    if answer_mode == 'general':
        vault, _, result, job = general_result(site, tmp_path)
    else:
        vault, _, _, _, result, job = sealed(site, tmp_path)
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    writes = []
    original = site.f.db.set_value

    def set_value(doctype, name, values, **kwargs):
        if doctype == 'Raven Message':
            # A single native DB update must carry both fields and the signed
            # metadata. Separate writes can expose the stale received content.
            assert values['text'] == values['content']
            assert 'assistant_creation_metadata' in values
            assert site.storage.TRUSTED.get()
            writes.append(copy.deepcopy(values))
        return original(doctype, name, values, **kwargs)

    monkeypatch.setattr(site.f.db, 'set_value', set_value)
    for sequence, state in enumerate(('received', 'searching', 'warming', 'generating', 'deferred', 'generating'), 1):
        status.publish(result.binding, A, state, backend_sequence=sequence, answer_mode=answer_mode)
        assert_reference(site, status, state)
    card_id = cards(site)[0]['name']
    assert vault.store_result(result, job) == 'stored'
    card, reference = assert_reference(site, status, 'ready')
    assert card['name'] == card_id == site.storage.identity('card', result.binding.job_id, result.binding.source_revision)
    assert reference['job_id'] == result.binding.job_id
    assert reference.get('answer_id') == next(iter(site.rows[site.storage.VAULT]))
    if answer_mode == 'grounded':
        assert set(reference) == {'type', 'answer_id', 'job_id', 'status'}
        assert reference['type'] == 'assistant_answer_reference'
    else:
        assert reference['answer_mode'] == 'general' and reference['warning']
    assert len(writes) == 6
    assert [event[1]['status'] for event in site.realtime] == [
        'received', 'searching', 'warming', 'generating', 'deferred', 'generating', 'ready',
    ]
    before = copy.deepcopy((site.rows, site.realtime, writes))
    # Lost delivery receipt and reordered backend events cannot duplicate or
    # regress the ready projection or emit another Raven/status event.
    vault.store_result(result, job)
    status.publish(result.binding, A, 'ready', vault_id=reference['answer_id'], answer_mode=answer_mode)
    status.publish(result.binding, A, 'received', backend_sequence=99)
    assert (site.rows, site.realtime, writes) == before


def test_unavailable_then_refusal_projects_without_rewriting_legacy_cards(site):
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    control = importlib.import_module('raven_chat_bridge.control')
    site.put('Raven Message', 'legacy', channel_id='dm-a', is_bot_message=1, bot='service-user',
             text='المساعد غير متاح حاليًا.', content='historical native content')
    legacy = copy.deepcopy(site.rows['Raven Message']['legacy'])
    binding = control.binding_for(question_outbox(site))
    for state in ('received', 'deferred', 'refused'):
        status.publish(binding, A, state)
        current = site.rows['Raven Message'][site.storage.identity('card', binding.job_id, binding.source_revision)]
        assert current['text'] == current['content']
        assert json.loads(current['content'])['status'] == state
        assert json.loads(current['content'])['answer_id'] is None
        assert site.rows['Raven Message']['legacy'] == legacy
    before = copy.deepcopy((site.rows, site.realtime))
    status.publish(binding, A, 'refused')
    status.publish(binding, A, 'searching', backend_sequence=99)
    assert (site.rows, site.realtime) == before


def test_rollback_restores_both_fields_with_status_and_creation_evidence(site):
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    control = importlib.import_module('raven_chat_bridge.control')
    binding = control.binding_for(question_outbox(site))
    status.publish(binding, A, 'received')
    site.f.db.commit()
    before = copy.deepcopy(site.rows)
    status.publish(binding, A, 'searching')
    assert_reference(site, status, 'searching')
    site.f.db.rollback()
    assert site.rows == before
    assert_reference(site, status, 'received')
