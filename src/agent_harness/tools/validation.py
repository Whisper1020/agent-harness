import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Protocol

from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from .errors import ToolDefinitionError, ToolValidationError

ValidatedArguments = dict[str, JsonValue] | BaseModel
_json_value = TypeAdapter(JsonValue)


def json_text(value: object) -> str:
    # Check Python types first: json.dumps alone accepts tuples and non-string keys.
    _json_value.validate_python(value, strict=True)
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def argument_snapshot(value):
    """Mirror validated fields, including defaults hidden by output serializers."""
    if isinstance(value, BaseModel):
        value = dict(value)
    if isinstance(value, dict):
        return {k: argument_snapshot(v) for k, v in value.items()}
    if isinstance(value, list):
        return [argument_snapshot(v) for v in value]
    if isinstance(value, tuple):
        return tuple(argument_snapshot(v) for v in value)
    return value


class ToolArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_default=True)


class ArgumentValidator(Protocol):
    def validate(self, arguments: dict[str, JsonValue]) -> ValidatedArguments: ...


def _wire(arguments):
    try:
        if not isinstance(arguments, dict):
            raise ValueError
        return json_text(arguments)
    except (ValueError, TypeError, RecursionError):
        raise ToolValidationError("Expected a finite JSON object.") from None


@dataclass(frozen=True, slots=True)
class PydanticValidator:
    model: type[BaseModel]

    def validate(self, arguments: dict[str, JsonValue]) -> BaseModel:
        wire = _wire(arguments)
        try:
            return self.model.model_validate_json(wire)
        except ValidationError as exc:
            # Only report field names belonging to the trusted model.
            loc = exc.errors(include_input=False, include_context=False)[0]["loc"]
            field = loc[0] if loc and loc[0] in self.model.model_fields else None
            raise ToolValidationError(
                f"Invalid value for {field}." if field else "Invalid tool arguments."
            ) from None


class JsonSchemaValidator:
    def __init__(self, parameters):
        schema = deepcopy(parameters)
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ToolDefinitionError("Expected an object parameter schema.")
        try:
            Draft202012Validator.check_schema(schema)
            resource = DRAFT202012.create_resource(schema)
            registry = Registry()
            resolver = registry.resolver_with_root(resource)
            pending = [resource]
            checked = set()
            while pending:
                current = pending.pop()
                node = current.contents
                if id(node) in checked:
                    continue
                checked.add(id(node))
                if isinstance(node, dict):
                    dialect = Draft202012Validator.META_SCHEMA["$id"]
                    if (
                        (current is not resource and "$id" in node)
                        or "$dynamicRef" in node
                        or node.get("$schema", dialect).rstrip("#") != dialect
                    ):
                        raise ToolDefinitionError(
                            "Only single-document Draft 2020-12 schemas are supported."
                        )
                    if "$ref" in node:
                        ref = node["$ref"]
                        if not ref.startswith("#"):
                            raise ToolDefinitionError(
                                "External schema references are unsupported."
                            )
                        target = resolver.lookup(ref).contents
                        if id(target) not in checked:
                            Draft202012Validator.check_schema(target)
                            pending.append(DRAFT202012.create_resource(target))
                    pending.extend(current.subresources())
            self._validator = Draft202012Validator(schema, registry=registry)
        except (SchemaError, Unresolvable, ValueError, KeyError) as exc:
            raise ToolDefinitionError(
                "Invalid schema or unresolved local reference."
            ) from exc

    def validate(self, arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
        data = json.loads(_wire(arguments))
        try:
            error = next(self._validator.iter_errors(data), None)
        except (RecursionError, Unresolvable):
            raise ToolValidationError(
                "Unresolvable or recursive schema constraint."
            ) from None
        if error is not None:
            raise ToolValidationError(
                f"Arguments violate the {error.validator} schema constraint."
            )
        return data
