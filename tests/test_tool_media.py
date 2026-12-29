"""Result-scoped media survives duplicate provider IDs and history rebuilds."""

import base64
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.extended_openai_conversation.entity import (
    ExtendedOpenAIBaseLLMEntity,
    MCPAgentContext,
    _convert_content_to_param,
    _extract_mcp_media_content,
    _make_tool_result_content,
    _RequestTokenUsage,
    _ToolResultMedia,
)
from custom_components.extended_openai_conversation.runtime import OpenAIServiceRuntime
from homeassistant.components import conversation
from homeassistant.helpers import llm


def _mcp_result(label, kind):
    content = [{"type": "text", "text": label}]
    if kind != "text":
        content.append(
            {
                "type": kind,
                "mimeType": "image/png" if kind == "image" else "audio/wav",
                "data": base64.b64encode(label.encode()).decode(),
            }
        )
    return {"content": content, "is_error": False}


def _native_parts(messages):
    return [
        part
        for message in messages
        if message["role"] == "user" and isinstance(message.get("content"), list)
        for part in message["content"]
        if part["type"] != "text"
    ]


def test_result_media_tracks_objects_through_moves_replacement_and_removal():
    """Moving or replacing retained results cannot move media to their neighbours."""
    registry = _ToolResultMedia()
    results = []
    parts = []
    for label, kind in (("first", "image"), ("second", "audio"), ("third", "text")):
        data, media = _extract_mcp_media_content(_mcp_result(label, kind))
        result = _make_tool_result_content("agent", "", "mcp", {"result": data})
        results.append(result)
        parts.append(media)
        registry.add(result, media)

    # Compaction can move a retained object to a position previously occupied by
    # another result, or remove its neighbour entirely.
    contents = [results[2], results[1]]
    registry.retain(contents)
    assert registry.get(results[0]) == []
    assert (
        _native_parts(_convert_content_to_param(contents, tool_media_parts=registry))
        == parts[1]
    )

    replacement = _make_tool_result_content("agent", "", "mcp", {"result": "page"})
    registry.replace(results[1], replacement)
    assert registry.get(results[1]) == []
    contents[1] = replacement
    registry.retain(contents)
    assert (
        _native_parts(_convert_content_to_param(contents, tool_media_parts=registry))
        == parts[1]
    )
    registry.retain([results[2]])
    assert registry.get(replacement) == []


async def test_intra_turn_compaction_keeps_only_retained_result_media():
    """Actual intra-turn reduction moves the newest result without losing its media."""
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entity_id = "conversation.test"
    entity.subentry = MagicMock(data={"context_truncate_strategy": ["compact"]})
    entity._compaction_max_tokens = MagicMock(return_value=500)
    entity._summarize_compaction_groups = AsyncMock(
        return_value=("Summary", "Earlier capture")
    )
    chat_log = MagicMock()
    chat_log.content = [
        conversation.SystemContent(content="Help the user."),
        conversation.UserContent(content="Capture both sources."),
    ]
    registry = _ToolResultMedia()
    results = []
    for label, kind in (("first", "image"), ("second", "audio")):
        chat_log.content.append(
            conversation.AssistantContent(
                agent_id=entity.entity_id,
                tool_calls=[
                    llm.ToolInput(id="", tool_name="mcp", tool_args={}, external=True)
                ],
            )
        )
        data, media = _extract_mcp_media_content(_mcp_result(label, kind))
        result = _make_tool_result_content(
            entity.entity_id, "", "mcp", {"result": data}
        )
        registry.add(result, media)
        results.append(result)
        chat_log.content.append(result)

    assert await entity._reduce_intra_turn_history(
        chat_log, _RequestTokenUsage(prompt_tokens=10000)
    )
    assert any(content is results[1] for content in chat_log.content)
    assert not any(content is results[0] for content in chat_log.content)
    registry.retain(chat_log.content)
    assert registry.get(results[0]) == []
    assert _native_parts(
        _convert_content_to_param(chat_log.content, tool_media_parts=registry)
    ) == registry.get(results[1])


