"""The root Press distribution must not discover mirror tests/vendor/deploy as packages."""
from pathlib import Path
import tomllib
from setuptools import find_namespace_packages
ROOT=Path(__file__).resolve().parents[3]
def test_real_setuptools_discovery_has_only_bridge_top_level():
 config=tomllib.loads((ROOT/'pyproject.toml').read_text())['tool']['setuptools']['packages']['find']
 assert config['include']==['raven_chat_bridge','raven_chat_bridge.*']
 assert config['where']==['bridge']
 assert tomllib.loads((ROOT/'pyproject.toml').read_text())['tool']['setuptools']['package-dir']=={'':'bridge'}
 where=ROOT/config['where'][0]
 packages=find_namespace_packages(where=str(where),include=config['include'])
 assert packages and 'raven_chat_bridge'in packages and 'raven_chat_bridge.raven_chat_bridge'in packages
 assert {p.split('.')[0]for p in packages}=={'raven_chat_bridge'}
 assert not any(p.split('.')[0]in {'tests','vendor','deploy'}for p in packages)
 # This full mirror actually has the dangerous extra namespaces: anti-vacuity.
 unrestricted=find_namespace_packages(where=str(where))
 assert {'tests','vendor','deploy'}<={p.split('.')[0]for p in unrestricted}


def test_native_policy_root_alias_and_distribution_source_are_canonical():
 import subprocess
 import sys
 from setuptools import Distribution
 from setuptools.command.build_py import build_py
 alias=ROOT/'raven_chat_bridge/lms_policy.py'
 source=ROOT/'bridge/raven_chat_bridge/lms_policy.py'
 assert alias.is_symlink() and alias.resolve()==source.resolve()
 # Inspect setuptools' module discovery only: no build or installation.
 distribution=Distribution({'packages':['raven_chat_bridge'],'package_dir':{'':'bridge'}})
 distribution.script_name='setup.py'
 modules=build_py(distribution).find_package_modules('raven_chat_bridge',str(source.parent))
 assert ('raven_chat_bridge','lms_policy',str(source)) in modules
 # A fresh root-path import avoids bridge-test sys.path masking the alias.
 code='import sys,types,pathlib; sys.modules["frappe"]=types.ModuleType("frappe"); import raven_chat_bridge.lms_policy as p; print(pathlib.Path(p.__file__).resolve())'
 result=subprocess.run([sys.executable,'-c',code],cwd=ROOT,capture_output=True,text=True,check=True)
 assert result.stdout.strip()==str(source.resolve())
