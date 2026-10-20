"""The embedded distribution is the exact reviewed external bridge, never a stale fork."""
import hashlib,json,stat
from pathlib import Path
import pytest
ROOT=Path(__file__).resolve().parents[3]
BRIDGE=ROOT/'bridge'
COMMIT='ebf7743433879729b48bc9ac3fd6cdb69f5aa6d9'
def verify(root,manifest):
 assert manifest['state']=='CANONICAL_RELEASE_SOURCE'
 assert manifest['release']=='mvp-0.0.2'
 assert manifest['source_base_commit']=='8233050318421bc4bc9168ee191cbde6465075f1'
 assert manifest['original_import']['state']=='REVIEWED_WORKTREE_SNAPSHOT'
 assert manifest['original_import']['upstream_base']==COMMIT
 assert manifest['upstream_base']==COMMIT
 assert manifest['published_commit'] is None
 assert manifest['canonical_source']=='Big repository bridge/'
 entries=manifest['entries'];assert entries
 expected={e['path']for e in entries}
 actual={x.relative_to(root).as_posix()for x in root.rglob('*')if (x.is_file()or x.is_symlink())and not any(part in {'__pycache__','.pytest_cache'}or part.endswith('.egg-info')for part in x.relative_to(root).parts)}
 assert actual==expected, sorted(actual^expected)
 assert len({e['path']for e in entries})==len(entries)
 for entry in entries:
  relative=Path(entry['path']);assert not relative.is_absolute()and '..'not in relative.parts
  path=root/relative
  assert not path.is_symlink()and path.is_file(),entry['path']
  raw=path.read_bytes()
  assert len(raw)==entry['bytes']and hashlib.sha256(raw).hexdigest()==entry['sha256'],entry['path']
  assert oct(stat.S_IMODE(path.stat().st_mode))==entry['mode'],entry['path']
 return entries

def test_embedded_bridge_is_pinned_exact_external_source():
 manifest=json.loads((ROOT/'BRIDGE_SOURCE_PROVENANCE.json').read_text())
 entries=verify(BRIDGE,manifest)
 assert 'raven_chat_bridge/native_feedback.py'in {e['path']for e in entries}
 assert 'raven_chat_bridge/public/js/library_panel.css'in {e['path']for e in entries}
 assert 'tests/test_native_feedback.py'in {e['path']for e in entries}

def test_parity_rejects_runtime_drift(tmp_path):
 manifest=json.loads((ROOT/'BRIDGE_SOURCE_PROVENANCE.json').read_text())
 import shutil
 shutil.copytree(BRIDGE,tmp_path/'bridge')
 target=tmp_path/'bridge/raven_chat_bridge/hooks.py';target.write_bytes(target.read_bytes()+b'\n# drift\n')
 with pytest.raises(AssertionError):verify(tmp_path/'bridge',manifest)

def test_root_and_nested_packaging_require_same_new_sdk_and_css():
 manifest=json.loads((ROOT/'BRIDGE_SOURCE_PROVENANCE.json').read_text())
 sdk=next(e for e in manifest['entries']if e['path']=='vendor/raven_service_auth-0.1.2-py3-none-any.whl')
 assert hashlib.sha256((ROOT/sdk['path']).read_bytes()).hexdigest()==sdk['sha256']=='0f39184cfbeee3c60f23083c7327221f2a44841690a15ec1a695352ad65e72d9'
 for path in (ROOT/'pyproject.toml',BRIDGE/'pyproject.toml'):
  text=path.read_text();assert 'raven_service_auth-0.1.2-py3-none-any.whl#sha256='+sdk['sha256']in text
  assert 'raven_service_auth-0.1.1-py3-none-any.whl#sha256='not in text
 assert 'raven_chat_bridge/public/js/library_panel.css'in (ROOT/'MANIFEST.in').read_text()
 assert 'raven_chat_bridge/public/js/library_panel.css'in (BRIDGE/'MANIFEST.in').read_text()

