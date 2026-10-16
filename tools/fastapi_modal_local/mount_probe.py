"""Metadata-only container check; never opens key, configuration or token files."""
import json,os,stat
from pathlib import Path

def readonly_mount(root,mountinfo):
    """Use per-mount options, not superblock flags (OrbStack FUSE differs)."""
    matches=[]
    for line in mountinfo.splitlines():
        before,separator,_=line.partition(' - ')
        fields=before.split()
        if separator and len(fields)>=6 and fields[4]==str(root):
            options=set(fields[5].split(','));matches.append('ro' in options and 'rw' not in options)
    return len(matches)==1 and matches[0]

def probe(root='/run/rag-local'):
    directory=Path(root);expected=('api-runtime.json','gateway-inbound.json','bridge-fixture.json','validation-runtime.json')
    if os.getuid()!=10001:raise ValueError('runtime_uid_mismatch')
    if not directory.is_absolute() or any(p.is_symlink() for p in [directory,*directory.parents]):raise ValueError('runtime_key_path_denied')
    if not readonly_mount(directory,Path('/proc/self/mountinfo').read_text()):raise ValueError('runtime_key_mount_not_readonly')
    rows=[]
    for name in expected:
        path=directory/name;info=path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o600 or not os.access(path,os.R_OK):raise ValueError('runtime_key_metadata_denied')
        rows.append({'name':name,'uid':info.st_uid,'mode':'0600','readable':True,'readonly_mount':True})
    return {'state':'KEY_METADATA_ONLY_PASS','uid':os.getuid(),'files':rows,'key_contents_read':False}
if __name__=='__main__':
    try:print(json.dumps(probe()))
    except Exception as error:print(json.dumps({'state':'STOP','error_type':type(error).__name__}));raise SystemExit(2)
