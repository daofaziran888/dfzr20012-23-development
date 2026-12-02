"""第 7 / 11 条回执场景的共享搭台工具。

场景固定为：
- 合同「2026年度软件开发服务合同」，已登记 v1（12%）和 v2（20%）正文；
- 两条互斥的修正建议改第 7 条赔偿句；一条外聘意见来源的独立建议改第 11 条；
- 第 11 条建议的源版本仍是 v2，第 7 条的两条建议里有一条来自仍在更新的旧报告。
"""
from __future__ import annotations

from typing import Any

from app.services.revision_receipt import RevisionReceiptService

CONTRACT = "2026年度软件开发服务合同"

BODY_V2 = """第7条 违约责任
甲方违约的，按合同总额的20%向乙方支付违约金。

第11条 保密义务
双方对履约中知悉的商业秘密承担保密义务，保密期限为三年。"""

BODY_V3 = """第7条 违约责任
甲方违约的，按合同总额的10%向乙方支付违约金。

第11条 保密义务
双方对履约中知悉的商业秘密承担保密义务，保密期限为两年。"""

# 把第 7 条写成被排除的 15% 版本，用于验证不能组合成“都已批准”的正文。
BODY_V3_EXCLUDED = BODY_V3.replace("10%", "15%")

CLAUSE_7 = "甲方违约的，按合同总额的20%向乙方支付违约金。"
CLAUSE_11 = "双方对履约中知悉的商业秘密承担保密义务，保密期限为三年。"
REPLACE_7_10 = "甲方违约的，按合同总额的10%向乙方支付违约金。"
REPLACE_7_15 = "甲方违约的，按合同总额的15%向乙方支付违约金。"
REPLACE_11 = "双方对履约中知悉的商业秘密承担保密义务，保密期限为两年。"


def _next_id(module: str) -> int:
    from app.store import store

    return max((int(row.get("id", 0)) for row in store.rows(module)), default=0) + 1


def _append(module: str, row: dict[str, Any]) -> dict[str, Any]:
    from app.store import store

    with store.edit(module):
        store.rows(module).append(row)
    return row


def make_source_opinion(code: str = "EXTE-9001") -> dict[str, Any]:
    row = {
        "id": _next_id("external_opinion"), "律所名称": "北京正和法律事务所",
        "出具日期": "2026-11-01",
        "法律意见": "保密期限过长，建议缩短至两年", "引用条款": "第11条",
        "登记编号": code, "负责人": "张法务", "生效版本": "v2",
        "备注说明": "", "status": "已确认", "pending": False, "abnormal": False,
    }
    return _append("external_opinion", row)


def make_suggestion(
    *,
    code: str,
    position: str,
    replacement: str,
    source_type: str,
    source_code: str,
    source_id: int | None = None,
    source_version: str = "v2",
    quote: str = "",
    contract: str = CONTRACT,
) -> dict[str, Any]:
    row = {
        "id": _next_id("replacement"), "原文摘录": position, "风险说明": f"{position} 风险",
        "修正方案": replacement, "增补条款": "", "登记编号": code,
        "负责人": "张法务", "生效版本": source_version, "备注说明": quote,
        "status": "草稿", "pending": True, "abnormal": False,
        "条文位置": position, "源版本": source_version, "关联合同": contract,
        "来源类型": source_type, "来源编号": source_code,
        "来源记录编号": source_id, "替换文本": replacement,
    }
    return _append("replacement", row)


def make_risk_source(
    *,
    code: str,
    position: str,
    resolution: str,
    contract: str = CONTRACT,
    source_version: str = "v2",
    status: str = "已确认",
) -> dict[str, Any]:
    row = {
        "id": _next_id("risk_entry"), "风险类型": "违约金过高",
        "涉及条款": f"{contract} {position}",
        "严重程度": "高风险", "处置状态": "待处置", "登记编号": code,
        "负责人": "张法务", "生效版本": source_version, "备注说明": "",
        "status": status, "pending": False, "abnormal": True,
        "_resolution": resolution, "_contract": contract,
        "_clause_position": position, "_text_version": source_version,
    }
    return _append("risk_entry", row)


def build_scene() -> dict[str, Any]:
    """按固定场景搭台：v2 正文、两条第 7 条互斥建议、一条第 11 条独立建议。"""
    risk_a = make_risk_source(code="RISK-9001", position="第7条", resolution=REPLACE_7_10)
    risk_b = make_risk_source(code="RISK-9002", position="第7条", resolution=REPLACE_7_15)
    opinion = make_source_opinion()

    repl_a = make_suggestion(
        code="REPL-9001", position="第7条", replacement=REPLACE_7_10,
        source_type="风险记录", source_code="RISK-9001", source_id=risk_a["id"],
    )
    repl_b = make_suggestion(
        code="REPL-9002", position="第7条", replacement=REPLACE_7_15,
        source_type="风险记录", source_code="RISK-9002", source_id=risk_b["id"],
    )
    repl_c = make_suggestion(
        code="REPL-9031", position="第11条", replacement=REPLACE_11,
        source_type="外聘意见", source_code="EXTE-9001", source_id=opinion["id"],
    )
    return {
        "risk_a": risk_a, "risk_b": risk_b, "opinion": opinion,
        "replacement_10": repl_a, "replacement_15": repl_b, "replacement_11": repl_c,
    }


def make_receipt(
    codes: list[str],
    *,
    excluded: list[dict[str, str]] | None = None,
    target_version: str = "v3",
    contract: str = CONTRACT,
) -> tuple[dict[str, Any] | None, list[str]]:
    return RevisionReceiptService().create_entry({
        "关联合同": contract,
        "目标版本": target_version,
        "建议编号": codes,
        "排除": excluded or [],
    })
