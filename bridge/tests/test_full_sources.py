import json
from copy import deepcopy

import pytest

from full_sources_double import sources_site, auth_site, site, move_lesson  # noqa: F401


def test_graph_and_student_scope_are_observations_not_grants(sources_site):
    s=sources_site;g=s.fs.graph('C','L1');course,chapter,lesson,_=s.fs.graph_aliases(g)
    s.full_browser.bootstrap(**s.args)
    scope=s.fs.student_scope(course,lesson)
    assert scope.content_grant is False and scope.graph.authority is False
    assert scope.native_user==s.f.session.user and scope.owner.model_dump()==s.owner
    assert any(call[0]=='gate' for call in s.native_gate_calls)
    assert scope.graph.chapter=='CH' and len(scope.graph.snapshot_digest)==64
    assert all(not ({'instructor_content','instructor_notes'}&set(read[2])) for read in s.native_reads)


def test_alias_unicode_140_exact_reverse_and_site_domain(sources_site,monkeypatch):
    s=sources_site;name='ع'*140
    one=s.fs.register('lesson',name)
    assert s.fs.reverse(one['alias'],'lesson')==name
    assert one['alias'].isascii() and len(one['alias'])==64
    assert s.fs.alias('chapter',name)!=one['alias']
    assert s.fs.alias('lesson','é')!=s.fs.alias('lesson','e\u0301')
    before=one['alias'];s.f.local.site='another.invalid'
    assert s.fs.alias('lesson',name)!=before
    with pytest.raises(s.fs.SourceDenied):s.fs.reverse(before,'lesson')


@pytest.mark.parametrize('name',['ع'*141,' padded','padded ','bad\nname','bad\u202ename',''])
def test_invalid_native_name_is_not_truncated_or_accepted(sources_site,name):
    with pytest.raises(sources_site.fs.SourceDenied):sources_site.fs.alias('lesson',name)


def test_reverse_binding_cannot_be_retargeted(sources_site):
    s=sources_site;row=s.fs.register('lesson','L1');s.rows[s.fs.SOURCE][row['name']]['native_name']='L2'
    with pytest.raises(s.fs.SourceDenied):s.fs.reverse(row['alias'],'lesson')


@pytest.mark.parametrize('change',['course-demo','chapter-demo','lesson-demo','education-demo','same-name-education-demo','education-overflow','duplicate-idx','duplicate-lesson','foreign-reference','missing-chapter','orphan','cross-course','blank-course','scorm','draft','upcoming'])
def test_native_graph_denies_bad_ancestry_visibility_and_limits(sources_site,change):
    s=sources_site
    if change=='course-demo':s.rows['LMS Course']['C']['title']='# [EC-DEMO] Course'
    if change=='chapter-demo':s.rows['Course Chapter']['CH']['title']='[EC-DEMO] Chapter'
    if change=='lesson-demo':s.rows['Course Lesson']['L1']['title']='[EC-DEMO] Lesson'
    if change=='education-demo':s.put('Course','E',course_name='[EC-DEMO] Education',lms_course='C',modified=s.stamp)
    if change=='same-name-education-demo':s.put('Course','C',course_name='[EC-DEMO] Education',lms_course='other',modified=s.stamp)
    if change=='education-overflow':
        for index in range(65):s.put('Course','E'+str(index),course_name='Normal',lms_course='C',modified=s.stamp)
    if change=='duplicate-idx':s.put('Chapter Reference','CR2',chapter='CH',parent='C',parenttype='LMS Course',parentfield='chapters',idx=1)
    if change in {'duplicate-lesson','foreign-reference'}:s.put('Lesson Reference','LR2',lesson='L1',parent='CH' if change=='duplicate-lesson' else 'foreign',parenttype='Course Chapter',parentfield='lessons',idx=2)
    if change=='missing-chapter':s.rows['Course Chapter'].clear()
    if change=='orphan':s.rows['Lesson Reference'].clear()
    if change=='cross-course':s.rows['Course Lesson']['L1']['course']='foreign'
    if change=='blank-course':s.rows['Course Lesson']['L1']['course']='';s.rows['Course Chapter']['CH']['title']='[EC-DEMO] hidden'
    if change=='scorm':s.rows['Course Lesson']['L1']['is_scorm_package']=1
    if change=='draft':s.rows['LMS Course']['C']['published']=0
    if change=='upcoming':s.rows['LMS Course']['C']['upcoming']=1
    # A service caller being Administrator never bypasses the University's deny layer.
    s.f.session.user='Administrator'
    with pytest.raises(s.fs.SourceDenied):s.fs.graph('C','L1')