def _provider_stream(calls, call_id):
    """Build a provider stream; None deliberately models an omitted call ID."""

    async def chunks():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="tool_calls" if calls else "stop",
                    delta=SimpleNamespace(
                        content=None if calls else "Done",
                        tool_calls=[
                            SimpleNamespace(
                                index=index,
                                id=call_id,
                                function=SimpleNamespace(
                                    name="mcp", arguments=json.dumps({"sample": sample})
                                ),
                            )
                            for index, sample in enumerate(calls)
                        ],
                    ),
                )
            ],
            usage=None,
        )

    return chunks()


@pytest.mark.parametrize("call_id", ["repeated", None])
@pytest.mark.parametrize("same_batch", [False, True])
@pytest.mark.parametrize(
    "kinds",
    [("image", "image"), ("image", "audio"), ("image", "text"), ("text", "image")],
)
@pytest.mark.parametrize("shorten_ids", [False, True])
@pytest.mark.parametrize("paginate", [False, True])
async def test_chat_loop_media_is_bound_to_each_result(
    hass, call_id, same_batch, kinds, shorten_ids, paginate
):
    """Real extraction and streaming keep media isolated across calls and rebuilds."""
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity.entry = MagicMock(entry_id="entry", data={})
    entity.entry.runtime_data = OpenAIServiceRuntime(MagicMock())
    entity.subentry = MagicMock(
        subentry_id="agent",
        data={
            "shorten_tool_call_id": shorten_ids,
            "tool_result_pagination": paginate,
            "tool_result_page_tokens": 1000,
            "context_threshold": 30000,
            "max_tokens": 500,
        },
    )
    entity._unsupported_params = {}
    entity._async_recall_embedding_memories = AsyncMock(return_value=([], []))
    entity._truncate_message_history = AsyncMock(return_value=False)
    # Old text-only history must never acquire media from a new matching ID.
    chat_log = MagicMock(conversation_id="conversation", unresponded_tool_results=True)
    chat_log.content = [
        conversation.SystemContent(content="Help the user."),
        _make_tool_result_content(
            "agent", call_id or "", "mcp", {"result": "old text"}
        ),
        conversation.UserContent(content="Capture both sources."),
    ]
    chat_log.async_add_assistant_content_without_tools.side_effect = (
        chat_log.content.append
    )

    async def add_stream(agent_id, stream):
        async for delta in stream:
            if calls := delta.get("tool_calls"):
                content = conversation.AssistantContent(
                    agent_id=agent_id, tool_calls=calls
                )
                chat_log.content.append(content)
                yield content
            elif delta.get("content"):
                chat_log.unresponded_tool_results = False

    chat_log.async_add_delta_content_stream = add_stream
    batches = [[0, 1], []] if same_batch else [[0], [1], []]
    requests = []

    async def complete(*args, **kwargs):
        requests.append(deepcopy(kwargs["messages"]))
        return _provider_stream(batches.pop(0), call_id)

    returned = []

    async def execute(hass, config, arguments, *args):
        index = arguments["sample"]
        result = _mcp_result(str(index), kinds[index])
        # Force pagination to replace each history result object, including on
        # the rebuild before the final (text-only) response.
        if paginate:
            result["content"][0]["text"] += " large report" * 1500
        returned.append(result)
        return result

    function = MagicMock(execute=AsyncMock(side_effect=execute))
    tool = {
        "spec": {"name": "mcp", "parameters": {"type": "object"}},
        "function": {"type": "mcp"},
    }
    with (
        patch(
            "custom_components.extended_openai_conversation.entity.async_create_chat_completion",
            side_effect=complete,
        ),
        patch(
            "custom_components.extended_openai_conversation.entity.get_function",
            return_value=function,
        ),
    ):
        await entity._async_handle_chat_log(
            chat_log, [tool], [], mcp_context=MCPAgentContext()
        )

    expected = [
        part for result in returned for part in _extract_mcp_media_content(result)[1]
    ]
    assert len(requests) == (2 if same_batch else 3)
    assert _native_parts(requests[0]) == []
    if not same_batch:
        assert _native_parts(requests[1]) == _extract_mcp_media_content(returned[0])[1]
    assert _native_parts(requests[-1]) == expected
    # A new turn has no media registry from this invocation.
    assert _native_parts(_convert_content_to_param(chat_log.content)) == []
