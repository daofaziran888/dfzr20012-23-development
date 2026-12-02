"""修订核认回执场景测试。

覆盖：
- 同一处原文两个互斥替换 + 独立第 11 条保密建议的成套核认；
- 互斥项保留出处，不能组合成“都已批准”的正文；
- 提交审批幂等，不叠加审批节点或重复文字；
- 审批只批准有真实来源且彼此兼容的一组修改，签章按批准范围办理；
- 报告晚到、源版本更新时不能把新正文改回旧条款。
"""
from __future__ import annotations

import os

import pytest

os.environ["WORKBENCH_DB"] = "runtime/test_workbench.sqlite3"

pytestmark = pytest.mark.usefixtures("clean_db")


# ---------------------------------------------------------------------------
# 核认：互斥与出处
# ---------------------------------------------------------------------------
def test_receipt_holds_mutual_exclusion_until_explicit_choice():
    from tests.scene_fixtures import build_scene, make_receipt

    build_scene()
    receipt, errors = make_receipt(["REPL-9001", "REPL-9002", "REPL-9031"])
    # 未明确排除互斥项时，回执可以登记，但同一处原文的两条都停在「互斥未决」，
    # 不会组成一份都已批准的正文。
    assert receipt is not None, errors
    clause7 = [item for item in receipt["_items"] if item["条文位置"] == "第7条"]
    assert len(clause7) == 2
    assert all(item["状态"] == "互斥未决" for item in clause7)
    assert all(item.get("排除原因") for item in clause7)
    assert [item["条文位置"] for item in receipt["_included_scope"]] == ["第11条"]

    # 把第 11 条单独核认也可以（独立来源、不与第 7 条冲突）。
    receipt, errors = make_receipt(["REPL-9031"])
    assert receipt is not None, errors
    assert receipt["_included_scope"][0]["条文位置"] == "第11条"


def test_receipt_keeps_excluded_source_and_records_choice():
    from tests.scene_fixtures import build_scene, make_receipt

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "与 REPL-9001 互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    items = {item["建议编号"]: item for item in receipt["_items"]}
    assert items["REPL-9001"]["状态"] == "已纳入"
    assert items["REPL-9002"]["状态"] == "已排除"
    assert items["REPL-9002"]["来源类型"] == "风险记录"
    assert items["REPL-9002"]["来源编号"] == "RISK-9002"
    assert items["REPL-9002"]["条文位置"] == "第7条"
    assert items["REPL-9031"]["状态"] == "已纳入"
    assert {item["条文位置"] for item in receipt["_included_scope"]} == {"第7条", "第11条"}


def test_receipt_rejects_suggestion_without_source():
    from tests.scene_fixtures import CONTRACT, REPLACE_11, make_suggestion, make_receipt
    from app.services.revision_receipt import RevisionReceiptService

    make_suggestion(
        code="REPL-9999", position="第11条", replacement=REPLACE_11,
        source_type="外聘意见", source_code="EXTE-4040",
    )
    receipt, errors = make_receipt(["REPL-9999"])
    assert receipt is None
    assert any("来源" in msg for msg in errors)


def test_receipt_rejects_suggestion_linked_to_other_contract():
    from tests.scene_fixtures import make_receipt, make_suggestion

    make_suggestion(
        code="REPL-9998", position="第11条", replacement="保密期限为两年。",
        source_type="外聘意见", source_code="EXTE-9001", contract="别的合同",
    )
    receipt, errors = make_receipt(["REPL-9998"])
    assert receipt is None
    assert any("不属于" in msg for msg in errors)


# ---------------------------------------------------------------------------
# 提交审批：幂等与防重复
# ---------------------------------------------------------------------------
def test_receipt_submit_is_idempotent():
    from tests.scene_fixtures import build_scene, make_receipt
    from app.services.revision_receipt import RevisionReceiptService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    svc = RevisionReceiptService()
    first, msg = svc.run_action(receipt["id"], "提交审批")
    assert first is not None, msg
    approvals = [a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]]
    assert len(approvals) == 1

    second, msg2 = svc.run_action(receipt["id"], "提交审批")
    assert second is not None, msg2
    approvals2 = [a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]]
    assert len(approvals2) == 1, "重试提交不能新增审批节点"
    assert second["_approval_code"] == first["_approval_code"]
    assert "恢复原结果" in msg2


