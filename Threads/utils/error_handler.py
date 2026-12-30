import time
from functools import wraps


def retry(exceptions, tries: int = 3, delay: float = 1.0, backoff: float = 2.0):
    """Retry decorator sederhana. Diadaptasi dari pola yang dipakai repo asli
    (utils/error_handler.py) untuk membungkus method HTTP (`_get`)."""

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            _tries, _delay = tries, delay
            last_exc = None
            while _tries > 0:
                try:
                    return func(*args, **kwargs)
                except exceptions as e:
                    last_exc = e
                    _tries -= 1
                    if _tries <= 0:
                        raise
                    time.sleep(_delay)
                    _delay *= backoff
            raise last_exc  # pragma: no cover

        return wrapper

    return decorator