def test_all_education_links_and_exact_parent_education_course_are_checked(sources_site):
    s=sources_site
    for index in range(3):s.put('Course','E'+str(index),course_name='Normal',lms_course='C',modified=s.stamp)
    s.rows['Course Chapter']['CH']['course']='E0';s.rows['Course Lesson']['L1']['course']='E1'
    assert s.fs.graph('C','L1').chapter=='CH'
    s.rows['Course']['E2']['course_name']='[EC-DEMO] even last linked row'
    with pytest.raises(s.fs.SourceDenied):s.fs.graph('C','L1')


def test_move_uses_reference_parent_even_when_lesson_chapter_is_stale(sources_site):
    s=sources_site;old=s.fs.graph('C','L1');move_lesson(s);new=s.fs.graph('C','L1')
    assert new.chapter=='CH2' and s.rows['Course Lesson']['L1']['chapter']=='CH'
    assert old.snapshot_digest!=new.snapshot_digest
    with pytest.raises(s.fs.SourceDenied):s.fs.revalidate(old)


@pytest.mark.parametrize('change',['guest','disabled','role-loss','missing-native-sid','not-enrolled','locked'])
def test_student_scope_never_inherits_service_catalog_permission(sources_site,change):
    s=sources_site;g=s.fs.graph('C','L1');course,_,lesson,_=s.fs.graph_aliases(g)
    s.full_browser.bootstrap(**s.args)
    if change=='guest':s.f.session.user='Guest'
    if change=='disabled':s.rows['User'][s.f.session.user]['enabled']=0
    if change=='role-loss':s.rows['Has Role'].clear()
    if change=='missing-native-sid':s.rows['Sessions'].clear()
    if change=='not-enrolled':s.rows['LMS Enrollment'].clear()
    if change=='locked':s.state['locked']={'L1'}
    with pytest.raises(PermissionError):s.fs.student_scope(course,lesson)


def test_default_switches_do_not_enable_source_core(site):
    import importlib
    config=importlib.import_module('raven_chat_bridge.config')
    assert config.full_sources_enabled() is False


def test_source_alias_unique_retry_is_idempotent_and_no_grant_cache(sources_site):
    s=sources_site;first=s.fs.register('course','C');second=s.fs.register('course','C')
    assert first==second and len(s.rows[s.fs.SOURCE])==1
    g=s.fs.graph('C','L1');s.rows['LMS Course']['C']['title']='[EC-DEMO] changed'
    with pytest.raises(s.fs.SourceDenied):s.fs.revalidate(g)


@pytest.mark.parametrize('user',['Administrator','student'])
def test_source_native_read_and_list_hooks_are_closed_for_all_actors(sources_site,user):
    import importlib
    import runpy
    from pathlib import Path
    s=sources_site;s.f.session.user=user
    hooks=runpy.run_path(str(Path(__file__).parents[1]/'raven_chat_bridge/hooks.py'))
    assert hooks['has_permission'][s.fs.SOURCE]=='raven_chat_bridge.doctype_guard.permission'
    assert hooks['permission_query_conditions'][s.fs.SOURCE]=='raven_chat_bridge.doctype_guard.query_conditions'
    guard=importlib.import_module('raven_chat_bridge.doctype_guard')
    for operation in ('read','write','create','delete','share','export'):
        with pytest.raises(PermissionError):guard.permission(doc={'doctype':s.fs.SOURCE},ptype=operation,user=user)
    assert guard.query_conditions(user=user)=='1=0'
    with s.storage.trusted():
        assert guard.permission(doc={'doctype':s.fs.SOURCE},ptype='read',user=user) is True
        # Native list remains closed even inside trusted internal code.
        assert guard.query_conditions(user=user)=='1=0'
    with pytest.raises(PermissionError):guard.permission(doc={'doctype':s.fs.SOURCE},ptype='read',user=user)