def test_duplicate_suggestion_text_does_not_duplicate_approval_scope():
    from tests.scene_fixtures import (
        CONTRACT, REPLACE_11, build_scene, make_risk_source, make_suggestion, make_receipt,
    )
    from app.services.revision_receipt import RevisionReceiptService
    from app.store import store

    build_scene()
    # 第二条来源不同的第 11 条建议，文本与 REPL-9031 完全相同。
    risk_dup = make_risk_source(
        code="RISK-9050", position="第11条", resolution=REPLACE_11
    )
    make_suggestion(
        code="REPL-9032", position="第11条", replacement=REPLACE_11,
        source_type="风险记录", source_code="RISK-9050", source_id=risk_dup["id"],
    )
    receipt, errors = make_receipt(["REPL-9031", "REPL-9032"])
    assert receipt is not None, errors
    svc = RevisionReceiptService()
    svc.run_action(receipt["id"], "提交审批")
    stored = store.find("revision_receipt", receipt["id"])
    assert len(stored["_included_scope"]) == 1
    assert any(
        item["状态"] in ("重复建议", "已排除") for item in stored["_items"]
    )


# ---------------------------------------------------------------------------
# 审批 → 签章
# ---------------------------------------------------------------------------
def test_approval_consumes_receipt_and_limits_stamp_scope():
    from tests.scene_fixtures import build_scene, make_receipt
    from app.services.approval import ApprovalService
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.services.stamp import StampService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )

    # 审批通过前不能登记用章。
    stamps = StampService().get_stamps_by_approval(approval["登记编号"])
    assert stamps == []

    approved, message = ApprovalService().run_action(approval["id"], "审批通过")
    assert approved is not None, message
    stored = store.find("revision_receipt", receipt["id"])
    assert stored["status"] == "已确认"
    approved_positions = {item["条文位置"] for item in stored["_approved_scope"]}
    assert approved_positions == {"第7条", "第11条"}
    assert {item["建议编号"] for item in stored["_excluded_scope"]} == {"REPL-9002"}
    # 被排除的意见保留出处。
    excluded = stored["_excluded_scope"][0]
    assert excluded["来源编号"] == "RISK-9002"
    assert excluded["条文位置"] == "第7条"

    # 签章按条文逐条生成，范围只含批准项。
    stamps = StampService().get_stamps_by_approval(approval["登记编号"])
    assert len(stamps) == 2
    assert {tuple(s["_positions"]) for s in stamps} == {("第7条",), ("第11条",)}
    for stamp in stamps:
        assert all(
            item["建议编号"] != "REPL-9002" for item in stamp["_approved_scope"]
        )

    # 审批重试不叠加签章条目。
    ApprovalService().run_action(approval["id"], "审批通过")
    assert len(StampService().get_stamps_by_approval(approval["登记编号"])) == 2


def test_stamp_register_requires_target_body_and_matches_scope():
    from tests.scene_fixtures import BODY_V3, build_scene, make_receipt
    from app.services.approval import ApprovalService
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.services.stamp import StampService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )
    ApprovalService().run_action(approval["id"], "审批通过")
    stamps = StampService().get_stamps_by_approval(approval["登记编号"])
    clause_11_stamp = next(s for s in stamps if s["_positions"] == ["第11条"])

    # v3 正文还没登记时，任何签章都不能办。
    allowed, message = StampService().register_use(clause_11_stamp["id"])
    assert allowed is None
    assert "当前正文为 v2" in message

    # 补齐 v3 正文后，第 11 条可以单独先办。
    text, missing = ContractTextService().create_entry({
        "关联合同": "2026年度软件开发服务合同", "版本号": "v3", "正文": BODY_V3,
    })
    assert text is not None, missing
    ContractTextService().run_action(text["id"], "定稿")

    allowed, message = StampService().register_use(clause_11_stamp["id"])
    assert allowed is not None, message
    assert allowed["status"] == "已确认"
    assert allowed["_positions"] == ["第11条"]

    scope = StampService().approved_scope_for_approval(approval["登记编号"])
    assert scope["stamped_positions"] == ["第11条"]
    assert {item["条文位置"] for item in scope["scope"]} == {"第7条", "第11条"}

    # 重复登记用章不新增签章记录。
    before = len(store.rows("stamp"))
    again, message = StampService().register_use(clause_11_stamp["id"])
    assert again is not None
    assert "未重复登记" in message
    assert len(store.rows("stamp")) == before


