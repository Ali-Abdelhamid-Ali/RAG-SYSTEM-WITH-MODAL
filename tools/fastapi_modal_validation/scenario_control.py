"""Explicit root-run signed control for the owned HTTP fixture, never University."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from .fixture_scenarios import CONTROL_OWNER, CONTROL_PATH, PHASES
from .validate import require, write_new, isolated_runtime
from scr.shared.service_auth import ServiceAuthSettings,ServicePurpose,sign_service_request


def main(argv=None):
    p=argparse.ArgumentParser()
    p.add_argument('--phase', choices=PHASES[1:])
    p.add_argument('--expected-revision', type=int)
    p.add_argument('--receipt', type=Path, required=True)
    p.add_argument('--owner-approved-live', action='store_true')
    args=p.parse_args(argv)
    try:
        require(args.owner_approved_live)
        require(os.getenv('PYTHON_DOTENV_DISABLED','').lower() in ('1','true'))
        isolated_runtime()
        require(args.receipt.is_absolute())
        result_path=args.receipt.with_name(args.receipt.name+'.result.json')
        require(not result_path.exists())
        payload={'owner_user_id':CONTROL_OWNER}
        if args.phase:
            require(type(args.expected_revision) is int and 0<=args.expected_revision<6)
            payload.update(phase=args.phase,expected_revision=args.expected_revision)
        else:require(args.expected_revision is None)
        base=os.environ.get('VALIDATION_BRIDGE_URL','')
        require(base=='http://bridge-fixture:8080')
        write_new(args.receipt,{'state':'STARTING_NO_RETRY','synthetic':True,'phase':args.phase or 'read'})
        # Import transports only after explicit isolated checks and durable reservation.
        import httpx
        auth=ServiceAuthSettings.from_environment();require(auth.mode=='signed' and auth.environment=='isolated')
        key_id=os.environ.get('VALIDATION_FIXTURE_CONTROL_KEY_ID','');require(bool(key_id))
        auth.key(key_id,purpose=ServicePurpose.LIBRARY_ADMIN,site='raven.localhost')
        raw=json.dumps(payload,separators=(',',':')).encode();url=base+CONTROL_PATH
        headers=sign_service_request(settings=auth,purpose=ServicePurpose.LIBRARY_ADMIN,key_id=key_id,site='raven.localhost',method='POST',transport_url=url,body=raw,owner_user_id=CONTROL_OWNER,effective_authority='raven.localhost',channel_id=None)
        with httpx.Client(timeout=10,follow_redirects=False,trust_env=False) as client:
            response=client.post(url,content=raw,headers=headers)
        require(response.status_code==200)
        state=response.json();require(set(state)=={'synthetic','revision','phase'} and state['synthetic'] is True
            and type(state['revision']) is int and 0<=state['revision']<len(PHASES)
            and PHASES[state['revision']]==state['phase'])
        if args.phase:require(state['phase']==args.phase and state['revision']==args.expected_revision+1)
        write_new(result_path,state);print(json.dumps(state,sort_keys=True));return 0
    except Exception as error:
        print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2

if __name__=='__main__':raise SystemExit(main())
