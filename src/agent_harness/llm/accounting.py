"""Observe logical SDK submissions without counting local validation failures."""

from contextlib import contextmanager
from contextvars import ContextVar

_on_submit = ContextVar("model_submit", default=None)


def submitted():
    callback = _on_submit.get()
    if callback is not None:
        callback()


@contextmanager
def count_request(client, on_request):
    # Clients without an SDK submission hook count entry into their own API.
    def mark():
        nonlocal on_request
        if on_request is not None:
            callback, on_request = on_request, None
            callback()

    token = _on_submit.set(mark)
    try:
        if not getattr(client, "reports_submission", False):
            mark()
        yield
        mark()
    finally:
        on_request = None
        _on_submit.reset(token)
