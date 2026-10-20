"""Named native DB/permission ports, not native bench or phantom-fence proof."""
import importlib
import re
import sys
import types
from pathlib import Path

import pytest

from full_auth_double import auth_site, site  # noqa: F401


@pytest.fixture
def sources_site(auth_site, monkeypatch, tmp_path):
    s=auth_site;f=s.f
    f.conf['assistant_full_sources_enabled']=True
    # Exact pure marker grammar from pinned eye_college; no privileged/record helper.
    for name in ('eye_college','eye_college.demo','eye_college.demo.isolation'):
        monkeypatch.setitem(sys.modules,name,types.ModuleType(name))
    sys.modules['eye_college.demo.isolation'].is_demo=lambda *values:any(
        re.match(r'^\s*(#{1,6}\s*)?\[EC-DEMO\]',str(value or '')) for value in values)
    s.native_gate_calls=[]
    def membership(course,member=None):
        s.native_gate_calls.append(('membership',course,member))
        return {'course':course,'member':member or f.session.user} if s.state['enrolled'] else None
    def gate(course):
        s.native_gate_calls.append(('gate',course,f.session.user))
        return set(s.state['locked']),None
    monkeypatch.setattr(sys.modules['lms.lms.utils'],'get_membership',membership)
    monkeypatch.setattr(sys.modules['lms.lms.permissions'],'get_lesson_gate',gate)
    monkeypatch.setattr(sys.modules['lms.lms.permissions'],'can_access_lesson',lambda lesson,**kw:
        s.state['enrolled'] and s.rows['Course Lesson'].get(lesson,{}).get('course')=='C',raising=False)
    fs=importlib.import_module('raven_chat_bridge.full_sources')
    academic=importlib.import_module('raven_chat_bridge.full_academic')
    original=f.db.get_values;s.native_reads=[]
    def get_values(doctype,filters,fieldname,*,as_dict,for_update,cache,limit,order_by=None):
        controlled=set(fs.NATIVE_FIELDS)|{'File'}
        if doctype not in controlled:
            return original(doctype,filters,fieldname,as_dict=as_dict,for_update=for_update,cache=cache,limit=limit,order_by=order_by)
        assert as_dict is True and for_update is True and cache is False and order_by is None
        assert type(limit) is int and 2<=limit<=501
        assert not {'instructor_content','instructor_notes'} & set(fieldname)
        s.native_reads.append((doctype,dict(filters),tuple(fieldname),limit))
        found=list(s.rows.get(doctype,{}).values())
        for key,value in filters.items():
            if isinstance(value,list):
                op,target=value
                if op=='in':found=[r for r in found if r.get(key) in target]
                else:raise AssertionError('native fixture query operator not declared')
            else:found=[r for r in found if r.get(key)==value]
        return [{key:r.get(key) for key in fieldname} for r in found[:limit]]
    monkeypatch.setattr(f.db,'get_values',get_values)
    s.rows.setdefault(fs.SOURCE,{})
    stamp='2026-10-19 00:00:00.000001'
    s.rows['LMS Course']['C'].update(title='Human Anatomy',modified=stamp,enforce_lesson_completion=1)
    s.rows['Course Chapter']['CH'].update(title='Chapter One',modified=stamp)
    s.rows['Course Lesson']['L1'].update(title='Lesson One',modified=stamp,content='',body='<h1>القلب</h1><p>Clinical text</p>',instructor_content='NEVER_INSTRUCTOR_CANARY',instructor_notes='NEVER_INSTRUCTOR_CANARY')
    s.rows.setdefault('Course',{})
    s.rows.setdefault('LMS Course Progress',{})
    source_root=tmp_path/'native-site';(source_root/'private/files').mkdir(parents=True);(source_root/'public/files').mkdir(parents=True)
    monkeypatch.setattr(f,'get_site_path',lambda *parts:str(source_root.joinpath(*parts)),raising=False)
    s.source_root=source_root;s.fs=fs;s.academic=academic;s.stamp=stamp
    return s


def move_lesson(s):
    s.put('Course Chapter','CH2',title='Chapter Two',course='C',is_scorm_package=0,modified=s.stamp)
    s.put('Chapter Reference','CR2',chapter='CH2',parent='C',parenttype='LMS Course',parentfield='chapters',idx=2)
    # Real native move: the Lesson Reference changes, stored Lesson.chapter stays CH.
    s.rows['Lesson Reference']['LR']['parent']='CH2'


def pdf_file(s):
    import io
    from pypdf import PdfWriter
    writer=PdfWriter();writer.add_blank_page(width=72,height=72)
    out=io.BytesIO();writer.write(out);data=out.getvalue()
    (s.source_root/'private/files/lecture.pdf').write_bytes(data)
    s.rows['File']['PDF'].update(file_name='lecture.pdf',file_url='/private/files/lecture.pdf',is_private=1,
        is_folder=0,modified=s.stamp,attached_to_doctype='Course Lesson',attached_to_name='L1',attached_to_field='body')
    return data
