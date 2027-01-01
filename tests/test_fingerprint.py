from qa.fingerprint import (
    code_finding_fingerprint,
    flaky_test_fingerprint,
    secret_finding_fingerprint,
)
from qa.fingerprint import (
    test_failure_fingerprint as failure_fingerprint,
)


def test_code_fingerprint_ignores_indentation_and_path_style():
    a = code_finding_fingerprint('opengrep', 'py.sql-injection', './app/db.py', '  cur.execute(q  % name)')
    b = code_finding_fingerprint('opengrep', 'py.sql-injection', 'app\\db.py', 'cur.execute(q % name)')
    assert a == b


def test_code_fingerprint_changes_with_rule_path_text_and_occurrence():
    base = code_finding_fingerprint('opengrep', 'r1', 'a.py', 'x = eval(y)')
    assert base != code_finding_fingerprint('opengrep', 'r2', 'a.py', 'x = eval(y)')
    assert base != code_finding_fingerprint('opengrep', 'r1', 'b.py', 'x = eval(y)')
    assert base != code_finding_fingerprint('opengrep', 'r1', 'a.py', 'x = eval(z)')
    assert base != code_finding_fingerprint('opengrep', 'r1', 'a.py', 'x = eval(y)', occurrence=1)
    assert base != code_finding_fingerprint('semgrep', 'r1', 'a.py', 'x = eval(y)')


def test_parts_are_separated():
    assert code_finding_fingerprint('t', 'ab', 'c', 'x') != code_finding_fingerprint('t', 'a', 'bc', 'x')


def test_secret_fingerprint_uses_position_not_content():
    first = secret_finding_fingerprint('betterleaks', 'aws-key', 'cfg/.env.example', 0)
    second = secret_finding_fingerprint('betterleaks', 'aws-key', 'cfg/.env.example', 1)
    assert first != second
    assert first == secret_finding_fingerprint('betterleaks', 'aws-key', './cfg/.env.example', 0)


def test_failure_fingerprint_is_stable_and_specific():
    a = failure_fingerprint('tests/test_x.py::test_a', 'AssertionError', 'app/x.py:f')
    assert a == failure_fingerprint(' tests/test_x.py::test_a ', 'AssertionError', './app/x.py:f')
    assert a != failure_fingerprint('tests/test_x.py::test_a', 'KeyError', 'app/x.py:f')
    assert a != failure_fingerprint('tests/test_x.py::test_b', 'AssertionError', 'app/x.py:f')
    assert a != flaky_test_fingerprint('tests/test_x.py::test_a')


def test_fingerprints_are_short_hex():
    fp = code_finding_fingerprint('t', 'r', 'p', 'c')
    assert len(fp) == 32
    int(fp, 16)