def test_initial_bridge_refresh_precedes_dependency_install_and_has_all_runtime_assets():
 text=(ROOT/'infrastructure/raven_isolated/bootstrap.sh').read_text()
 assert text.index('bridge_python_files=(')<text.index('pip" install --editable apps/raven_chat_bridge')
 assets=text.split('bridge_runtime_assets=(',1)[1].split(')',1)[0].split()
 expected={e['path']for e in json.loads((ROOT/'BRIDGE_SOURCE_PROVENANCE.json').read_text())['entries']if e['path'].startswith('raven_chat_bridge/')and not e['path'].endswith('.py')}
 assert set(assets)==expected|{'pyproject.toml','MANIFEST.in','vendor/raven_service_auth-0.1.2-py3-none-any.whl'}


def test_parity_rejects_extra_runtime_module(tmp_path):
 manifest=json.loads((ROOT/'BRIDGE_SOURCE_PROVENANCE.json').read_text())
 import shutil
 shutil.copytree(BRIDGE,tmp_path/'bridge')
 (tmp_path/'bridge/raven_chat_bridge/unreviewed_extra.py').write_text('unexpected=True\n')
 with pytest.raises(AssertionError):verify(tmp_path/'bridge',manifest)


def dependency_code():
 text=(ROOT/'infrastructure/raven_isolated/bootstrap.sh').read_text()
 return text.split("<<'PY_BRIDGE_DEPENDENCIES'\n",1)[1].split('\nPY_BRIDGE_DEPENDENCIES',1)[0]

def test_existing_marker_dependency_gate_accepts_current_and_refuses_missing_or_old(monkeypatch):
 import importlib.metadata,sys
 monkeypatch.setattr(sys,'argv',['dependency-gate',str(BRIDGE/'pyproject.toml')])
 versions={'raven-service-auth':'0.1.2','websockets':'15.0.1','http-message-signatures':'2.0.1','requests':'2.32.0','redis':'7.1.0','typing_extensions':'4.16.0','openai':'3.34.0','starlette':'1.8.0'}
 monkeypatch.setattr(importlib.metadata,'version',lambda name:versions[name])
 exec(compile(dependency_code(),'<actual-bootstrap-dependency-gate>','exec'),{})
 versions['typing_extensions']='4.15.0'
 with pytest.raises(SystemExit,match='version constraint'):
  exec(compile(dependency_code(),'<actual-bootstrap-dependency-gate>','exec'),{})
 def missing(name):
  if name=='typing_extensions':raise importlib.metadata.PackageNotFoundError(name)
  return versions[name]
 monkeypatch.setattr(importlib.metadata,'version',missing)
 with pytest.raises(SystemExit,match='missing distribution'):
  exec(compile(dependency_code(),'<actual-bootstrap-dependency-gate>','exec'),{})


@pytest.mark.parametrize('state',['REVIEWED_WORKTREE_SNAPSHOT','EXACT_PUBLISHED_BRIDGE_SOURCE_MIRROR','UNVERIFIED',''])
def test_parity_rejects_wrong_state_before_file_verification(state):
 manifest=json.loads((ROOT/'BRIDGE_SOURCE_PROVENANCE.json').read_text())
 manifest['state']=state
 with pytest.raises(AssertionError):verify(BRIDGE,manifest)


def test_canonical_single_source_alias_and_no_submodule():
 import os,subprocess
 assert BRIDGE.is_dir() and not BRIDGE.is_symlink()
 alias=ROOT/'infrastructure/frappe_raven_chat_bridge'
 assert alias.is_symlink() and os.readlink(alias)=='../bridge'
 assert alias.resolve()==BRIDGE.resolve()
 assert not (BRIDGE/'.git').exists()
 modules=ROOT/'.gitmodules'
 if modules.exists():
  import configparser
  config=configparser.ConfigParser(); config.read(modules)
  assert not any(config.get(section,'path',fallback='').strip('/') in {'bridge','infrastructure/frappe_raven_chat_bridge','raven_chat_bridge'} for section in config.sections())
 manifest=json.loads((ROOT/'BRIDGE_SOURCE_PROVENANCE.json').read_text())
 assert manifest['archived_legacy_tracked_files']==117
 assert 'canonical' in (ROOT/'BRIDGE_CANONICAL.md').read_text()
 assert '../../bridge:/workspace/raven-chat-bridge:ro' in (ROOT/'infrastructure/raven_isolated/compose.yml').read_text()
