from pathlib import Path
import yaml
ROOT=Path(__file__).resolve().parents[3]

def test_legacy_retirement_opt_in_is_confined_to_explicit_fresh_owned_migration():
    spec=yaml.safe_load((ROOT/'infrastructure/fastapi_modal_local/compose.runtime.yml').read_text())
    migrate=spec['services']['migrate']
    assert migrate['environment']['RAG_RUN_MODE']=='api'
    assert migrate['environment']['RAVEN_LEGACY_PROJECTION_RETIRE']=='1'
    assert migrate['command']==['alembic','upgrade','head']
    assert migrate['profiles']==['prepare']
    for name,service in spec['services'].items():
        if name!='migrate':assert 'RAVEN_LEGACY_PROJECTION_RETIRE' not in service.get('environment',{})
    assert 'RAVEN_LEGACY_PROJECTION_RETIRE' not in spec['x-runtime']['environment']
