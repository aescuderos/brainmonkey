"""Compact model context while leaving original messages available for archival."""

import json


TRIGGER_BYTES = 8500
TARGET_BYTES = 5300
SUMMARY_BYTES = 2400
CHUNK_BYTES = 3500
MAX_CHUNKS = 24
SUMMARY_PREFIX = "Automatic summary of earlier context (may be incomplete):\n"


def size(messages):
    cleaned = [{key: value for key, value in item.items() if key != "thinking"} for item in messages]
    return len(json.dumps(cleaned, ensure_ascii=False).encode("utf-8"))


def chunks(text):
    part = []
    length = 0
    for char in text:
        width = len(char.encode("utf-8"))
        if part and length + width > CHUNK_BYTES:
            yield "".join(part)
            part, length = [], 0
        part.append(char)
        length += width
    if part:
        yield "".join(part)


def compact(messages, summarize, notify):
    if size(messages) <= TRIGGER_BYTES:
        return messages, []
    latest_user = next((i for i in range(len(messages) - 1, -1, -1)
                        if messages[i].get("role") == "user"), None)
    groups = []
    index = 0
    while index < len(messages):
        end = index + 1
        message = messages[index]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            while end < len(messages) and messages[end].get("role") == "tool":
                end += 1
            complete = end - index - 1 >= len(message["tool_calls"])
        else:
            complete = message.get("role") != "tool"
        removable = complete and message.get("role") != "system" and index != latest_user
        groups.append((index, end, removable))
        index = end
    removed_indices = set()
    for start, end, removable in groups:
        if removable:
            removed_indices.update(range(start, end))
        remaining = [message for i, message in enumerate(messages) if i not in removed_indices]
        if removed_indices and size(remaining) <= TARGET_BYTES:
            break
    if not removed_indices or size(remaining) + SUMMARY_BYTES > TRIGGER_BYTES:
        raise ValueError("The current message or tools exceed the available context; shorten the request.")

    removed = [message for i, message in enumerate(messages) if i in removed_indices]
    # Thinking is stored separately in the transcript, not needed in a context summary.
    source = [{key: value for key, value in item.items() if key != "thinking"} for item in removed]
    batches = list(chunks(json.dumps(source, ensure_ascii=False)))
    if len(batches) > MAX_CHUNKS:
        raise ValueError("The history is too large to compact at once; it remains saved.")
    summary = ""
    for number, batch in enumerate(batches, 1):
        notify(number, len(batches))
        summary = summarize(summary, batch).strip()
        if not summary:
            raise ValueError("Ollama returned an empty summary; the history was not changed.")
        if len(summary.encode("utf-8")) > SUMMARY_BYTES:
            raise ValueError("The summary exceeds the compaction limit; the history was not changed.")
    first = min(removed_indices)
    result = []
    for i, message in enumerate(messages):
        if i == first:
            result.append({"role": "assistant", "content": SUMMARY_PREFIX + summary})
        if i not in removed_indices:
            result.append(message)
    if size(result) > TRIGGER_BYTES:
        raise ValueError("The summary does not fit in the context; the history was not changed.")
    return result, removed
