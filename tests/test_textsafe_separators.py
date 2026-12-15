from personal_agent import files
from personal_agent.textsafe import is_unsafe, strip_invisible


def test_line_and_paragraph_separators_are_unsafe():
    assert is_unsafe(" ") and is_unsafe(" ")
    assert not is_unsafe(" ") and not is_unsafe(" ") and not is_unsafe("a")
    assert strip_invisible("a b c") == "abc"


def test_a_name_with_a_line_separator_is_refused_and_shown_visibly():
    try:
        files.check_name("a b.txt")
    except files.InvalidName:
        pass
    else:
        raise AssertionError("name accepted")
    assert files.show_name("a b") == "a\\u{2028}b"
