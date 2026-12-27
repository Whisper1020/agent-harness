"""Shared projection for the wire formats and the Agent's dispatch boundary."""

from contextlib import contextmanager
from contextvars import ContextVar

from agent_harness.core.tool_types import ToolDefinition

from .errors import ModelCompatibilityError, ModelProtocolError
from .types import NamedFunction, RequiredChoice


def resolve_functions(tools, choice):
    """Adapters send every definition in this projection, in order."""
    definitions = tuple(tools)
    names = tuple(t.name for t in definitions)
    if len(set(names)) != len(names):
        raise ModelCompatibilityError("Duplicate function name.")
    if not names and (isinstance(choice, RequiredChoice) or choice == "required"):
        raise ModelCompatibilityError("Required tool_choice has no available tools.")
    if isinstance(choice, NamedFunction):
        if choice.name not in names:
            raise ModelCompatibilityError("Named tool_choice is not exposed.")
        return definitions, (choice.name,)
    return definitions, () if choice == "none" else names


def function_fields(tools, choice, *, responses):
    definitions, _ = resolve_functions(tools, choice)
    if not definitions:
        if choice is not None:
            raise ModelProtocolError("tool_choice requires tool definitions")
        return {}
    fields = {
        "tools": [
            dict(type="function", strict=False, **t.model_dump())
            if responses
            else dict(type="function", function=t.model_dump())
            for t in definitions
        ]
    }
    if isinstance(choice, NamedFunction):
        choice = (
            choice.model_dump()
            if responses
            else dict(type="function", function=dict(name=choice.name))
        )
    elif isinstance(choice, RequiredChoice):
        choice = "required"
    if choice is not None:
        fields["tool_choice"] = choice
    return fields


# Observe the last adapter projection without putting executable objects into
# ModelContext. Custom clients without a wire adapter use the context snapshot.
_on_functions = ContextVar("function_projection", default=None)


@contextmanager
def observe_functions(callback, choice=None):
    token = _on_functions.set((callback, choice))
    try:
        yield
    finally:
        _on_functions.reset(token)


def bind_functions(request, *, messages=False):
    observer = _on_functions.get()
    if observer is None:
        return
    observe, expected = observer
    tools = []
    for field in request.get("tools", ()):
        if messages:
            if set(field) != {"name", "description", "input_schema"}:
                raise ModelCompatibilityError("Unexpected Messages tool.")
            tools.append(
                ToolDefinition(
                    name=field["name"],
                    description=field["description"],
                    parameters=field["input_schema"],
                )
            )
            continue
        if field.get("type") != "function":
            raise ModelCompatibilityError("Unexpected non-function tool.")
        spec = field.get("function", field)
        tools.append(
            ToolDefinition(
                name=spec["name"],
                description=spec["description"],
                parameters=spec["parameters"],
            )
        )
    choice = request.get("tool_choice")
    if messages and choice is not None:
        kind = choice["type"]
        choice = (
            NamedFunction(name=choice["name"])
            if kind == "tool"
            else {"any": "required", "auto": "auto", "none": "none"}[kind]
        )
    if isinstance(choice, dict):
        choice = NamedFunction(name=choice.get("function", choice)["name"])
    if isinstance(expected, RequiredChoice) and choice != "required":
        raise ModelCompatibilityError("Adapter dropped required tool_choice.")
    if isinstance(expected, NamedFunction) and choice != expected:
        raise ModelCompatibilityError("Adapter changed named tool_choice.")
    observe(*resolve_functions(tools, choice))
