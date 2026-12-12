from agent_harness.core.messages import AssistantMessage, TextBlock, ToolCallBlock
from agent_harness.llm.errors import ModelProtocolError
from agent_harness.llm.history import validate_tool_history
from agent_harness.tools import ToolResult, to_tool_result_message

from .context import AgentToolResultMessage, default_convert_to_llm
from .errors import AgentRecoveryError


def recovery_messages(history, batch, acknowledge):
    if batch.uncertain_call_id is not None and acknowledge is not True:
        raise AgentRecoveryError("Confirm uncertain execution before recovery.")
    if not 0 <= batch.assistant_index < len(history):
        raise AgentRecoveryError("Missing interrupted assistant message.")
    assistant = history[batch.assistant_index]
    if (
        not isinstance(assistant, AssistantMessage)
        or assistant.id != batch.assistant_id
    ):
        raise AgentRecoveryError("Interrupted message no longer matches history.")
    calls = [b for b in assistant.content if isinstance(b, ToolCallBlock)]
    completed = history[batch.assistant_index + 1 :]
    if len(completed) > len(calls) or any(
        not isinstance(m, AgentToolResultMessage)
        or (m.message.tool_call_id, m.message.tool_name) != (c.id, c.name)
        for c, m in zip(calls, completed)
    ):
        raise AgentRecoveryError("Committed results disagree with interrupted batch.")
    missing = calls[len(completed) :]
    expected = (
        (batch.uncertain_call_id,) if batch.uncertain_call_id is not None else ()
    ) + batch.unstarted_call_ids
    if tuple(c.id for c in missing) != expected:
        raise AgentRecoveryError("Unresolved call IDs disagree with history.")
    additions = []
    for call in missing:
        if call.id == batch.uncertain_call_id:
            code = "execution_unknown"
            text = "Tool execution was interrupted. Its final state is unknown. Verify external state before attempting it again."
        else:
            code = "not_executed"
            text = "This tool call was not executed because the run was interrupted."
        result = ToolResult(
            content=[TextBlock(text=text)],
            details={"error_code": code, "source": "runtime_recovery"},
            is_error=True,
        )
        additions.append(
            AgentToolResultMessage(
                message=to_tool_result_message(call, result), details=result.details
            )
        )
    try:
        validate_tool_history(default_convert_to_llm(history + additions))
    except ModelProtocolError:
        raise AgentRecoveryError("Recovered history would be inconsistent.") from None
    return additions
