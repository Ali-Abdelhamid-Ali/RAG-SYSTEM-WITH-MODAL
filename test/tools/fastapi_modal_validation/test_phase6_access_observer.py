from types import SimpleNamespace
import pytest
from tools.fastapi_modal_validation import phase6_access_observer as p

F={'owner_user_id':'owner-a','course':'synthetic-course'}


def wire(monkeypatch,revoked,*,a_status=None,b_files=None,b_process=403):
    calls=[]
    def signed(client,path,payload,purpose,**kwargs):
        owner=kwargs['owner'];calls.append((path,kwargs))
        assert path!='/v1/raven/jobs' and 'advance' not in path
        if path.endswith('library_identity'):
            data={'message':{'owner_user_id':owner,'enabled':True,'has_student_record':True,'roles':['Student'],
                'lms_course_ids':[] if revoked and owner==F['owner_user_id'] else [F['course']]}}
            code=200
        else:
            assert kwargs['method']=='GET' and kwargs['raw']==b''
            if owner==F['owner_user_id']:
                code=a_status if a_status is not None else 403 if revoked else 200
                data={'items':[{'file_id':p.RESOURCE}],'next_cursor':None} if '/my-files?' in path else {'job_id':p.JOB,'subject_id':p.RESOURCE,'status':'completed'}
            else:
                code=b_process if '/processes/' in path else 200
                data={'items':b_files or [],'next_cursor':None}
        return SimpleNamespace(status_code=code,json=lambda:data)
    monkeypatch.setattr(p.s,'signed',signed)
    return calls

@pytest.mark.parametrize('revoked',[False,True])
def test_before_after_exact_identity_and_readonly_surface(monkeypatch,revoked):
    calls=wire(monkeypatch,revoked)
    result=p.read_access(object(),F,revoked=revoked)
    assert result['a_identity']['has_current_course_grant']is not revoked
    assert result['b_identity']['has_current_course_grant']is True
    assert result['a_process_status']==(403 if revoked else 200)
    assert result['b_files_status']==200 and result['b_process_status']==403
    assert len(calls)==7 and not any(path=='/v1/raven/jobs' for path,_ in calls)

@pytest.mark.parametrize('status',[200,401,404,503])
def test_a_denial_must_be_actual_course403_not_any_error(monkeypatch,status):
    wire(monkeypatch,True,a_status=status)
    with pytest.raises(Exception):p.read_access(object(),F,revoked=True)


def test_valid_b_cannot_list_a_or_read_private_process(monkeypatch):
    wire(monkeypatch,True,b_files=[{'file_id':p.RESOURCE}])
    with pytest.raises(Exception):p.read_access(object(),F,revoked=True)
    wire(monkeypatch,True,b_process=200)
    with pytest.raises(Exception):p.read_access(object(),F,revoked=True)
