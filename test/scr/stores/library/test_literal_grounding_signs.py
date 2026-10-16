from scr.stores.library.literal_grounding import validate_cited_literals

def test_sign_is_part_of_numeric_literal_and_never_borrowed_from_unsigned_number():
    for sign in ('-','+','−','＋','－'):
        assert not validate_cited_literals('The value is '+sign+'5 [S1].',{'S1':'The value is 5.'}).supported
        assert validate_cited_literals('The value is '+sign+'5 [S1].',{'S1':'The value is '+sign+'5.'}).supported
