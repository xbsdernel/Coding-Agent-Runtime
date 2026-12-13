from auth.token import is_expired


def test_not_yet_expired():
    assert is_expired(100, 200) is False


def test_expires_at_boundary():
    assert is_expired(200, 200) is True


def test_already_expired():
    assert is_expired(300, 200) is True
