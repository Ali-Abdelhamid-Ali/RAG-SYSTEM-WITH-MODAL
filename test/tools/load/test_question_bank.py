import pytest

from tools.load.burst import build_requests
from tools.load.question_bank.build import Deduper, build
from tools.load.question_bank.export_chunks import rows


def test_build_is_deterministic_and_diverse():
    chunks = [{'course': course, 'resource_id': str(i), 'resource_title': f'file {i}', 'page': i,
               'text': 'Optical refraction occurs when light enters a transparent medium. '
                       'The corneal surface changes light direction and forms an image on the retina.'}
              for i, course in enumerate(('geometrical-optics', 'microbiology', 'human-anatomy-and-physiology'))]
    result = build(chunks, 100, 12)
    assert result == build(chunks, 100, 12)
    dedupe = Deduper()
    assert all(dedupe.add(row['text']) for row in result)
    assert {row['language'] for row in result} == {'en', 'ar', 'sd', 'mixed'}
    assert len({row['kind'] for row in result}) == 7
    assert all(row['expected_pages'] == [int(row['expected_resource_id'])] for row in result)


def test_similarity_and_exhaustion():
    dedupe = Deduper()
    assert dedupe.add('Explain corneal light refraction clearly')
    assert not dedupe.add('Explain corneal light refraction clearly!')
    assert not dedupe.add('Explain corneal light refraction')
    bank = [{'text': 'first', 'course': 'microbiology'}, {'text': 'second', 'course': 'geometrical-optics'}]
    requests = build_requests(bank, count=2, courses=[])
    assert [item['body']['course'] for item in requests] == ['microbiology', 'geometrical-optics']
    with pytest.raises(ValueError, match='exhausted'):
        build_requests(bank, count=3, courses=[])


def test_export_rows():
    from types import SimpleNamespace
    resource = SimpleNamespace(course_ref='microbiology', id='r', title='title', lesson_ref='lesson-1')
    version = SimpleNamespace(id='v', extraction_manifest='{"chunks":[{"index":0,"page":2,"text":"abcdef"}]}')
    assert list(rows([(resource, version)], 3)) == [{'course': 'microbiology', 'resource_id': 'r',
        'resource_title': 'title', 'lesson': 'lesson-1', 'page': 2, 'chunk_id': 'v:0', 'text': 'abc'}]


def test_export_maps_hashed_course_refs_back_to_lms_names():
    from types import SimpleNamespace
    from tools.load.question_bank.export_chunks import course_refs
    names = course_refs()
    assert sorted(names.values()) == ['geometrical-optics', 'human-anatomy-and-physiology', 'microbiology']
    assert all(ref.startswith('lms-course/') and len(ref) == len('lms-course/') + 64 for ref in names)
    ref = next(ref for ref, name in names.items() if name == 'microbiology')
    resource = SimpleNamespace(course_ref=ref, id='r', title='t', lesson_ref=None)
    version = SimpleNamespace(id='v', extraction_manifest='{"chunks":[{"index":0,"text":"x"}]}')
    assert next(rows([(resource, version)], 5, names))['course'] == 'microbiology'


def test_harness_cases_are_streamed_and_included(tmp_path):
    import json
    from tools.load.question_bank.build import harness_cases
    path = tmp_path / 'cases.json'
    path.write_text('{\n "cases": [\n  {\n   "question": "What is refraction?",\n'
                    '   "material": {"course_id": "geometrical-optics"}\n  }\n ]\n}\n')
    cases = list(harness_cases(path))
    assert len(cases) == 1
    row = {'course': 'geometrical-optics', 'resource_id': 'r', 'resource_title': 'optics',
           'page': 1, 'text': 'optical refraction light medium'}
    assert build([row], 1, cases=cases)[0]['text'] == 'What is refraction?'
    assert json.loads(path.read_text())['cases'][0]['question'] == cases[0]['question']


def test_typos_are_seeded_and_configurable():
    chunk = {'course': 'microbiology', 'resource_id': 'r', 'resource_title': 'r', 'page': 1,
             'text': 'Bacterial infection causes immune response and microbial resistance to antibiotic treatment.'}
    clean = build([chunk], 80, seed=3, typo_rate=0)
    changed = build([chunk], 80, seed=3, typo_rate=1)
    assert changed == build([chunk], 80, seed=3, typo_rate=1)
    assert clean != changed
    assert any('اشرحح' in r['text'] or 'Explan ' in r['text'] or 'كييف' in r['text'] for r in changed)
    with pytest.raises(ValueError):
        build([chunk], 1, typo_rate=1.1)


def test_parallel_scenarios_use_disjoint_bank_indices():
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    script = r'''
const fs=require('fs'),vm=require('vm');
let source=fs.readFileSync(process.argv[1],'utf8').replace(/^import .*;\n/gm,'').replace(/export /g,'');
source += `\nconst all=[]; for(const scenario of ['first','second']) for(const channel of ['mobile','raven']) for(let i=0;i<5;i++) all.push(bankIndex(scenario,i,channel,['first','second']));
if(new Set(all).size!==20)throw Error('overlap');
try { bankIndex('first',5,'mobile',['first','second']); throw Error('exhaustion missing'); } catch(e) { if(!String(e).includes('exhausted'))throw e; }
try { bankIndex('first',0,'mobile',['first','second','missing']); throw Error('missing offset'); } catch(e) { if(!String(e).includes('OFFSETS'))throw e; }`;
const lines=Array.from({length:20},(_,i)=>JSON.stringify({text:'q'+i,course:'c'})).join('\n');
vm.runInNewContext(source,{__ENV:{QUESTIONS_FILE:'/bank',QUESTIONS_OFFSET_RAVEN:'5',QUESTIONS_SCENARIO_OFFSETS:'{"first":0,"second":10}'},open:()=>lines,SharedArray:class {constructor(n,f){return f();}},exec:{}});
'''
    path = Path(__file__).resolve().parents[3] / 'tools/load/k6/lib/data.js'
    result = subprocess.run(['node', '-e', script, str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
