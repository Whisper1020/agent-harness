import asyncio
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import get_type_hints

from pydantic import BaseModel, ValidationError, create_model

from agent_harness.core.messages import TextBlock
from agent_harness.core.tool_types import ExposureMode, ToolDefinition

from .context import ToolContext
from .errors import (
    ToolDefinitionError,
    ToolTimeoutError,
    ToolUncertainError,
    ToolValidationError,
)
from .result import ToolResult
from .validation import (
    ArgumentValidator,
    JsonSchemaValidator,
    PydanticValidator,
    ToolArgs,
    ValidatedArguments,
)

ToolHandler = Callable[[ValidatedArguments, ToolContext], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class _Signature:
    signature: inspect.Signature
    hints: dict
    context_name: str | None
    fields: dict[str, inspect.Parameter]

    @classmethod
    def read(cls, func, *, allow_kwargs=False):
        if (
            not inspect.isfunction(func)
            or inspect.isgeneratorfunction(func)
            or inspect.isasyncgenfunction(func)
        ):
            raise ToolDefinitionError(
                "Expected an ordinary function or async function."
            )
        signature = inspect.signature(func)
        try:
            hints = get_type_hints(func, include_extras=True)
        except (NameError, TypeError) as exc:
            raise ToolDefinitionError("Cannot resolve tool annotations.") from exc
        fields = {}
        context_name = None
        for name, parameter in signature.parameters.items():
            if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.VAR_POSITIONAL):
                raise ToolDefinitionError(
                    "Tool parameters must accept keyword arguments."
                )
            if parameter.kind == parameter.VAR_KEYWORD:
                if allow_kwargs and hints.get(name) is not ToolContext:
                    continue
                raise ToolDefinitionError("Unexpected variadic keyword parameter.")
            if hints.get(name) is ToolContext:
                if context_name is not None:
                    raise ToolDefinitionError(
                        "Only one context parameter can be injected."
                    )
                context_name = name
            else:
                fields[name] = parameter
        return cls(signature, hints, context_name, fields)


@dataclass(frozen=True, slots=True)
class _SchemaArguments:
    schema: JsonSchemaValidator
    signature: inspect.Signature
    context_name: str | None

    def validate(self, arguments):
        validated = self.schema.validate(arguments)
        kwargs = dict(validated)
        if self.context_name is not None:
            kwargs[self.context_name] = None
        try:
            self.signature.bind(**kwargs)
        except TypeError:
            raise ToolValidationError(
                "Arguments do not bind to the tool signature."
            ) from None
        return validated


