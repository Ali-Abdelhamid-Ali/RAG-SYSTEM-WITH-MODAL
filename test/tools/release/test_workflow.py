"""Release schema/policy and guarded optional registry transport."""
import copy
import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location('workflow_policy', ROOT / '.github/scripts/check_workflows.py')
POLICY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(POLICY)
REL = '.github/workflows/release.yml'


def workflow():
    return yaml.safe_load((ROOT / REL).read_text())


def test_release_workflow_schema_policy_and_action_pins():
    data = workflow()
    assert POLICY._on(data) == {'push': {'tags': ['v*']}}
    assert data['jobs']['release-image']['needs'] == ['app-package']
    assert data['jobs']['app-package']['strategy']['matrix']['python'] == ['3.12', '3.14']
    assert POLICY.check_policy(REL, data, '3.12') == []
    assert POLICY.collect_references({REL: data})[0] == []
    for job in data['jobs'].values():
        assert job['runs-on'] == 'ubuntu-latest' and job['timeout-minutes'] > 0
        for step in job['steps']:
            assert ('run' in step) != ('uses' in step)
            if 'uses' in step:
                assert POLICY.SHA_PIN.fullmatch(step['uses'])


@pytest.mark.parametrize('mutation', ['no-gate', 'other-workflow', 'pr', 'token', 'extra-command'])
def test_registry_transport_cannot_bypass_release_guard(mutation):
    data = copy.deepcopy(workflow())
    step = next(s for s in data['jobs']['release-image']['steps'] if 'tools/release/publish_images.py' in s.get('run', ''))
    rel = REL
    if mutation == 'no-gate':
        del step['if']
    elif mutation == 'other-workflow':
        rel = '.github/workflows/other.yml'
    elif mutation == 'pr':
        data[True] = {'pull_request': None}
    elif mutation == 'token':
        step['env']['RELEASE_PUSH_IMAGES'] = 'false'
    else:
        step['run'] += '\necho injected'
    assert any('registry transport requires' in error for error in POLICY.check_policy(rel, data, '3.12'))


def test_python_matrix_exception_is_limited_to_app_packaging():
    data = workflow()
    data['jobs']['app-package']['strategy']['matrix']['python'].append('3.13')
    assert any('python-version' in error for error in POLICY.check_policy(REL, data, '3.12'))
