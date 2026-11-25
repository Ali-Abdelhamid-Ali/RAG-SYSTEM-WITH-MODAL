"""Only the independently pinned public YAML identifiers are exempted."""
from pathlib import Path
import re
import tomllib
import pytest
ROOT=Path(__file__).resolve().parents[2]
CONFIG=tomllib.loads((ROOT/'.github/gitleaks.toml').read_text())
ALLOW=CONFIG['allowlists'][0]
PATTERNS=[p for p in ALLOW['regexes'] if p.startswith('^RAVEN_LIBRARY_SEMANTIC_TOKENIZER_')]
PUBLIC_COMMIT='5617a9f61b028005a4858fdac845db406aefb181'
PUBLIC_DIGEST='21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08'
PREFIX='RAVEN_LIBRARY_'+'SEMANTIC_TOKENIZER_'
PINS={PREFIX+'REVISION':PUBLIC_COMMIT,PREFIX+'SHA256':PUBLIC_DIGEST}
def allowed(text):return any(re.fullmatch(p,text)for p in PATTERNS)
def test_exact_rule_and_whole_match_only():
 assert CONFIG['extend']['useDefault']is True
 assert ALLOW['targetRules']==['generic-api-key']and ALLOW['regexTarget']=='match'
 assert 'paths'not in ALLOW and len(PATTERNS)==2
@pytest.mark.parametrize('key,value',PINS.items())
def test_measured_public_pin_allowed(key,value):
 assert allowed(key+': '+value)
 assert allowed(key+':'+value)
@pytest.mark.parametrize('key,value',PINS.items())
def test_changed_value_or_identifier_or_extra_text_still_scanned(key,value):
 for text in (key+': '+'0'*len(value),'PRIVATE_API_KEY: '+value,'PREFIX_'+key+': '+value,key+': '+value+'extra',key+': '+value+'; private_key=x',key+': '+value+'\nPRIVATE_API_KEY: fake'):
  assert not allowed(text)

@pytest.mark.parametrize(('match', 'changed'), [
 ('tokens, ``finish_reason=stop`', 'tokens, ``' + 'finish_reason=other`'),
 ('20261109_private_content_key": "20261109_lease_holder"', '20261109_private_content_key": "' + '20261109_other"'),
 ('TOKEN = "tok_0123456789abcdef_SECRET"', 'TOKEN = "' + 'tok_changed"'),
 ('idempotency_key="raven-0123456789"', 'idempotency_key="' + 'raven-changed"'),
 ('idempotency_key="raven-0123456789"', 'idempotency_key="' + 'raven-changed"'),
 ('idempotency_key="raven-0123456789"', 'idempotency_key="' + 'raven-changed"'),
 ('idempotency_key="raven-0123456789"', 'idempotency_key="' + 'raven-changed"'),
 ('api_secret="assistantsecret-0123456789"', 'api_secret="' + 'changed"'),
])
def test_reviewed_findings_match_exactly(match, changed):
 patterns = ALLOW['regexes']
 assert any(re.fullmatch(pattern, match) for pattern in patterns)
 assert not any(re.fullmatch(pattern, changed) for pattern in patterns)
 assert not any(re.fullmatch(pattern, match + 'extra') for pattern in patterns)
