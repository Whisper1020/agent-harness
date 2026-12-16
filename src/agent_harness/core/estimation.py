import re


def count_text(text):
    # Words, whitespace runs, individual punctuation and non-ASCII characters.
    return sum(
        (len(token) + 3) // 4
        if token.isascii()
        else max(1, (len(token.encode(errors="replace")) + 2) // 3)
        for token in re.findall(r"[A-Za-z0-9]+|[ \t]+|[^\x00-\x7f]|.", text, re.DOTALL)
    )


def reference_cost(text):
    # Include the extra request role and delimiters, like estimate_message.
    import json

    return (
        4
        + count_text(
            json.dumps(
                {"role": "user", "content": text},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        if text
        else 0
    )


def estimate_tool(definition):
    return 8 + count_text(definition.model_dump_json(exclude_none=True))