@dataclass(frozen=True, slots=True)
class Tool:
    _declaration: bytes
    validator: ArgumentValidator
    handler: ToolHandler
    context_name: str | None
    external_source: str | None = None
    available: Callable[[], bool] | None = None

    exposure: ExposureMode = "direct"
    source: str = "sdk"
    original_name: str | None = None
    server_name: str | None = None
    search_aliases: tuple[str, ...] = ()

    def with_search_aliases(self, *aliases: str):
        """Set public local search hints without changing the wire schema."""
        return replace(self, search_aliases=aliases)

    def __post_init__(self):
        if (
            not isinstance(self.search_aliases, tuple)
            or len(self.search_aliases) > 8
            or any(
                not isinstance(x, str) or not x.strip() or len(x) > 64
                for x in self.search_aliases
            )
        ):
            raise ToolDefinitionError("Expected up to eight short search aliases.")
        if self.exposure not in ("direct", "deferred", "hidden"):
            raise ToolDefinitionError("Invalid exposure mode.")

    def with_exposure(self, mode: ExposureMode):
        return replace(self, exposure=mode)

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition.model_validate_json(self._declaration)

    @classmethod
    def _build(cls, name, description, schema, validator, func, spec, kwargs_for):
        try:
            definition = ToolDefinition(
                name=name, description=description, parameters=schema
            )
        except ValidationError as exc:
            raise ToolDefinitionError("Invalid tool declaration.") from exc
        if spec.context_name in schema.get(
            "properties", {}
        ) or spec.context_name in schema.get("required", []):
            raise ToolDefinitionError("Context parameter conflicts with input schema.")
        is_async = inspect.iscoroutinefunction(func)

        async def invoke(arguments, context):
            kwargs = kwargs_for(arguments)
            if spec.context_name is not None:
                kwargs[spec.context_name] = context
            try:
                if is_async:
                    return await func(**kwargs)
                if not context.subagent:
                    return await asyncio.to_thread(func, **kwargs)
                # Cancelling to_thread only cancels the waiter. Drain synchronous
                # read-only work before a child releases its concurrency slot.
                worker = asyncio.create_task(asyncio.to_thread(func, **kwargs))
                try:
                    return await asyncio.shield(worker)
                except asyncio.CancelledError:
                    while not worker.done():
                        try:
                            await asyncio.wait({worker})
                        except asyncio.CancelledError:
                            continue
                    if not worker.cancelled():
                        worker.exception()
                    raise
            except (ToolTimeoutError, ToolUncertainError):
                raise
            except Exception:
                # Only exceptions from the user's function become business failures.
                return ToolResult(
                    content=[TextBlock(text="Tool execution failed.")],
                    details={"error_code": "execution_error"},
                    is_error=True,
                )

        return cls(
            definition.model_dump_json().encode(), validator, invoke, spec.context_name
        )

    @classmethod
    def from_schema(cls, *, name, description, parameters, handler):
        validator = JsonSchemaValidator(parameters)
        spec = _Signature.read(handler, allow_kwargs=True)
        properties = parameters.get("properties", {})
        variadic = any(
            p.kind == p.VAR_KEYWORD for p in spec.signature.parameters.values()
        )
        declared = properties.keys() | set(parameters.get("required", []))
        if not variadic and declared - spec.fields.keys():
            raise ToolDefinitionError("A declared property has no handler parameter.")
        for key, p in spec.fields.items():
            if p.default is p.empty and key not in parameters.get("required", []):
                raise ToolDefinitionError(
                    "Required handler parameters must be required by the schema."
                )
        return cls._build(
            name,
            description,
            parameters,
            _SchemaArguments(validator, spec.signature, spec.context_name),
            handler,
            spec,
            dict,
        )

    @classmethod
    def from_model(cls, *, name, description, args_model, handler):
        if not isinstance(args_model, type) or not issubclass(args_model, BaseModel):
            raise ToolDefinitionError("Expected a Pydantic parameter model.")
        spec = _Signature.read(handler)
        if len(spec.fields) != 1:
            raise ToolDefinitionError("Handler must accept one argument model.")
        key = next(iter(spec.fields))
        if key in spec.hints and spec.hints[key] is not args_model:
            raise ToolDefinitionError("Handler annotation must match args_model.")
        if spec.context_name in args_model.model_fields:
            raise ToolDefinitionError("Argument field conflicts with injected context.")
        return cls._from_fields(
            name, description, args_model, handler, spec, lambda args: {key: args}
        )

    @classmethod
    def _from_fields(cls, name, description, model, func, spec, kwargs_for):
        try:
            schema = model.model_json_schema()
        except (ValueError, TypeError) as exc:
            raise ToolDefinitionError(
                "Argument model cannot produce a JSON schema."
            ) from exc
        return cls._build(
            name, description, schema, PydanticValidator(model), func, spec, kwargs_for
        )


def tool(func=None, *, name=None, description=None, exposure: ExposureMode = "direct"):
    def decorate(original):
        spec = _Signature.read(original)
        fields = {}
        for key, parameter in spec.fields.items():
            if key not in spec.hints:
                raise ToolDefinitionError(f"Missing annotation for {key}.")
            fields[key] = (
                spec.hints[key],
                ... if parameter.default is parameter.empty else parameter.default,
            )
        try:
            model = create_model(
                f"{original.__name__}Args", __base__=ToolArgs, **fields
            )
        except (TypeError, ValueError) as exc:
            raise ToolDefinitionError(
                "Unsupported tool parameter declaration."
            ) from exc
        if fields.keys() != model.model_fields.keys():
            raise ToolDefinitionError("Unsupported parameter name.")

        def unpack(args):
            return {key: getattr(args, key) for key in fields}

        return Tool._from_fields(
            original.__name__ if name is None else name,
            (inspect.getdoc(original) or "") if description is None else description,
            model,
            original,
            spec,
            unpack,
        ).with_exposure(exposure)

    return decorate if func is None else decorate(func)
