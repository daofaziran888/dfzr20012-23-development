"""修订核认回执领域服务：把多条扫描风险/外聘意见的修正建议成套核对后送审。

一条回执记录一次法务核认：哪些建议纳入、哪些排除、各自出处，以及它们
绑定的合同正文版本与条文位置。提交审批是幂等的，同一回执重试只恢复原
结果，不会叠加审批节点或重复正文。
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from app.services.base import BaseModuleService
from app.services.clauses import (
    clause_key,
    find_clause,
    normalize_text,
)
from app.services.contract_text import (
    ContractTextService,
    canonical_version,
    version_number,
)
from app.store import store

SOURCE_MODULES = {
    "RISK": ("风险记录", "risk_entry"),
    "EXTE": ("外聘意见", "external_opinion"),
    "RULE": ("审查规则", "rule_set"),
}


def _today() -> str:
    return date.today().isoformat()


def _source_ref(suggestion: dict[str, Any]) -> tuple[str, str, str]:
    """返回 (来源类型, 来源编号, 来源记录编号)。没有可核对来源时返回空。"""
    explicit_type = str(suggestion.get("来源类型") or "")
    explicit_code = str(suggestion.get("来源编号") or "")
    if explicit_type and explicit_code:
        return explicit_type, explicit_code, str(suggestion.get("来源记录编号") or "")

    risk_id = suggestion.get("_risk_id")
    if risk_id is not None:
        risk = store.find("risk_entry", int(risk_id))
        if risk is not None:
            return "风险记录", str(risk.get("登记编号", "")), risk.get("id")

    scan_id = suggestion.get("_scan_id")
    if scan_id is not None:
        risk = next(
            (row for row in store.rows("risk_entry")
             if row.get("_scan_id") == scan_id
             and row.get("登记编号") == suggestion.get("_linked_risk")),
            None,
        )
        if risk is not None:
            return "风险记录", str(risk.get("登记编号", "")), risk.get("id")

    for module, label in (("risk_entry", "风险记录"),
                          ("external_opinion", "外聘意见"),
                          ("rule_set", "审查规则")):
        for row in store.rows(module):
            code = str(row.get("登记编号", ""))
            if code and code in str(suggestion.get("备注说明", "")):
                return label, code, row.get("id")
    return "", "", ""


def _source_row(source_type: str, source_code: str) -> dict[str, Any] | None:
    modules = {
        "风险记录": "risk_entry",
        "外聘意见": "external_opinion",
        "审查规则": "rule_set",
    }
    module = modules.get(source_type)
    if module is None:
        return None
    return next(
        (row for row in store.rows(module) if str(row.get("登记编号", "")) == source_code),
        None,
    )


def _quote_of(suggestion: dict[str, Any]) -> str:
    """取建议里真正引用原文的一段；只有条款标题时不当作引文。"""
    raw = str(suggestion.get("原文摘录") or "")
    rest = re.sub(r"^\s*第\s*[0-9一二三四五六七八九十百零〇两]+\s*条\s*", "", raw)
    rest = rest.strip(" 　:：、.-—")
    return rest if len(normalize_text(rest)) >= 8 else ""


def _replacement_of(suggestion: dict[str, Any]) -> str:
    for field in ("替换文本", "修正方案"):
        value = str(suggestion.get(field) or "").strip()
        if value:
            return value
    return ""


class RevisionReceiptService(BaseModuleService):
    MODULE = "revision_receipt"
    ENTITY = "修订核认回执"
    OPERATION_TERM = "提交审批"
    LIST_FIELDS = [
        "关联合同", "目标版本", "审批状态", "关联审批单号",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联合同", "目标版本", "建议编号"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交审批": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def receipts_for_contract(self, contract_name: str) -> list[dict[str, Any]]:
        return [
            row for row in store.rows(self.MODULE)
            if str(row.get("关联合同", "")) == str(contract_name)
        ]

    def receipts_for_approval(self, approval_id: Any) -> list[dict[str, Any]]:
        return [
            row for row in store.rows(self.MODULE)
            if row.get("_approval_id") == approval_id
        ]

    # ------------------------------------------------------------------
    # 登记核认回执
    # ------------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        contract_name = str(values.get("关联合同") or "").strip()
        target_version = canonical_version(values.get("目标版本"))
        raw_codes = values.get("建议编号") or []
        if isinstance(raw_codes, str):
            codes = [
                part.strip()
                for part in re.split(r"[,，、;；\s]+", raw_codes)
                if part.strip()
            ]
        else:
            codes = [str(code).strip() for code in raw_codes if str(code).strip()]

        errors: list[str] = []
        if not contract_name:
            errors.append("关联合同")
        if not target_version:
            errors.append("目标版本")
        if not codes:
            errors.append("建议编号")
        if errors:
            return None, errors

        contract = next(
            (row for row in store.rows("contract")
             if str(row.get("合同名称", "")) == contract_name),
            None,
        )
        if contract is None:
            return None, [f"关联合同「{contract_name}」不存在"]

        latest_version = ContractTextService().latest_version(contract_name)
        if not latest_version:
            return None, [f"合同「{contract_name}」还没有正文版本，无法按实际文本定位建议"]
        # 目标版本是本次修订要写入的版本，必须晚于当前正文；同版本重试直接恢复原回执。
        if version_number(target_version) <= version_number(latest_version):
            same_version_receipt = next(
                (row for row in self.receipts_for_contract(contract_name)
                 if canonical_version(row.get("目标版本")) == target_version
                 and sorted(row.get("_request_codes") or []) == sorted(set(codes))),
                None,
            )
            if same_version_receipt is not None:
                return same_version_receipt, []
            return None, [
                f"目标版本 {target_version} 必须晚于当前正文版本 {latest_version}，"
                "不能把新合同内容改回旧条款"
            ]

        # 同一回执的请求编号重复时只恢复原回执，不新建。
        request_key = str(values.get("请求编号") or "").strip()
        if request_key:
            existing = next(
                (row for row in store.rows(self.MODULE)
                 if row.get("_request_key") == request_key),
                None,
            )
            if existing is not None:
                return existing, []

        suggestions_by_code = {
            str(row.get("登记编号", "")): row for row in store.rows("replacement")
        }
        excluded_requests = values.get("排除") or []
        if isinstance(excluded_requests, str):
            excluded_requests = [excluded_requests]
        exclusion_reasons: dict[str, str] = {}
        for item in excluded_requests:
            if isinstance(item, str):
                exclusion_reasons[item] = "按核认意见排除"
                continue
            code = str(item.get("建议编号") or "").strip()
            if code:
                exclusion_reasons[code] = str(item.get("排除原因") or "按核认意见排除")

        unknown = [code for code in codes if code not in suggestions_by_code]
        if unknown:
            return None, [f"修正建议不存在：{'、'.join(unknown)}"]
        unknown_exclusions = [code for code in exclusion_reasons if code not in codes]
        if unknown_exclusions:
            return None, [f"排除项不在本次建议清单：{'、'.join(unknown_exclusions)}"]

        # 同一目标版本、同一组建议、同一组排除的重复登记（网络重试/重复点击）
        # 只恢复原回执；排除意见变了就是一次新的核认。
        exclusion_key = sorted(
            (code, reason) for code, reason in exclusion_reasons.items()
        )
        same_draft = next(
            (
                row for row in self.receipts_for_contract(contract_name)
                if canonical_version(row.get("目标版本")) == target_version
                and sorted(row.get("_request_codes") or []) == sorted(set(codes))
                and sorted(row.get("_exclusion_key") or []) == exclusion_key
            ),
            None,
        )
        if same_draft is not None:
            return same_draft, []

        items: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        for code in codes:
            if code in seen_codes:
                continue
            seen_codes.add(code)
            suggestion = suggestions_by_code[code]
            item = self._resolve_suggestion(
                suggestion, contract_name, latest_version
            )
            if code in exclusion_reasons:
                item["核认意见"] = "排除"
                item["排除原因"] = exclusion_reasons[code]
            else:
                item["核认意见"] = "纳入"
            items.append(item)

        grouped = self._apply_mutual_exclusion(items)

        included = [item for item in grouped if item["状态"] == "已纳入"]
        if not included:
            reasons = "；".join(
                f"{item['建议编号']}：{item.get('排除原因') or item['状态']}"
                for item in grouped
            )
            return None, [f"没有可纳入的修订建议（{reasons}）"]

        rows = store.rows(self.MODULE)
        entry_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        entry = {
            "id": entry_id,
            "关联合同": contract_name,
            "目标版本": target_version,
            "审批状态": "待提交",
            "关联审批单号": "",
            "登记编号": f"RCIT-{entry_id:04d}",
            "负责人": values.get("负责人") or contract.get("负责人", ""),
            "生效版本": target_version,
            "备注说明": values.get("备注说明")
            or f"{contract_name} {target_version} 成套修订，共 {len(included)} 项纳入",
            "status": self.STATUS_ORDER[1],
            "pending": True,
            "abnormal": len(included) != len(grouped),
            "_target_version": target_version,
            "_source_version": latest_version,
            "_request_key": request_key,
            "_request_codes": sorted(set(codes)),
            "_exclusion_key": exclusion_key,
            "_items": grouped,
            "_included_scope": included,
            "_excluded_scope": [item for item in grouped if item["状态"] != "已纳入"],
            "_approved_scope": [],
            "_approval_id": None,
            "_approval_code": "",
            "_submit_result": None,
        }
        rows.append(entry)
        return entry, []

    # ------------------------------------------------------------------
    # 建议解析与互斥核认
    # ------------------------------------------------------------------
    def _resolve_suggestion(
        self,
        suggestion: dict[str, Any],
        contract_name: str,
        latest_version: str,
    ) -> dict[str, Any]:
        code = str(suggestion.get("登记编号", ""))
        position = clause_key(
            suggestion.get("条文位置")
            or suggestion.get("原文摘录")
            or ""
        )
        source_type, source_code, source_id = _source_ref(suggestion)
        replacement = _replacement_of(suggestion)

        item: dict[str, Any] = {
            "建议编号": code,
            "建议id": suggestion.get("id"),
            "条文位置": position,
            "替换文本": replacement,
            "来源类型": source_type,
            "来源编号": source_code,
            "来源记录id": source_id,
            "源版本": "",
            "原文": "",
            "风险说明": suggestion.get("风险说明", ""),
            "状态": "待核对",
            "排除原因": "",
            "互斥组": position,
        }

        declared_contract = (
            suggestion.get("_contract") or suggestion.get("关联合同") or ""
        )
        if str(declared_contract) not in ("", contract_name):
            item["状态"] = "来源不符"
            item["排除原因"] = (
                f"建议关联合同为 {declared_contract}，不属于 {contract_name}"
            )
            return item

        if not source_type or not source_code:
            item["状态"] = "缺少来源"
            item["排除原因"] = "建议没有可追溯的来源记录，不能批准"
            return item
        source_row = _source_row(source_type, source_code)
        if source_row is None:
            item["状态"] = "来源失效"
            item["排除原因"] = f"来源{source_type} {source_code} 不存在"
            return item
        if source_row.get("status") == "已撤回":
            item["状态"] = "来源失效"
            item["排除原因"] = f"来源{source_type} {source_code} 已撤回"
            return item

        if not position or position == "全文":
            item["状态"] = "定位缺失"
            item["排除原因"] = "建议没有可核对的条文位置"
            return item
        if not replacement:
            item["状态"] = "待补充"
            item["排除原因"] = "建议缺少具体替换文本"
            return item

        declared = canonical_version(
            suggestion.get("源版本") or suggestion.get("生效版本") or ""
        )
        if not declared:
            declared = latest_version
        if ContractTextService().get_row(contract_name, declared) is None:
            item["源版本"] = declared
            item["状态"] = "源版本失效"
            item["排除原因"] = f"合同正文没有源版本 {declared}，无法核对建议原文"
            return item
        item["源版本"] = declared

        actual = ContractTextService().get_clause_text(
            contract_name, declared, position
        )
        if not actual:
            item["状态"] = "定位失效"
            item["排除原因"] = f"源版本 {declared} 的 {position} 不存在，无法定位"
            return item

        quoted = _quote_of(suggestion)
        if quoted and normalize_text(quoted) not in normalize_text(actual):
            item["状态"] = "需重新生成"
            item["排除原因"] = (
                f"建议引用的原文与源版本 {declared} 的 {position} 不一致，"
                "需按实际文本重新生成"
            )
            return item

        item["原文"] = actual
        latest_actual = ContractTextService().get_clause_text(
            contract_name, latest_version, position
        )
        if not latest_actual:
            item["状态"] = "定位失效"
            item["排除原因"] = (
                f"当前正文 {latest_version} 的 {position} 已不存在，需重新生成"
            )
            return item
        if normalize_text(latest_actual) != normalize_text(actual):
            item["状态"] = "来源版本已更新"
            item["排除原因"] = (
                f"源版本 {declared} 的 {position} 已在 {latest_version} 更新，"
                "报告晚到，不能把新正文改回旧条款；请按最新正文重新生成"
            )
            return item
        if normalize_text(replacement) == normalize_text(actual):
            item["状态"] = "无需修改"
            item["排除原因"] = "替换文本与当前条文一致，没有实际修改"
            return item

        item["状态"] = "待核对"
        return item

    def _apply_mutual_exclusion(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """同一处原文只允许一个互斥替换；其余项保留出处并标记为未纳入。

        法务没明确排除时，回执不会自行挑一条“赢家”组成已批准正文：
        组内所有候选都标为互斥未决，等下一次核认明确选择。
        """
        by_position: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            by_position.setdefault(item["条文位置"], []).append(item)

        for position, group in by_position.items():
            candidates = [
                item for item in group
                if item["状态"] == "待核对" and item.get("核认意见") == "纳入"
            ]
            requested_exclusions = [
                item for item in group
                if item.get("核认意见") == "排除"
            ]
            distinct: dict[str, dict[str, Any]] = {}
            for item in candidates:
                distinct.setdefault(normalize_text(item["替换文本"]), item)

            # 同一处原文的不同替换数决定是否存在互斥：先看去重后的候选数，
            # 再处理“文本完全相同但来源不同”的重复建议，避免重复项冒充互斥。
            duplicates: list[dict[str, Any]] = []
            for item in candidates:
                key = normalize_text(item["替换文本"])
                if distinct[key] is not item:
                    duplicates.append(item)

            for item in duplicates:
                item["状态"] = "重复建议"
                item["排除原因"] = (
                    f"与 {distinct[normalize_text(item['替换文本'])]['建议编号']} "
                    "替换文本相同，合并为同一修改，避免重复文字"
                )

            survivors = [
                item for item in distinct.values() if item not in duplicates
            ]
            if len(survivors) > 1:
                # 只有一项被明确排除后，其余唯一候选才可纳入；否则整组挂起。
                for item in survivors:
                    item["状态"] = "互斥未决"
                    item["排除原因"] = (
                        "同一处原文存在多项互斥替换（"
                        + "、".join(
                            f"{other['建议编号']}：{other['替换文本']}"
                            for other in survivors
                        )
                        + "），需明确排除其中一项后才能纳入"
                    )
            elif len(survivors) == 1:
                survivors[0]["状态"] = "已纳入"

            for item in requested_exclusions:
                if item["状态"] == "待核对":
                    item["状态"] = "已排除"
                if not item["排除原因"]:
                    item["排除原因"] = "按核认意见排除"
        return items

    # ------------------------------------------------------------------
    # 提交审批（幂等）
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "提交审批":
            return self._submit(entry_id)
        if action == "撤回记录":
            return self._withdraw(entry_id)
        return super().run_action(entry_id, action)

    def _submit(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        receipt = store.find(self.MODULE, entry_id)
        if receipt is None:
            return None, f"修订核认回执 {entry_id} 不存在或已归档"

        # 重试：原样恢复第一次提交的结果，不再生成审批节点。
        if receipt.get("_approval_id"):
            return receipt, self._replay_message(receipt, "已提交过审批，恢复原结果")

        if receipt.get("status") == "已撤回":
            return None, "回执已撤回，不能提交审批"

        # 提交前再核对一次，避免登记后来源或正文又发生变化。
        with store.edit(self.MODULE):
            current = store.find(self.MODULE, entry_id)
            if current is None:
                return None, f"修订核认回执 {entry_id} 不存在或已归档"
            if current.get("_approval_id"):
                return current, self._replay_message(current, "已提交过审批，恢复原结果")
            result = self._resubmit_items(current)
            if isinstance(result, str):
                return None, result
            current["_items"] = result
            current["_included_scope"] = [
                item for item in result if item["状态"] == "已纳入"
            ]
            current["_excluded_scope"] = [
                item for item in result if item["状态"] != "已纳入"
            ]
            if not current["_included_scope"]:
                return None, (
                    "没有可提交审批的修订："
                    + self._excluded_reason_text(current["_excluded_scope"])
                )
            snapshot = self._approval_snapshot(current)

        approval_entry = self._create_approval(receipt_id=entry_id, receipt=snapshot)

        with store.edit(self.MODULE):
            current = store.find(self.MODULE, entry_id)
            if current is None:
                return None, f"修订核认回执 {entry_id} 不存在或已归档"
            current["_approval_id"] = approval_entry["id"]
            current["_approval_code"] = approval_entry["登记编号"]
            current["审批状态"] = "待审批"
            current["关联审批单号"] = approval_entry["登记编号"]
            current["_submit_result"] = {
                "approval_id": approval_entry["id"],
                "approval_code": approval_entry["登记编号"],
                "approved_scope": self._scope_summary(current["_included_scope"]),
                "excluded_scope": self._scope_summary(current["_excluded_scope"]),
            }
        return current, (
            f"已提交审批：纳入 {len(current['_included_scope'])} 项修订，"
            f"排除 {len(current['_excluded_scope'])} 项；审批单 {approval_entry['登记编号']}"
        )

    def _withdraw(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            receipt = store.find(self.MODULE, entry_id)
            if receipt is None:
                return None, f"修订核认回执 {entry_id} 不存在或已归档"
            if receipt.get("_approval_id"):
                return None, "回执已提交审批，不能撤回；请先撤回审批单"
            receipt["status"] = "已撤回"
            receipt["pending"] = False
            receipt["审批状态"] = "已撤回"
            return receipt, "回执已撤回"

    def _replay_message(self, receipt: dict[str, Any], prefix: str) -> str:
        result = receipt.get("_submit_result") or {}
        included = len(result.get("approved_scope") or [])
        excluded = len(result.get("excluded_scope") or [])
        return (
            f"{prefix}：审批单 {result.get('approval_code') or receipt.get('关联审批单号')}，"
            f"纳入 {included} 项、排除 {excluded} 项，未新增审批节点"
        )

    def _excluded_reason_text(self, scope: list[dict[str, Any]]) -> str:
        return "；".join(
            f"{item['建议编号']}（{item.get('条文位置', '')}）：{item.get('排除原因') or item['状态']}"
            for item in scope
        )

    def _resubmit_items(self, receipt: dict[str, Any]) -> list[dict[str, Any]] | str:
        """提交/审批前按当前正文和来源重新核对每一条建议。

        互斥选择沿用回执登记时的核认意见（哪些建议参与竞争），但“哪一项
        已经落地”按本次核对结果重新判断；因此报告晚到或来源更新会让该项
        退出批准范围，而不是把旧条款写回新正文。
        """
        contract_name = str(receipt.get("关联合同", ""))
        latest_version = ContractTextService().latest_version(contract_name)
        if not latest_version:
            return f"合同「{contract_name}」没有正文版本"

        # 回执登记时冻结的源版本：审批/提交都以它核对，避免目标正文补齐后同一
        # 回执被悄悄改判。允许的当前版本只有冻结源版本或本次目标版本；出现别的
        # 新版本说明正文已推进，回执必须按最新正文重新核认。
        source_version = (
            canonical_version(receipt.get("_source_version")) or latest_version
        )
        target_version = canonical_version(receipt.get("_target_version"))
        if ContractTextService().get_row(contract_name, source_version) is None:
            return (
                f"回执核对所依据的正文版本 {source_version} 已不存在，"
                "请按当前正文重新登记回执"
            )
        if latest_version not in (source_version, target_version):
            if version_number(latest_version) > version_number(source_version):
                return (
                    f"合同正文已推进到 {latest_version}，回执仍基于 {source_version}；"
                    "报告晚到不能把新合同内容改回旧条款，请按最新正文重新登记回执"
                )

        merged: list[dict[str, Any]] = []
        for item in receipt.get("_items", []):
            suggestion = next(
                (row for row in store.rows("replacement")
                 if str(row.get("登记编号", "")) == item.get("建议编号")),
                None,
            )
            if suggestion is None:
                item = dict(item)
                item["状态"] = "来源失效"
                item["排除原因"] = "修正建议记录已不存在"
                merged.append(item)
                continue
            resolved = self._resolve_suggestion(
                suggestion, contract_name, source_version
            )
            # 保留法务原先的排除意见（例如互斥选择），重新核对只更新技术状态。
            resolved["核认意见"] = item.get("核认意见", "纳入")
            if resolved["状态"] == "待核对" and item.get("核认意见") == "排除":
                resolved["排除原因"] = item.get("排除原因") or "按核认意见排除"
            elif item.get("核认意见") == "排除":
                resolved["排除原因"] = (
                    f"{item.get('排除原因') or '按核认意见排除'}；"
                    f"复核：{resolved.get('排除原因', '')}"
                ).strip("；")
            merged.append(resolved)

        applied = self._apply_mutual_exclusion(merged)
        return applied

    # ------------------------------------------------------------------
    # 审批联动
    # ------------------------------------------------------------------
    def _approval_snapshot(self, receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": receipt.get("id"),
            "登记编号": receipt.get("登记编号", ""),
            "关联合同": receipt.get("关联合同", ""),
            "目标版本": receipt.get("目标版本", ""),
            "负责人": receipt.get("负责人", ""),
            "生效版本": receipt.get("生效版本", ""),
            "备注说明": receipt.get("备注说明", ""),
            "included": [dict(item) for item in receipt.get("_included_scope", [])],
            "excluded": [dict(item) for item in receipt.get("_excluded_scope", [])],
        }

    def _create_approval(self, *, receipt_id: int, receipt: dict[str, Any]) -> dict[str, Any]:
        """为核认回执创建唯一审批节点；已存在时直接复用。"""
        with store.edit("approval"):
            rows = store.rows("approval")
            existing = next(
                (row for row in rows if row.get("_receipt_id") == receipt_id), None
            )
            if existing is not None:
                return existing
            max_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            included = receipt.get("included", [])
            excluded = receipt.get("excluded", [])
            entry = {
                "id": max_id,
                "审批人": receipt.get("负责人", ""),
                "审批意见": "",
                "审批时间": "",
                "流转状态": "待审批",
                "登记编号": f"APPR-{max_id:04d}",
                "负责人": receipt.get("负责人", ""),
                "生效版本": receipt.get("生效版本", ""),
                "备注说明": (
                    f"修订核认回执「{receipt.get('登记编号', '')}」提交审批\n"
                    f"目标版本：{receipt.get('目标版本', '')}；"
                    f"纳入 {len(included)} 项、排除 {len(excluded)} 项"
                ),
                "status": "草稿",
                "pending": True,
                "abnormal": bool(excluded),
                "_receipt_id": receipt_id,
                "_receipt_code": receipt.get("登记编号", ""),
                "_target_version": receipt.get("目标版本", ""),
                "_scope_summary": self._scope_summary(included),
            }
            rows.append(entry)
            return entry

    def approve(self, approval: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
        """审批消费回执：只批准有真实来源且彼此兼容的一组修订。"""
        receipt_id = approval.get("_receipt_id")
        receipt = store.find(self.MODULE, receipt_id) if receipt_id is not None else None
        if receipt is None:
            return False, f"审批单 {approval.get('登记编号', '')} 未关联有效核认回执", None
        if receipt.get("_approval_id") not in (None, approval.get("id")):
            return False, "回执已关联其他审批单，不能重复审批", None

        if receipt.get("status") == "已确认":
            # 重试审批：恢复原批准范围，不再生成签章条目。
            return True, "回执已批准，恢复原批准范围", {
                "approval_id": approval.get("id"),
                "approval_code": approval.get("登记编号", ""),
                "contract_name": receipt.get("关联合同", ""),
                "approved_scope": receipt.get("_approved_scope", []),
                "excluded_scope": receipt.get("_excluded_scope", []),
                "target_version": receipt.get("_target_version"),
            }

        # 审批时重新核对：报告晚到或来源已更新时，该项不能进入批准范围。
        rechecked = self._resubmit_items(receipt)
        if isinstance(rechecked, str):
            return False, rechecked, None
        approved = [item for item in rechecked if item["状态"] == "已纳入"]
        excluded = [item for item in rechecked if item["状态"] != "已纳入"]
        # 被排除项保留登记时的出处；重算若丢了字段就从原快照补回。
        original_by_code = {
            str(item.get("建议编号", "")): item
            for item in receipt.get("_items", [])
        }
        for item in excluded:
            original = original_by_code.get(str(item.get("建议编号", "")), {})
            for field in ("来源类型", "来源编号", "条文位置"):
                if not item.get(field):
                    item[field] = original.get(field, "")
        if not approved:
            reasons = "；".join(
                f"{item['建议编号']}：{item.get('排除原因') or item['状态']}"
                for item in excluded
            )
            return False, f"没有可批准的修订（{reasons}）", None

        with store.edit(self.MODULE):
            current = store.find(self.MODULE, receipt_id)
            if current is None:
                return False, "核认回执已不存在", None
            current["_items"] = rechecked
            current["_included_scope"] = approved
            current["_excluded_scope"] = excluded
            current["_approved_scope"] = [dict(item) for item in approved]
            current["_approval_id"] = approval.get("id")
            current["_approval_code"] = approval.get("登记编号", "")
            current["status"] = "已确认"
            current["pending"] = False
            current["审批状态"] = "已批准"
            current["关联审批单号"] = approval.get("登记编号", "")
            current["_approval_result"] = {
                "approval_id": approval.get("id"),
                "approval_code": approval.get("登记编号", ""),
                "contract_name": current.get("关联合同", ""),
                "approved_scope": self._scope_summary(approved),
                "excluded_scope": self._scope_summary(excluded),
                "target_version": current.get("_target_version"),
            }
            result = dict(current["_approval_result"])
        return True, f"已批准 {len(approved)} 项修订，排除 {len(excluded)} 项", result

    # ------------------------------------------------------------------
    # 范围
    # ------------------------------------------------------------------
    def _scope_summary(self, scope: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "建议编号": item.get("建议编号", ""),
                "条文位置": item.get("条文位置", ""),
                "源版本": item.get("源版本", ""),
                "替换文本": item.get("替换文本", ""),
                "来源类型": item.get("来源类型", ""),
                "来源编号": item.get("来源编号", ""),
            }
            for item in scope
        ]

    def scope_summary_text(self, scope: list[dict[str, Any]]) -> str:
        if not scope:
            return "无"
        return "；".join(
            f"{item.get('条文位置', '')}←{item.get('建议编号', '')}"
            f"（{item.get('来源类型', '')}{item.get('来源编号', '')}）"
            for item in scope
        )

    def body_matches_scope(
        self,
        contract_name: str,
        version: Any,
        scope: list[dict[str, Any]],
    ) -> list[str]:
        """核对正文是否按批准范围写成，返回不匹配项。"""
        clauses = ContractTextService().get_clauses(contract_name, version)
        if clauses is None:
            return [f"合同正文 {canonical_version(version)} 尚未登记"]
        errors: list[str] = []
        for item in scope:
            clause = find_clause(clauses, item.get("条文位置"))
            if clause is None:
                errors.append(f"正文缺少 {item.get('条文位置')}")
                continue
            actual = normalize_text(clause.get("原文", ""))
            expected = normalize_text(item.get("替换文本", ""))
            if expected and expected not in actual:
                errors.append(
                    f"{item.get('条文位置')} 未包含批准修订「{item.get('替换文本')}」"
                )
        # 同一处原文写入多个互斥替换同样视为不一致。
        by_position: dict[str, set[str]] = {}
        for item in scope:
            by_position.setdefault(str(item.get("条文位置", "")), set()).add(
                normalize_text(item.get("替换文本", ""))
            )
        for position, texts in by_position.items():
            clause = find_clause(clauses, position)
            if clause is None:
                continue
            actual = normalize_text(clause.get("原文", ""))
            present = [text for text in texts if text and text in actual]
            if len(present) > 1:
                errors.append(f"{position} 同时写入了多个互斥替换")
        return errors

    def excluded_receipt_text(self, receipt: dict[str, Any]) -> str:
        scope = receipt.get("_excluded_scope") or []
        if not scope:
            return "无"
        return "；".join(
            f"{item.get('条文位置', '')}/{item.get('建议编号', '')}"
            f"←{item.get('来源类型', '')}{item.get('来源编号', '')}："
            f"{item.get('排除原因', '')}"
            for item in scope
        )