def test_stamp_rejects_body_with_excluded_alternative():
    from tests.scene_fixtures import BODY_V3_EXCLUDED, build_scene, make_receipt
    from app.services.approval import ApprovalService
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )
    ApprovalService().run_action(approval["id"], "审批通过")

    # 第 7 条正文写入被排除的 15% 版本，不能定稿。
    text, missing = ContractTextService().create_entry({
        "关联合同": "2026年度软件开发服务合同",
        "版本号": "v3", "正文": BODY_V3_EXCLUDED,
    })
    assert text is None
    assert any("未批准的互斥替换" in msg for msg in missing)


# ---------------------------------------------------------------------------
# 报告晚到 / 源版本更新
# ---------------------------------------------------------------------------
def test_late_report_cannot_rewrite_newer_body():
    from tests.scene_fixtures import BODY_V2, CONTRACT
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService

    # 旧报告仍引用 v1 的 12% 文本；先把它作为一条历史建议挂上去。
    from tests.scene_fixtures import make_suggestion, make_risk_source

    risk = make_risk_source(
        code="RISK-8800", position="第7条",
        resolution="甲方违约的，按合同总额的12%向乙方支付违约金。",
        source_version="v1",
    )
    make_suggestion(
        code="REPL-8800", position="第7条",
        replacement="甲方违约的，按合同总额的12%向乙方支付违约金。",
        source_type="风险记录", source_code="RISK-8800", source_id=risk["id"],
        source_version="v1",
        quote="甲方违约的，按合同总额的12%向乙方支付违约金。",
    )

    # 当前正文已是 v2（20%），旧建议必须被标为需重新生成，不能按 v1 原文送审。
    receipt, errors = RevisionReceiptService().create_entry({
        "关联合同": CONTRACT, "目标版本": "v3",
        "建议编号": ["REPL-8800"],
    })
    assert receipt is None, "旧版本建议不应进入可核认回执"
    assert any("不一致" in msg or "重新生成" in msg for msg in errors)


def test_late_report_after_approval_does_not_rewrite_body():
    from tests.scene_fixtures import BODY_V3, CONTRACT, build_scene, make_receipt
    from app.services.approval import ApprovalService
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )
    ApprovalService().run_action(approval["id"], "审批通过")

    text, missing = ContractTextService().create_entry({
        "关联合同": CONTRACT, "版本号": "v3", "正文": BODY_V3,
    })
    assert text is not None, missing
    ContractTextService().run_action(text["id"], "定稿")

    # 报告晚到后试图把 v3 覆盖回旧文本，必须被拒绝。
    overwrite, errors = ContractTextService().create_entry({
        "关联合同": CONTRACT, "版本号": "v3",
        "正文": BODY_V3.replace("15%", "20%"),
    })
    assert overwrite is None
    assert any("已登记" in msg or "不能覆盖" in msg for msg in errors)

    old_version, errors = ContractTextService().create_entry({
        "关联合同": CONTRACT, "版本号": "v1", "正文": BODY_V3,
    })
    assert old_version is None
    assert any("已登记" in msg or "必须晚于" in msg for msg in errors)


def test_source_version_update_flags_suggestion_needs_regeneration():
    from tests.scene_fixtures import CONTRACT, build_scene, make_receipt
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.store import store

    build_scene()
    # 正文 v3 把第 7 条改成 15%，旧的 20% 建议必须失效。
    text, missing = ContractTextService().create_entry({
        "关联合同": CONTRACT, "版本号": "v3",
        "正文": "第7条 违约责任\n甲方违约的，按合同总额的15%向乙方支付违约金。\n"
                "第11条 保密义务\n双方对履约中知悉的商业秘密承担保密义务，保密期限为三年。",
    })
    assert text is not None, missing
    ContractTextService().run_action(text["id"], "定稿")

    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥"}],
        target_version="v4",
    )
    assert receipt is not None, errors
    for item in receipt["_items"]:
        if item["条文位置"] == "第7条":
            assert item["状态"] in ("来源版本已更新", "需重新生成")


