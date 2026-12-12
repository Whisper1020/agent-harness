from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from agent_harness.core.messages import AssistantMessage


class StreamStartEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["stream_start"] = "stream_start"
    message_id: str


class TextDeltaEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text_delta"] = "text_delta"
    content_index: NonNegativeInt
    delta: str


class ToolCallDeltaEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["tool_call_delta"] = "tool_call_delta"
    content_index: NonNegativeInt
    tool_call_id: str | None = None
    tool_name: str | None = None
    arguments_delta: str = ""


class StreamDoneEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["stream_done"] = "stream_done"
    message: AssistantMessage


ModelStreamEvent = Annotated[
    StreamStartEvent | TextDeltaEvent | ToolCallDeltaEvent | StreamDoneEvent,
    Field(discriminator="type"),
]
