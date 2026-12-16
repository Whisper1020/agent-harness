"""Local topic hints. Only explicit, single-valued forms can form a conflict key."""

import re
import unicodedata


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split()).strip(
        " .。!"
    )


def assignment(text):
    value = normalize(text)
    value = re.sub(r"^(?:更正:|correction:)\s*", "", value)
    value = re.sub(
        r"^(?:(?:当前|这个|本|该)?(?:项目|工程|工作区)的?|(?:this |the |our )?(?:project|workspace)\b)\s*",
        "",
        value,
    )
    value = value.split(",")[0].strip()
    value = re.sub(
        r"^(?:统一|默认|固定|长期|始终|一律|always |normally )*(?:使用|采用|uses? )\s*",
        "",
        value,
    )
    m = re.fullmatch(
        r"([a-z][a-z0-9_+-]{0,32})\s+(?:(?:version|版本)\s*(?:为|是|is)?\s*)?v?(\d+(?:\.\d+){1,3})",
        value,
    )
    if m:
        return m[1] + " 版本", m[2]
    m = re.fullmatch(r"(.{1,80})\s*作为(.{2,32})", value)
    if m:
        return m[2].strip(), m[1].strip()
    m = re.fullmatch(
        r"(.{1,40}?)(?:固定|默认|统一)?(?:是|为|叫|使用|采用| is | uses? |:)\s*(.{1,80})",
        value,
    )
    if m:
        topic = m[1].strip()
        if topic and not re.search(r"每次|必须|之前|后续|always|must", topic):
            return topic, m[2].strip()
    return None


def subject(text):
    pair = assignment(text)
    return pair[0] if pair else text.strip()[:64]


def incompatible(pair, record):
    old = assignment(record["content"])
    if old and pair[0] == old[0]:
        return pair[1] != old[1]
    return normalize(record["subject"]) == pair[0] and pair[1] != normalize(
        record["content"]
    )