def test_later_version_cannot_reintroduce_excluded_text():
    from tests.scene_fixtures import (
        BODY_V3, CONTRACT, build_scene, make_receipt,
    )
    from app.services.approval import ApprovalService
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )
    ApprovalService().run_action(approval["id"], "审批通过")

    text, missing = ContractTextService().create_entry({
        "关联合同": CONTRACT, "版本号": "v3", "正文": BODY_V3,
    })
    assert text is not None, missing
    ContractTextService().run_action(text["id"], "定稿")

    # 报告晚到后的 v4 又想写回被排除的 15%，必须被拒绝。
    later, errors = ContractTextService().create_entry({
        "关联合同": CONTRACT, "版本号": "v4",
        "正文": BODY_V3.replace("10%", "15%"),
    })
    assert later is None
    assert any("未批准的互斥替换" in msg for msg in errors)


def test_approval_still_passes_after_target_body_written_first():
    from tests.scene_fixtures import BODY_V3, CONTRACT, build_scene, make_receipt
    from app.services.approval import ApprovalService
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )

    # 先补齐目标版本正文，审批仍以登记时冻结的源版本核对，不应被目标正文改判。
    text, missing = ContractTextService().create_entry({
        "关联合同": CONTRACT, "版本号": "v3", "正文": BODY_V3,
    })
    assert text is not None, missing
    ContractTextService().run_action(text["id"], "定稿")

    approved, message = ApprovalService().run_action(approval["id"], "审批通过")
    assert approved is not None, message
    stored = store.find("revision_receipt", receipt["id"])
    assert {item["建议编号"] for item in stored["_approved_scope"]} == {
        "REPL-9001", "REPL-9031"
    }


def test_receipt_hold_rejects_stamp_before_approval():
    from tests.scene_fixtures import build_scene, make_receipt
    from app.services.revision_receipt import RevisionReceiptService
    from app.services.stamp import StampService
    from app.store import store

    build_scene()
    receipt, errors = make_receipt(
        ["REPL-9001", "REPL-9002", "REPL-9031"],
        excluded=[{"建议编号": "REPL-9002", "排除原因": "互斥，采纳 10%"}],
    )
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )
    assert StampService().get_stamps_by_approval(approval["登记编号"]) == []

    # 审批节点尚未通过时，即使人为造一条签章记录也不能登记用章。
    with store.edit("stamp"):
        rows = store.rows("stamp")
        fake_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        rows.append({
            "id": fake_id, "签章类型": "合同专用章", "用章时间": "",
            "用章人员": "张法务", "审批单号": approval["登记编号"],
            "登记编号": f"STAM-{fake_id:04d}", "负责人": "张法务",
            "生效版本": "v3", "备注说明": "", "status": "草稿",
            "pending": True, "abnormal": False,
            "_approval_id": approval["id"], "_positions": ["第11条"],
        })
    allowed, message = StampService().register_use(fake_id)
    assert allowed is None
    assert "尚未审批通过" in message


def test_independent_risk_can_be_stamped_first():
    from tests.scene_fixtures import BODY_V3, make_suggestion, make_receipt, make_source_opinion
    from app.services.approval import ApprovalService
    from app.services.contract_text import ContractTextService
    from app.services.revision_receipt import RevisionReceiptService
    from app.services.stamp import StampService
    from app.store import store

    opinion = make_source_opinion()
    make_suggestion(
        code="REPL-9031", position="第11条",
        replacement="双方对履约中知悉的商业秘密承担保密义务，保密期限为两年。",
        source_type="外聘意见", source_code="EXTE-9001", source_id=opinion["id"],
    )
    receipt, errors = make_receipt(["REPL-9031"])
    assert receipt is not None, errors
    RevisionReceiptService().run_action(receipt["id"], "提交审批")
    approval = next(
        a for a in store.rows("approval") if a.get("_receipt_id") == receipt["id"]
    )
    ApprovalService().run_action(approval["id"], "审批通过")

    text, missing = ContractTextService().create_entry({
        "关联合同": "2026年度软件开发服务合同", "版本号": "v3", "正文": BODY_V3,
    })
    assert text is not None, missing
    ContractTextService().run_action(text["id"], "定稿")

    stamps = StampService().get_stamps_by_approval(approval["登记编号"])
    assert len(stamps) == 1
    allowed, message = StampService().register_use(stamps[0]["id"])
    assert allowed is not None, message
    assert allowed["status"] == "已确认"
