"""Observe logical SDK submissions without counting local validation failures."""

from contextlib import contextmanager
from contextvars import ContextVar

from agent_harness.core.messages import Usage

_http = ContextVar("model_http", default=None)


@contextmanager
def count_http(callback):
    token = _http.set(callback)
    try:
        yield
    finally:
        _http.reset(token)


async def http_attempt(request):
    callback = _http.get()
    if callback:
        callback()


def openai_usage(value, *, chat=False):
    if value is None:
        return None
    observe_usage(value)
    inp, out = (
        ("prompt_tokens", "completion_tokens")
        if chat
        else ("input_tokens", "output_tokens")
    )
    cached = getattr(getattr(value, inp + "_details", None), "cached_tokens", None)
    if chat and cached is None:
        cached = getattr(value, "prompt_cache_hit_tokens", None)
    return Usage(
        input_tokens=getattr(value, inp, None),
        output_tokens=getattr(value, out, None),
        cached_input_tokens=cached,
        reasoning_tokens=getattr(
            getattr(value, out + "_details", None), "reasoning_tokens", None
        ),
    )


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


# Optional per-task measurement for live comparisons. Do not store raw usage
# objects in history or invent cache counts when the provider omits them.
_cached = ContextVar("cached_input", default=None)


@contextmanager
def capture_cached_tokens():
    values = []
    token = _cached.set(values)
    try:
        yield values
    finally:
        _cached.reset(token)


def observe_usage(usage):
    values = _cached.get()
    if values is not None:
        details = getattr(usage, "input_tokens_details", None) or getattr(
            usage, "prompt_tokens_details", None
        )
        values.append(
            getattr(
                details,
                "cached_tokens",
                getattr(
                    usage,
                    "cache_read_input_tokens",
                    getattr(
                        usage,
                        "cached_input_tokens",
                        getattr(usage, "prompt_cache_hit_tokens", None),
                    ),
                ),
            )
        )
