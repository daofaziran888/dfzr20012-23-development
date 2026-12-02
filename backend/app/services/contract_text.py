"""合同正文领域服务：按版本保存合同正文，并守住版本顺序和批准范围。

正文是修订建议、核认回执和用章的共同依据。写入新版本时必须满足：
- 版本号单调递增，不能回填或覆盖旧版本（报告晚到不能把新正文改回旧条款）；
- 已在某目标版本批准的回执，其期望替换必须保留在后续版本中，被排除的
  互斥替换不能再写回来。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.services.clauses import find_clause, normalize_clauses, normalize_text, render_body
from app.store import store


def version_number(value: Any) -> int:
    """从「v3」「V3」「3」中取出可比较的版本序号。"""
    match = re.search(r"(\d+)", str(value or ""))
    return int(match.group(1)) if match else -1


def canonical_version(value: Any) -> str:
    """把版本号统一成 vN；无法识别时保留去空格后的原文。"""
    number = version_number(value)
    if number >= 0:
        return f"v{number}"
    return str(value or "").strip()


class ContractTextService(BaseModuleService):
    MODULE = "contract_text"
    ENTITY = "合同正文"
    OPERATION_TERM = "登记正文"
    LIST_FIELDS = ["关联合同", "版本号", "正文", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["关联合同", "版本号", "正文"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"定稿": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------- 查询 ----------

    def rows_for_contract(self, contract_name: str) -> list[dict[str, Any]]:
        return [
            row for row in store.rows(self.MODULE)
            if str(row.get("关联合同", "")) == str(contract_name)
            and row.get("status") != "已撤回"
        ]

    def get_row(self, contract_name: str, version: Any) -> dict[str, Any] | None:
        wanted = canonical_version(version)
        for row in self.rows_for_contract(contract_name):
            if canonical_version(row.get("版本号")) == wanted:
                return row
        return None

    def latest_row(self, contract_name: str) -> dict[str, Any] | None:
        rows = self.rows_for_contract(contract_name)
        if not rows:
            return None
        return max(rows, key=lambda row: version_number(row.get("版本号")))

    def latest_version(self, contract_name: str) -> str:
        row = self.latest_row(contract_name)
        return canonical_version(row.get("版本号")) if row else ""

    def get_clauses(self, contract_name: str, version: Any) -> list[dict[str, str]] | None:
        row = self.get_row(contract_name, version)
        if row is None:
            return None
        return normalize_clauses(row.get("正文", ""))

    def get_clause_text(self, contract_name: str, version: Any, position: Any) -> str:
        clauses = self.get_clauses(contract_name, version)
        if clauses is None:
            return ""
        clause = find_clause(clauses, position)
        return str(clause.get("原文", "")) if clause else ""

    # ---------- 登记 ----------

    def create_error_message(self, errors: list[str]) -> str:
        return "；".join(errors)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        contract_name = str(values.get("关联合同") or "").strip()
        version = canonical_version(values.get("版本号"))
        body = values.get("正文")

        errors: list[str] = []
        if not contract_name:
            errors.append("关联合同")
        if not version:
            errors.append("版本号")
        if body is None or not str(body).strip():
            errors.append("正文")
        if errors:
            return None, errors

        contract = next(
            (row for row in store.rows("contract")
             if str(row.get("合同名称", "")) == contract_name),
            None,
        )
        if contract is None:
            return None, [f"关联合同「{contract_name}」不存在"]

        existing = self.get_row(contract_name, version)
        if existing is not None:
            return None, [
                f"合同正文 {version} 已登记，不能覆盖；报告晚到时请作为独立版本或补充记录归档"
            ]

        latest = self.latest_row(contract_name)
        if latest is not None and version_number(version) <= version_number(latest.get("版本号")):
            return None, [
                f"新正文版本 {version} 必须晚于当前版本 {canonical_version(latest.get('版本号'))}，"
                "不能把新合同内容改回旧条款"
            ]

        clauses = normalize_clauses(body)
        if not clauses:
            return None, ["正文无法解析出任何条款"]

        approved_errors = self._validate_against_approvals(
            contract_name, version, clauses
        )
        if approved_errors:
            return None, approved_errors

        rows = store.rows(self.MODULE)
        entry_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        entry: dict[str, Any] = {
            "id": entry_id,
            "关联合同": contract_name,
            "版本号": version,
            "正文": render_body(clauses) if isinstance(body, str) else str(body),
            "登记编号": f"TEXT-{entry_id:04d}",
            "负责人": values.get("负责人") or contract.get("负责人", ""),
            "生效版本": version,
            "备注说明": values.get("备注说明") or f"{contract_name} {version} 正文",
            "status": self.STATUS_ORDER[0],
            "pending": True,
            "abnormal": False,
            "_clauses": clauses,
        }
        rows.append(entry)
        return entry, []

    def _validate_against_approvals(
        self,
        contract_name: str,
        version: str,
        clauses: list[dict[str, str]],
    ) -> list[str]:
        """目标版本若有已批准回执，正文不能写入未批准/互斥的替换。

        正文可以分批落条款（例如先写第 11 条再写第 7 条），但同一处原文
        不能把已排除的互斥替换或多项替换同时写进来。
        """
        from app.services.revision_receipt import RevisionReceiptService

        receipts = RevisionReceiptService().receipts_for_contract(contract_name)
        errors: list[str] = []
        approvals = [
            receipt for receipt in receipts
            if receipt.get("status") == "已确认"
            and receipt.get("_target_version")
            and version_number(receipt.get("_target_version")) >= 0
            and version_number(version) >= version_number(receipt.get("_target_version"))
        ]
        approvals.sort(key=lambda receipt: (
            version_number(receipt.get("_target_version")), int(receipt.get("id", 0))
        ))

        # 旧批准的期望文本与禁止文本沿版本累积：后续版本必须建立在最新批准
        # 文本之上，已排除的互斥替换不能因为报告晚到又写回来。
        expected: dict[str, dict[str, Any]] = {}
        forbidden: dict[str, dict[str, str]] = {}
        for receipt in approvals:
            for item in receipt.get("_approved_scope") or []:
                position = str(item.get("条文位置") or "")
                text = normalize_text(item.get("替换文本", ""))
                if not position or not text:
                    continue
                expected[position] = item
                forbidden.get(position, {}).pop(text, None)
            for item in receipt.get("_excluded_scope") or []:
                position = str(item.get("条文位置") or "")
                text = normalize_text(item.get("替换文本", ""))
                if position and text:
                    forbidden.setdefault(position, {})[text] = item

        for position, item in expected.items():
            clause = find_clause(clauses, position)
            if clause is None:
                continue
            actual = normalize_text(clause.get("原文", ""))
            replacement = normalize_text(item.get("替换文本", ""))
            if replacement and replacement not in actual:
                errors.append(
                    f"{position} 未包含最新批准修订"
                    f"「{item.get('替换文本')}」，不能把新正文改回旧条款"
                )
        for position, texts in forbidden.items():
            clause = find_clause(clauses, position)
            if clause is None:
                continue
            actual = normalize_text(clause.get("原文", ""))
            present = [text for text in texts if text and text in actual]
            if len(present) > 1:
                errors.append(
                    f"{position} 同时写入了多个互斥替换，不能组合成一份都已批准的正文"
                )
            for text in present:
                item = texts[text]
                errors.append(
                    f"{position} 写入了未批准的互斥替换"
                    f"「{item.get('替换文本')}」（来源 {item.get('来源编号') or '未记录'}）"
                )
        return errors

    # ---------- 供核认回执使用 ----------

    def clause_at(self, contract_name: str, version: Any, position: Any) -> dict[str, str] | None:
        clauses = self.get_clauses(contract_name, version)
        if clauses is None:
            return None
        return find_clause(clauses, position)
