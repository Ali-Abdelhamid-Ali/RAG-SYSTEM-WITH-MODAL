import os
from pathlib import Path
import shutil
import subprocess
import pytest

ROOT = Path(__file__).resolve().parents[4]
SUITE = ROOT / 'tools/load/k6'

def test_runner_rejects_remote():
    env = {**os.environ, 'BASE_URL': 'http://example.com', 'TOKENS_FILE': '/missing'}
    env.pop('RAG_K6_ALLOW_REMOTE', None)
    result = subprocess.run(['bash', str(SUITE / 'run.sh')], env=env, capture_output=True, text=True)
    assert result.returncode != 0 and 'remote BASE_URL' in result.stderr

def test_generator_rejects_remote(tmp_path):
    env = {**os.environ, 'BASE_URL': 'http://example.com'}
    result = subprocess.run(['python3', str(SUITE / 'make_tokens.py'), '--count', '1', '--output', str(tmp_path / 'x')], env=env, capture_output=True, text=True)
    assert result.returncode != 0 and 'BASE_URL must be localhost' in result.stderr

@pytest.mark.parametrize('scenario', sorted(p.stem for p in (SUITE / 'scenarios').glob('*.js')))
def test_k6_archive(scenario, tmp_path):
    if not shutil.which('docker'):
        pytest.skip('docker unavailable')
    available = subprocess.run(['docker', 'image', 'inspect', 'grafana/k6:0.54.0'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if available.returncode:
        pytest.skip('pinned k6 image unavailable; pull it first')
    token = tmp_path / 'tokens'
    token.write_text('test-token\n')
    proc = subprocess.run(['docker','run','--rm','--network','none','-v',f'{SUITE}:/suite:ro','-v',f'{token}:/tokens:ro', '-e','TOKENS_FILE=/tokens', 'grafana/k6:0.54.0','inspect',f'/suite/scenarios/{scenario}.js'], capture_output=True, text=True, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr

def test_runner_shell_syntax():
    result = subprocess.run(['bash', '-n', str(SUITE / 'run.sh')], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_scenario_local_modules_are_present_and_not_gitignored():
    import re

    pending = list((SUITE / 'scenarios').glob('*.js'))
    seen = set()
    while pending:
        source = pending.pop().resolve()
        if source in seen:
            continue
        seen.add(source)
        assert source.is_file(), f'missing local k6 module: {source.relative_to(ROOT)}'
        ignored = subprocess.run(['git', 'check-ignore', str(source)], cwd=ROOT, capture_output=True)
        assert ignored.returncode == 1, f'k6 module excluded from fresh worktrees: {source.relative_to(ROOT)}'
        for relative in re.findall(r"from ['\"](\.[^'\"]+)['\"]", source.read_text()):
            pending.append(source.parent / relative)


def test_every_a3_profile_has_thresholds_and_exported_summary():
    expected = set('smoke contract-all load stress capacity-steps breakpoint spike burst-3500 soak protections raven-load mixed-channels ingestion-under-load cold-start chaos recovery'.split())
    assert expected <= {p.stem for p in (SUITE / 'scenarios').glob('*.js')}
    for path in (SUITE / 'scenarios').glob('*.js'):
        source = path.read_text()
        assert 'makeOptions(' in source and 'handleSummary=summary' in source
    source = (SUITE / 'lib/thresholds.js').read_text()
    assert 'abortOnFail' in source and 'delayAbortEval' in source
    assert 'dropped_iterations' in source


def test_real_fixture_formats_and_fresh_tokens(tmp_path):
    from PIL import Image
    from zipfile import ZipFile
    from tools.load.rig.make_tokens import generate
    for name in ('image.png','image.jpg'):
        with Image.open(SUITE / 'lib/data' / name) as image:
            image.verify()
    for name,part in [('sample.docx','word/document.xml'),('sample.pptx','ppt/presentation.xml')]:
        with ZipFile(SUITE / 'lib/data' / name) as archive:
            assert part in archive.namelist()
    assert (SUITE / 'lib/data/sample.pdf').read_bytes().startswith(b'%PDF-')
    out = tmp_path / 'tokens'
    assert generate(out,20000) == 20000
    assert len(set(out.read_text().splitlines())) == 20000
    assert out.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError): generate(out,1)
    with pytest.raises(ValueError): generate(tmp_path / 'bad',1,base_url='http://example.com')


def test_all_scenarios_initialize_without_docker(tmp_path):
    """Parse/link every k6 module and evaluate options with no socket or image pull."""
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    import json
    script = r'''
const vm=require('vm'),fs=require('fs'),path=require('path'),crypto=require('crypto');
const root=process.argv[1];
const ctx=vm.createContext({__ENV:{TOKENS_FILE:'/tokens'},console,ArrayBuffer,Uint8Array,
 open:(p,mode)=>{const b=p==='/tokens'?Buffer.from(Array.from({length:100},(_,i)=>`lt-${i+1}`).join('\n')):fs.readFileSync(p.replace('/suite',root));return mode==='b'?Uint8Array.from(b).buffer:b.toString();}});
const shims={
 'k6':{check:()=>true,sleep:()=>{}},
 'k6/data':{SharedArray:class{constructor(_,f){return f();}}},
 'k6/execution':{default:{scenario:{name:'smoke',iterationInTest:0},instance:{currentTestRunDuration:0}}},
 'k6/http':{default:{request:()=>{throw Error('network forbidden')},file:(...a)=>a,expectedStatuses:(...a)=>a}},
 'k6/metrics':Object.fromEntries(['Counter','Trend','Rate'].map(n=>[n,class{add(){}}])),
 'k6/crypto':{default:{}},'k6/encoding':{default:{}}
};
(async()=>{
 for(const file of fs.readdirSync(root+'/scenarios').filter(f=>f.endsWith('.js'))){
  const cache=new Map();
  const load=async id=>{
   if(cache.has(id))return cache.get(id);
   let module;
   if(shims[id]){const exports=shims[id];module=new vm.SyntheticModule(Object.keys(exports),function(){for(const [k,v] of Object.entries(exports))this.setExport(k,v);},{context:ctx,identifier:id});}
   else module=new vm.SourceTextModule(fs.readFileSync(id,'utf8'),{context:ctx,identifier:id});
   cache.set(id,module);return module;
  };
  const main=await load(root+'/scenarios/'+file);
  await main.link((id,parent)=>load(id.startsWith('.')?path.resolve(path.dirname(parent.identifier),id):id));
  await main.evaluate();
  const options=main.namespace.options;
  if(!options.thresholds.dropped_iterations || !Object.keys(options.scenarios).length)throw Error('Missing thresholds/scenario '+file);
  const summary=main.namespace.handleSummary({metrics:{}});
  if(!summary['junit.xml'] || !summary['summary.html'] || !summary['summary.json'])throw Error('Missing summary '+file);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    proc = subprocess.run(['node','--experimental-vm-modules','-e',script,str(SUITE)],capture_output=True,text=True)
    assert proc.returncode == 0, proc.stderr


def test_fixtures_are_not_ignored_and_sources_have_no_secret_literals():
    import re
    for path in (SUITE / 'lib/data').iterdir():
        result = subprocess.run(['git','check-ignore',str(path)],cwd=ROOT,capture_output=True)
        assert result.returncode == 1, f'fixture ignored: {path.name}'
    forbidden = [r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',r'\bAKIA[A-Z0-9]{16}\b',r'\bsk-[A-Za-z0-9]{32,}\b']
    for path in (ROOT / 'tools/load').rglob('*'):
        if path.is_file() and path.suffix in {'.py','.js','.json','.yml','.md','.sh'} and 'results' not in path.parts:
            source = path.read_text()
            assert not any(re.search(pattern,source) for pattern in forbidden), f'secret literal in {path.relative_to(ROOT)}'
