from app.config import get_timeout


def test_default():
    assert get_timeout(None) == 30


def test_explicit_zero():
    assert get_timeout(0) == 0


def test_explicit_value():
    assert get_timeout(5) == 5
