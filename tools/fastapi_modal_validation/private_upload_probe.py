"""Explicit real multipart upload and owner-isolation probes; synthetic local only."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID
import httpx
from scr.shared.service_auth import ServicePurpose
from scr.routes.schemes.common import JobAcceptedResponse
from scr.routes.schemes.data import PrivateFileListResponse
from scr.stores.library.contracts import canonical_lms_course_ref
from .validate import require,fixture_read,write_new
from .fixture_scenarios import synthetic_pdf
from .scenario_profiles import SECOND_OWNER,SECOND_CHANNEL
from .scenario_acceptance import runtime_gate,signed,snapshot,assert_published,question,control_state,API


def list_private(client,fixture,owner):
    course=canonical_lms_course_ref(fixture['course'])
    path='/v1/data/my-files?'+urlencode({'course_ref':course,'limit':8})
    r=signed(client,path,None,ServicePurpose.LIBRARY,owner=owner,method='GET',raw=b'')
    require(r.status_code==200)
    page=PrivateFileListResponse.model_validate(r.json())
    require(page.next_cursor is None and len(page.items)<8)
    return page


def assert_second_identity(client,fixture):
    r=signed(client,'/api/method/raven_chat_bridge.native_reader.library_identity',{'owner_user_id':SECOND_OWNER},ServicePurpose.NATIVE_READ,owner=SECOND_OWNER,bridge=True)
    require(r.status_code==200);value=r.json().get('message',{})
    require(value.get('owner_user_id')==SECOND_OWNER and value.get('enabled') is True
        and 'Student' in value.get('roles',[]) and value.get('has_student_record') is True
        and fixture['course'] in value.get('lms_course_ids',[]))
    return {'enabled_student':True,'same_canonical_course':True,'not_guest':True}


def upload(client,fixture):
    identity=assert_second_identity(client,fixture)
    require(not list_private(client,fixture,SECOND_OWNER).items)
    content=synthetic_pdf(0,private=True);require(len(content)<=262144)
    data={'course_ref':canonical_lms_course_ref(fixture['course']),
        'title':'SYNTHETIC PRIVATE AMBER - owner A only','idempotency_key':'synthetic-private-upload-20261016-v1'}
    # Serialize the actual multipart once; sign these exact wire bytes, not JSON metadata.
    request=httpx.Request('POST',API+'/v1/data/documents',data=data,
        files={'file':('synthetic-private-amber.pdf',content,'application/pdf')})
    body=request.read();require(len(body)<300000)
    r=signed(client,'/v1/data/documents',None,ServicePurpose.LIBRARY,owner=fixture['owner_user_id'],raw=body,
        headers={'content-type':request.headers['content-type']})
    # 503 manual_upload_disabled is a STOP, never an alternative route or gate bypass.
    require(r.status_code==202);accepted=JobAcceptedResponse.model_validate(r.json())
    require(accepted.resource_id is not None and accepted.version_id is not None)
    for value in (accepted.job_id,accepted.resource_id,accepted.version_id):UUID(value)
    return {'schema':'synthetic-private-upload/1','accepted':accepted.model_dump(),
        'pdf_bytes':len(content),'pdf_sha256':hashlib.sha256(content).hexdigest(),
        'multipart_bytes_sha256':hashlib.sha256(body).hexdigest(),'student_b':identity,
        'durable_acceptance_only':True,'native_university':False}


def verify(client,fixture,accepted):
    resource=accepted['accepted']['resource_id'];version=accepted['accepted']['version_id']
    UUID(resource);UUID(version)
    state=snapshot(fixture,resource);r,v=assert_published(state,private_resource=resource,multichunk=True)
    require(v['id']==version and r['owner_user_id']==fixture['owner_user_id'])
    own=list_private(client,fixture,fixture['owner_user_id']);foreign=list_private(client,fixture,SECOND_OWNER)
    require(any(row.file_id==resource for row in own.items) and not any(row.file_id==resource for row in foreign.items))
    require(v['original_digest']==accepted['pdf_sha256'])
    return {'schema':'synthetic-private-upload-publication/1','snapshot':state,
        'private_owner_proven':True,'b_listing_valid_200_without_a_file':True,'native_university':False}


def main(argv=None):
    p=argparse.ArgumentParser();p.add_argument('action',choices=['upload','verify','question','foreign'])
    p.add_argument('--fixture',type=Path,required=True);p.add_argument('--receipt',type=Path,required=True)
    p.add_argument('--accepted',type=Path);p.add_argument('--owner-approved-live',action='store_true');a=p.parse_args(argv)
    try:
        runtime_gate(a.owner_approved_live);fixture=fixture_read(a.fixture);require(a.receipt.is_absolute())
        # Revocation stage deliberately denies A's course; private pipeline is tested before that stage.
        write_new(a.receipt,{'state':'STARTING_NO_RETRY','action':a.action})
        with httpx.Client(timeout=15,follow_redirects=False,trust_env=False) as client:
            require(control_state(client)['phase']!='revoked')
            if a.action=='upload':result=upload(client,fixture)
            else:
                require(a.accepted is not None);accepted=json.loads(a.accepted.read_text())
                require(accepted.get('schema')=='synthetic-private-upload/1' and accepted.get('native_university') is False)
                verified=verify(client,fixture,accepted)
                if a.action=='verify':result=verified
                else:
                    assert_second_identity(client,fixture)
                    result=question(client,fixture,'baseline',private_resource=accepted['accepted']['resource_id'],second=a.action=='foreign')
            write_new(Path(str(a.receipt)+'.result.json'),result)
        print(json.dumps({'status':'PROBE_COMPLETE','action':a.action,'native_university':False}));return 0
    except Exception as error:
        print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2

if __name__=='__main__':raise SystemExit(main())
