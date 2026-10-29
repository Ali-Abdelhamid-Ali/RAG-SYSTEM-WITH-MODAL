"""Observe an already accepted synthetic job; never submit an initial question."""
import os
if os.getenv('PYTHON_DOTENV_DISABLED','').lower() not in ('1','true'):
    raise RuntimeError('dotenv_must_be_disabled')
import argparse
import json
from pathlib import Path
from .validate import fixture_read,isolated_runtime,require
from .job_probe import run

def main(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument('--fixture',type=Path,required=True)
    parser.add_argument('--original-reservation',type=Path,required=True)
    parser.add_argument('--receipt',type=Path,required=True)
    parser.add_argument('--original-sha256',required=True)
    parser.add_argument('--owner-approved-live',action='store_true')
    parser.add_argument('--repeat-existing',action='store_true')
    args=parser.parse_args(argv)
    try:
        require(args.owner_approved_live)
        isolated_runtime()
        require(all(path.is_absolute() for path in (args.fixture,args.original_reservation,args.receipt)))
        result=run(fixture_read(args.fixture),args.receipt,True,original_reservation=args.original_reservation,repeat_existing=args.repeat_existing,original_sha256=args.original_sha256)
        print(json.dumps(result,sort_keys=True));return 0
    except Exception as error:
        print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2

if __name__=='__main__':raise SystemExit(main())
