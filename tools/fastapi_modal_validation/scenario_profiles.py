"""Fixed server-owned synthetic question and identity fixtures; no arbitrary owner/body."""
from .fixture_scenarios import PHASES,NEW_LESSON
SECOND_OWNER='second-synthetic-student-20261016@example.invalid'
SECOND_CHANNEL='synthetic-second-assistant-20261016'
PRIVATE_MESSAGE='synthetic-private-upload-20261016-question'
GROUNDING_NEGATIVE_PROFILES=('deleted_grounding_r1','deleted_grounding_r2','deleted_grounding_r3')
GROUNDING_PROFILES=('deleted_grounding_r1','multichunk_grounding_r1','deleted_grounding_r2','deleted_grounding_r3')
GROUNDING_REFUSAL='The available excerpts do not establish the requested values. Select the document or passage that contains them, then ask again.'
UNPUBLISHED_PROFILE='unpublished_no_context_r1'
PRIVATE_QUESTION='According to my synthetic uploaded document, which fictional ledger symbol appears in PRIVATE AMBER section 00?'


def profile(fixture,stage,*,second=False,private=False,question_profile=None):
    if stage not in PHASES:raise ValueError('invalid_synthetic_stage')
    value=dict(fixture)
    if second:value.update(owner_user_id=SECOND_OWNER,channel=SECOND_CHANNEL)
    if private:
        value.update(question_message_id=PRIVATE_MESSAGE+('-b' if second else ''),question=PRIVATE_QUESTION)
    else:
        value.update(question_message_id='synthetic-scenario-'+stage+'-question',
                     question='According to the synthetic topics PDF, which revision is shown on page 1 and which fictional ledger symbol appears in ORBITAL GARDEN section 00?')
        if stage in ('new_ids','changed','deleted','unpublished'):value['lesson']=NEW_LESSON
    if question_profile is not None:
        valid_grounding=question_profile in GROUNDING_PROFILES and stage=='deleted'
        valid_empty=question_profile==UNPUBLISHED_PROFILE and stage=='unpublished'
        if not(valid_grounding or valid_empty) or second or private:raise ValueError('invalid_grounding_profile')
        value['question_message_id']='synthetic-'+question_profile.replace('_','-')+'-question'
        if question_profile=='multichunk_grounding_r1':value['lesson']=fixture['lesson']
    value['assigned_bot_id']='synthetic-second-assistant-bot-20261016' if second else 'synthetic-assistant-bot-20261016'
    return value


def question_for_message(fixture,message_id,*,enabled):
    if message_id==fixture['question_message_id']:return fixture
    if not enabled:return None
    for second in (False,True):
        private=profile(fixture,'baseline',second=second,private=True)
        if private['question_message_id']==message_id:return private
    for name in GROUNDING_PROFILES:
        value=profile(fixture,'deleted',question_profile=name)
        if value['question_message_id']==message_id:return value
    empty=profile(fixture,'unpublished',question_profile=UNPUBLISHED_PROFILE)
    if empty['question_message_id']==message_id:return empty
    for stage in PHASES:
        value=profile(fixture,stage)
        if value['question_message_id']==message_id:return value
    return None
