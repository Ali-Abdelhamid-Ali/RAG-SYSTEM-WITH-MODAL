"""Profile-aware census counterexamples; does not activate Full native surfaces."""
import copy
from pathlib import Path

import pytest

from bridge.tests import full_profile_surface as census


def current_exposures():
    metadata=census.contract()
    return ([{'source':'bridge/'+row['source'],'method':'RPC','route':row['endpoint']} for row in metadata['endpoints']]
        +[{'source':'bridge/raven_chat_bridge/hooks.py','method':'RPC-ALIAS','route':row['route']} for row in metadata['native_aliases']])


def test_exact_profiles_signatures_aliases_and_a0_dispositions_remain_distinct():
    census.assert_runtime_surface()
    census.assert_classified(current_exposures())
    assert census.A0_NAMES.isdisjoint(census.FULL_NAMES)
    assert len(census.A0_NAMES)==len(census.FULL_NAMES)==7
    assert len(census.C3B_NAMES)==49 and len(census.AUTH_NAMES)==3 and len(census.ACADEMIC_NAMES)==3 and len(census.ADAPTER_NAMES)==7
    groups=[census.A0_NAMES,census.FULL_NAMES,census.C3B_NAMES,census.AUTH_NAMES,census.ACADEMIC_NAMES,census.ADAPTER_NAMES]
    assert all(left.isdisjoint(right) for index,left in enumerate(groups) for right in groups[index+1:])


def test_new_unclassified_rpc_is_not_a_full_prefix_exception():
    extra={'source':'bridge/raven_chat_bridge/personal_entry.py','method':'RPC','route':'raven_chat_bridge.personal_entry.unreviewed'}
    with pytest.raises(AssertionError):census.assert_classified(current_exposures()+[extra])


def test_unknown_rpc_cannot_be_laundered_into_the_metadata_registry():
    metadata=copy.deepcopy(census.contract())
    row=next(row for row in metadata['endpoints'] if row['profile']==census.FULL)
    row['endpoint']='raven_chat_bridge.personal_entry.unreviewed'
    with pytest.raises(AssertionError):census.validate_profiles(metadata)


@pytest.mark.parametrize('change',['target','unknown','duplicate','profile'])
def test_native_alias_registry_is_exact_not_a_prefix_allowlist(change):
    metadata=copy.deepcopy(census.contract());row=metadata['native_aliases'][0]
    if change=='target':row['target']='raven_chat_bridge.personal_entry.open_assistant'
    if change=='unknown':row['route']='raven.api.raven_channel.unreviewed'
    if change=='duplicate':metadata['native_aliases'][1]=dict(row)
    if change=='profile':row['profile']=census.A0
    with pytest.raises(AssertionError):census.validate_profiles(metadata)


@pytest.mark.parametrize('method',['RPC','RPC-ALIAS'])
def test_resurrected_legacy_surface_is_rejected(method):
    row=next(row for row in census.retired() if row['method']==method and row['status']=='removed'
             and row['route'] not in census.ALIASES)
    with pytest.raises(AssertionError):
        census.assert_classified(current_exposures()+[{key:row[key] for key in ('source','method','route')}])


def test_changed_signature_or_guest_policy_fails_ast_comparison():
    metadata=copy.deepcopy(census.contract())
    metadata['endpoints'][-1]['input_signature']='arbitrary=None'
    with pytest.raises(AssertionError):census.assert_runtime_surface(metadata)
    metadata=copy.deepcopy(census.contract());metadata['endpoints'][-1]['allow_guest']=True
    with pytest.raises(AssertionError):census.assert_runtime_surface(metadata)


def test_a0_kept_routes_cannot_be_reassigned_to_full():
    metadata=copy.deepcopy(census.contract())
    metadata['endpoints'][0]['profile']=census.FULL
    with pytest.raises(AssertionError):census.validate_profiles(metadata)


def test_declared_full_alias_missing_from_actual_hooks_is_not_ignored():
    found=current_exposures()
    found=[row for row in found if row['route']!=next(iter(census.ALIASES))]
    with pytest.raises(AssertionError):census.assert_classified(found)


def test_root_compatibility_modules_are_relative_links_to_canonical_source():
    root=census.BASE.parent
    if (root/'bridge').is_dir() and (root/'raven_chat_bridge').is_dir():
        for name in ('personal_ownership','personal_conversations','personal_lifecycle','personal_visibility',
                     'personal_factories','personal_entry','personal_native_adapters','private_doctypes',
                     'personal_subjects','personal_messages','personal_queries','personal_search','personal_files',
                     'personal_file_api','personal_generic','personal_realtime',
                     'full_browser','full_sessions','full_control','v21_models','v21_rules','full_sources','full_academic','full_file_transport','full_academic_outbox'):
            path=root/'raven_chat_bridge'/(name+'.py')
            assert path.is_symlink()
            assert path.readlink()==Path('../bridge/raven_chat_bridge')/(name+'.py')
            assert path.resolve()==(census.SOURCE/(name+'.py')).resolve()
    else:
        # Exported app has physical canonical files and no legacy monorepo layer.
        assert census.SOURCE.is_dir() and (census.SOURCE/'hooks.py').is_file()
