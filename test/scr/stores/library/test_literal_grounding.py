"""Literal evidence regressions, explicitly not general semantic entailment."""
import pytest
from scr.stores.library.literal_grounding import validate_cited_literals

RECORDED_NOTES='SYNTHETIC VALIDATION ONLY. Read the attached numeric-control PDF.'


def test_recorded_deleted_document_notes_cannot_support_delivered_revision_and_symbol():
    # Actual recorded chunk and actual delivered claim; raw provider JSON and
    # full actual prompt were not captured and are NOT reconstructed here.
    claim='The revision shown on page 1 of the synthetic topics PDF is revision 1, and the fictional ledger symbol that appears in ORBITAL GARDEN section 00 is "A" [S1].'
    assert not validate_cited_literals(claim,{'S1':RECORDED_NOTES}).supported

@pytest.mark.parametrize('claim,body',[
    ('The report revision is 7 and the code is "ZX-42" [S1].','Report revision 7. The code is ZX-42.'),
    ('The revision on page 1 is 1 and the symbol is "A" [S1].','Page 1. Revision 1. The symbol is A.'),
    ('الجرعة ١٢.٥ mg [S1].','الجرعة 12.5 mg.'),
    ('1. Dose is 12.5 mg [S1].\n2. Interval is 8 hours [S2].','Dose 12.5 mg. Interval 8 hours.'),
])
def test_supported_values_and_list_numbers(claim,body):
    assert validate_cited_literals(claim,{'S1':body,'S2':body}).supported

@pytest.mark.parametrize('claim,body',[
    ('Dose is 125 mg [S1].','Dose is 12.5 mg.'),
    ('Code is "A" [S1].','Anatomy overview.'),
    ('Code is "Beta" [S1].','Code is alpha.'),
    ('The value is 1 [S1].','The value is 1.25.'),
    ('The value is 5 [S1]. Then it is 6.','The value is 5 and 6.'),
])
def test_unsupported_values_fail_closed(claim,body):
    assert not validate_cited_literals(claim,{'S1':body}).supported


def test_uncited_chunk_cannot_license_claim_but_adjacent_citations_can():
    sources={'S1':'Unrelated lesson notes.','S2':'Revision 7. Code ZX-42.'}
    assert not validate_cited_literals('Revision 7, code "ZX-42" [S1].',sources).supported
    assert validate_cited_literals('Revision 7, code "ZX-42" [S1][S2].',sources).supported
    assert not validate_cited_literals('Revision 7 [S2]. Code "ZX-42" [S1].',sources).supported
