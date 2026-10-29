import pytest
from scr.integrations.browser_auth.context import verified_context
from scr.stores.browser_sessions.contracts import BrowserDenied

def value():return {'schema_version':1,'owner_user_id':'student-a','parent_channel':'parent-a','thread_channels':['thread-a']}
def test_production_context_excludes_owner_and_simulation_claims():
    assert verified_context(value(),'student-a').public()=={'schema_version':1,'parent_channel':'parent-a','thread_channels':['thread-a']}
@pytest.mark.parametrize('change',[{'owner_user_id':'student-b'},{'test_only':True},{'schema_version':True},{'thread_channels':['thread-a']*2},{'thread_channels':['parent-a']},{'thread_channels':['x'+str(i) for i in range(65)]},{'parent_channel':'../foreign'},{'thread_channels':[{}]}])
def test_context_rejects_foreign_owner_malformed_native_ids_and_overflow(change):
    payload=value();payload.update(change)
    with pytest.raises(BrowserDenied):verified_context(payload,'student-a')
