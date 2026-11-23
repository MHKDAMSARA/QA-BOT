from qa.redact import MASK_TEXT, SecretMask


def test_mask_replaces_every_occurrence() -> None:
    mask = SecretMask(["hunter2-long"])
    assert mask.mask("a hunter2-long b hunter2-long") == f"a {MASK_TEXT} b {MASK_TEXT}"


def test_short_strings_are_ignored() -> None:
    mask = SecretMask(["abc", "12345"])
    assert len(mask) == 0
    assert mask.mask("abc 12345") == "abc 12345"


def test_longest_string_goes_first() -> None:
    # If the short one went first, "-and-more" would stay visible.
    mask = SecretMask(["secret", "secret-and-more"])
    assert mask.mask("x secret-and-more y") == f"x {MASK_TEXT} y"


def test_empty_mask_returns_text_unchanged() -> None:
    assert SecretMask([]).mask("nothing to hide") == "nothing to hide"


def test_repr_and_str_do_not_show_the_strings() -> None:
    mask = SecretMask(["hunter2-long"])
    assert "hunter2" not in repr(mask)
    assert "hunter2" not in str(mask)
    assert "hunter2" not in f"{mask}"
