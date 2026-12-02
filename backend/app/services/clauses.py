"""合同正文的条款解析与定位工具。

修订建议必须绑定“实际文本版本 + 条文位置”，因此这里统一处理条款编号、
正文拆分和文本归一化，避免各模块各自用字符串包含关系猜位置。
"""
from __future__ import annotations

import re
from typing import Any

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100}


def _cn_to_int(text: str) -> int | None:
    """把「七」「十一」「二十一」等常见中文数字转换为整数。"""
    text = text.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    total = 0
    current = 0
    for char in text:
        if char in _CN_DIGITS:
            current = _CN_DIGITS[char]
        elif char in _CN_UNITS:
            unit = _CN_UNITS[char]
            total += (current or 1) * unit
            current = 0
        else:
            return None
    return total + current


def clause_number(position: Any) -> int | None:
    """从「第7条」「第七条」等位置描述中取出条款序号。"""
    if position is None:
        return None
    match = re.search(r"第\s*([0-9一二三四五六七八九十百零〇两]+)\s*条", str(position))
    if match:
        return _cn_to_int(match.group(1))
    return None


def clause_key(position: Any) -> str:
    """把条款位置归一化成「第N条」，无法识别时保留原文。"""
    number = clause_number(position)
    if number is not None:
        return f"第{number}条"
    return str(position or "").strip()


def normalize_text(text: Any) -> str:
    """去除空白差异，供原文一致性比较使用。"""
    return re.sub(r"\s+", "", str(text or ""))


_HEADING = re.compile(
    r"^\s*第\s*([0-9一二三四五六七八九十百零〇两]+)\s*条\s*[、.．:：]?\s*(.*)$"
)


def parse_body(text: str) -> list[dict[str, str]]:
    """把合同正文拆成按条文位置排列的条款列表。

    支持「第7条 违约责任」单独成行，也支持「第7条：……正文……」同行。
    """
    clauses: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        match = _HEADING.match(line)
        if match:
            if current is not None:
                _finish_clause(current)
                clauses.append(current)
            position = clause_key(f"第{match.group(1)}条")
            rest = match.group(2).strip()
            current = {"位置": position, "标题": rest, "原文": ""}
            # 标题行里已经带了正文（用冒号分隔）时，冒号后算原文。
            if "：" in rest or ":" in rest:
                title, body = re.split(r"[：:]", rest, maxsplit=1)
                current["标题"] = title.strip()
                current["原文"] = body.strip()
            continue
        if current is not None and line:
            current["原文"] = (
                f"{current['原文']}\n{line}".strip() if current["原文"] else line
            )
    if current is not None:
        _finish_clause(current)
        clauses.append(current)
    # 没有任何条款编号时，保留整段文本作为「全文」，避免静默丢内容。
    if not clauses and isinstance(text, str) and text.strip():
        clauses.append({"位置": "全文", "标题": "", "原文": text.strip()})
    return clauses


def _finish_clause(clause: dict[str, str]) -> None:
    """标题行只有标题没有正文时，把标题当作正文的唯一来源。"""
    if not clause.get("原文") and clause.get("标题"):
        title = clause["标题"]
        # 短标题（如「违约责任」「担保条款」）保留为标题；
        # 带句读或很长的内容说明标题行就是正文本身。
        is_heading_only = len(title) <= 12 and not re.search(r"[。；;，,]", title)
        if not is_heading_only:
            clause["原文"] = title
            clause["标题"] = ""


def normalize_clauses(value: Any) -> list[dict[str, str]]:
    """把正文文本或条款数组统一成 [{位置, 标题, 原文}]。"""
    if isinstance(value, str):
        return parse_body(value)
    clauses: list[dict[str, str]] = []
    for item in value or []:
        if isinstance(item, str):
            parsed = parse_body(item)
            clauses.extend(parsed)
            continue
        if not isinstance(item, dict):
            continue
        position = clause_key(item.get("位置") or item.get("条款位置") or "")
        clauses.append(
            {
                "位置": position,
                "标题": str(item.get("标题") or ""),
                "原文": str(item.get("原文") or item.get("内容") or ""),
            }
        )
    return clauses


def render_body(clauses: list[dict[str, str]]) -> str:
    """把条款列表渲染回可读正文。"""
    lines: list[str] = []
    for clause in clauses:
        heading = clause.get("位置", "")
        if clause.get("标题"):
            heading = f"{heading} {clause['标题']}".strip()
        lines.append(heading)
        if clause.get("原文"):
            lines.append(clause["原文"])
    return "\n".join(lines)


def find_clause(
    clauses: list[dict[str, str]], position: Any
) -> dict[str, str] | None:
    """按归一化条款位置查找条文。"""
    target = clause_key(position)
    for clause in clauses:
        if clause_key(clause.get("位置")) == target:
            return clause
    return None


def clause_text(clauses: list[dict[str, str]], position: Any) -> str:
    clause = find_clause(clauses, position)
    return str(clause.get("原文", "")) if clause else ""
