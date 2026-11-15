"""REST fake preserves the Frappe User creation used for account epochs."""
from datetime import datetime
from ._fakes import FakeFrappeRest


def test_user_creation_is_stable_and_precedes_messages():
    fake = FakeFrappeRest(host='frappe.invalid')
    owner = 'synthetic-student@example.invalid'
    fake.add_user(owner, roles=('Student',), lms_courses=('course-a',))
    user = fake.site.documents['User'][owner]
    creation = user['creation']
    assert isinstance(datetime.fromisoformat(creation), datetime)
    channel = fake.dm(owner)
    message = fake.post(channel, owner, 'synthetic')
    assert creation < fake.site.documents['Raven Message'][message]['creation']
    fake.add_user(owner, roles=('Student', 'Member'), lms_courses=('course-b',))
    updated = fake.site.documents['User'][owner]
    assert updated['creation'] == creation
    assert updated['roles'] == [{'role': 'Student'}, {'role': 'Member'}]
    assert {row['course'] for row in fake.site.documents['LMS Enrollment'].values()} == {'course-a', 'course-b'}


def test_missing_creation_can_be_exercised_explicitly():
    fake = FakeFrappeRest(host='frappe.invalid')
    fake.add_user('student@example.invalid')
    del fake.site.documents['User']['student@example.invalid']['creation']
    fake.add_user('student@example.invalid', roles=('Student',))
    assert 'creation' not in fake.site.documents['User']['student@example.invalid']
