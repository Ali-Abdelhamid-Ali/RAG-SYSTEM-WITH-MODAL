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
