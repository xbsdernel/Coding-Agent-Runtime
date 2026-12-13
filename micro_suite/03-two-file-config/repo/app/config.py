from app.defaults import DEFAULT_TIMEOUT


def get_timeout(user_value=None):
    return user_value or DEFAULT_TIMEOUT
