"""发布审定的阶段 2 目录变更，通过 CatalogEditor 校验、试算并生成版本。"""

from __future__ import annotations

import argparse
import sys
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalog.editor import CatalogEditor, _JSON_FILES, _json_bytes
from clean_short_aliases import plan_alias_changes
from db_connector import SQLiteConnector
from project_paths import CATALOG_DIR, DB_PATH

APPROVED_ALIASES = {
    "dwd_coll_ptp.promised_amount": ["承诺金额", "承诺还款金额"],
    "dwd_coll_ptp.actual_paid_amount": ["承诺实还金额"],
    "dwd_coll_ptp.actual_paid_date": ["承诺实还日期"],
    "dwd_mkt_coupon_grant.coupon_status": ["优惠券状态", "券状态"],
    "dwd_mkt_coupon_grant.face_value": ["券面额", "面值"],
    "dwd_repay_early_settlement.settlement_time": ["结清时间"],
    "dwd_user_city_level_hist.is_current": ["当前有效"],
    "dwd_user_tag.is_repeat_borrower": ["复借用户", "复借客户"],
    "dwd_user_tag.high_value_flag": ["高价值客户", "高价值用户"],
    "dwd_user_tag.price_sensitive_flag": ["价格敏感客户"],
    "dwd_user_tag.coupon_responder_flag": ["用过优惠券的客户"],
}

CHARGE_COMPONENTS = {
    "rev_repay_interest_amt": ("还款实收利息", "paid_interest"),
    "rev_repay_fee_amt": ("还款实收服务费", "paid_fee"),
    "rev_repay_penalty_amt": ("还款实收罚息", "paid_penalty"),
}

# 依赖是已登记的上游口径。分子、分母保留 SQL 内实际使用的队列和去重粒度。
CUSTOM_LINEAGE = {
    "credit_to_loan_user_rate": (
        ["credit_suc_user_cnt", "loan_suc_user_cnt"],
        "获批授信中至少一笔借款成功放款的去重用户数", "按授信申请日归属的获批授信去重用户数",
    ),
    "credit_to_loan_order_rate": (
        ["credit_suc_order_cnt", "loan_suc_order_cnt"],
        "至少一笔借款成功放款的获批授信申请数，每笔授信只计一次", "按授信申请日归属的获批授信申请数",
    ),
    "credit_high_risk_apply_rate": (
        ["credit_apply_order_cnt"], "申请日有效风险等级为高风险的授信申请数", "能匹配申请日有效风险版本的授信申请数",
    ),
    "credit_high_risk_curr_rate": (
        ["credit_apply_order_cnt"], "观测日最新风险等级为高风险的授信申请数", "能关联当前用户信息的授信申请数",
    ),
    "risk_m1_order_rate": (
        ["loan_suc_order_cnt"], "至少一期未偿本金且逾期超过 30 天的在贷借款去重笔数", "至少一期仍欠本金的在贷借款去重笔数",
    ),
    "risk_m3_order_rate": (
        ["loan_suc_order_cnt"], "至少一期未偿本金且逾期超过 90 天的在贷借款去重笔数", "至少一期仍欠本金的在贷借款去重笔数",
    ),
    "risk_fpd7_order_rate": (
        ["loan_suc_order_cnt"], "成熟队列中首期逾期超过 7 天的借款笔数", "首期应还日距观测日超过 7 天的成功放款笔数",
    ),
    "risk_fpd30_amt_rate": (
        ["loan_suc_amt"], "成熟队列中首期逾期超过 30 天的合同放款本金", "首期应还日距观测日超过 30 天的合同放款本金",
    ),
    "risk_ever_overdue_order_rate": (
        ["loan_suc_order_cnt"], "成熟队列中曾有任一期逾期的借款去重笔数", "首期应还日早于观测日的成功放款笔数",
    ),
    "risk_roll_m0_m1_rate": (
        ["loan_suc_order_cnt"], "M0 起始队列中次月末仍在贷且进入 M1 的借款观察对数", "起始月末在贷且处于 M0 的借款观察对数",
    ),
    "risk_roll_m1_m2_rate": (
        ["loan_suc_order_cnt"], "M1 起始队列中次月末仍在贷且进入 M2 的借款观察对数", "起始月末在贷且处于 M1 的借款观察对数",
    ),
    "repay_early_settle_order_rate": (
        ["loan_suc_order_cnt"], "符合资格且完成提前结清的借款笔数", "成功放款、首期已到期且产品支持提前结清的借款笔数",
    ),
    "repay_extension_order_rate": (
        ["loan_suc_order_cnt"], "符合资格且展期已生效的借款笔数", "成功放款、首期已到期且产品支持展期的借款笔数",
    ),
    "coll_entry_order_rate": (
        ["loan_suc_order_cnt", "coll_entry_case_cnt"],
        "成熟队列中至少有一个入催案件的借款去重笔数", "首期应还日距观测日超过 30 天的成功放款笔数",
    ),
}

ACTIONS = [
    ["结清", "还清", "还完"],
    ["展期", "延期", "顺延"],
    ["催回", "追回", "回收"],
    ["入催", "进催收"],
]
HANDBOOK_SECTION = """## [DOC-1.13] 产品适用与费率配置规则

借款产品期限范围、额度上下限以及是否允许提前结清和展期，以 `dim_loan_product` 中对应产品的有效配置为准。
实际办理提前结清或展期时，先核对产品是否适用，再查相应业务明细确认是否已办理完成或生效。

风险定价档位、按风险等级配置的定价方案和服务费率查 `dim_loan_pricing_tier`。
按产品、风险档位及业务发生日匹配有效配置版本。配置费率用于解释定价规则，实收费用口径须依据相应业务流水或标准指标。
"""


def update_metrics(editor, data):
    cards = data["metrics"]["metrics"]
    index = {card["metric_id"]: card for card in cards}
    changed = []
    original = index["rev_repay_charge_amt"]
    for identifier, (label, expression) in CHARGE_COMPONENTS.items():
        candidate = dict(original, metric_id=identifier, name=label, measure_expr=expression,
                         aliases=[], business_definition=f"加总分期还款中的{label.removeprefix('还款')}。",
                         calculation_notes="按还款实收口径统计，排除未来计划收款和分期偿还本金。")
        cards.append(candidate)
        changed.append(candidate)
    rate = index["rev_all_in_charge_rate"]
    rate["formula"] = rate["formula"].replace("{rev_repay_charge_amt}", " + ".join(f"{{{key}}}" for key in CHARGE_COMPONENTS))
    charge_index = rate["depends_on"].index("rev_repay_charge_amt")
    rate["depends_on"][charge_index:charge_index + 1] = list(CHARGE_COMPONENTS)
    changed.append(rate)
    for identifier, (dependencies, numerator, denominator) in CUSTOM_LINEAGE.items():
        candidate = index[identifier]
        candidate.update(depends_on=dependencies, lineage_components={"numerator": numerator, "denominator": denominator})
        changed.append(candidate)
    linked_card = index["risk_open_principal_amt"]
    linked = linked_card["linked_dimensions"]
    linked.pop("join_alias")
    linked.pop("join_on")
    history = linked["historical_snapshot"]
    history["extra_where"] = [expression.replace("l.", "dwd_loan_application.") for expression in history["extra_where"]]
    changed.append(linked_card)
    for card in changed:
        # 预览新卡与改动卡，保留既有卡声明的指标主表。
        preview = editor._preview_metric(data, card)
        card.update(compiled_sql=preview["sql"], last_preview_value=preview["value"])
        if card in changed[:len(CHARGE_COMPONENTS) + 1]:
            card["sql_tables"] = preview["sql_tables"]
    return [card["metric_id"] for card in changed]


def publish(editor, *, apply=False):
    with editor._transaction():
        files, data = editor._load()
        original_count = len(data["metrics"]["metrics"])
        if original_count != 95 or b"DOC-1.13" in files["handbook.md"]:
            raise ValueError("此迁移只适用于审阅时的 95 项指标目录")
        scopes = data["entities"]["scopes"]
        phase2 = {table: entry for table, entry in data["entities"]["tables"].items() if table not in scopes["phase1"]}
        changes = plan_alias_changes({"entities": {"tables": phase2}}, APPROVED_ALIASES)
        if len(changes) != 34:
            raise ValueError(f"审定预期为 34 条短别名修改，当前候选为 {len(changes)} 条")
        for row in changes:
            table, column = row["table"], row["column"]
            editor._apply_field_patch(
                data, table, column, phase2[table]["fields"][column],
                {"short_aliases": row["after"]}, True, preserve_auto_source=True,
            )
        if any(field.get("review_status") == "pending_review" for table in data["entities"]["tables"].values()
               for field in table["fields"].values()):
            raise ValueError("应用审定目录后仍有待审字段")
        metric_ids = update_metrics(editor, data)
        enums = data["values"]["enums"]["dwd_user_tag.preferred_channel"]
        enums["mini_program"]["aliases"] = list(dict.fromkeys([*enums["mini_program"]["aliases"], "小程序"]))
        data["values"]["cleaning_rules"].append({
            "rule_id": "dwd_user_tag.preferred_channel",
            "table": "dwd_user_tag", "field": "preferred_channel", "mode": "enum_case_map",
            "rule": "去除首尾空白并统一大小写，再按枚举别名映射到规范渠道。",
            "fallback": None, "note": "APP 归入 app，小程序归入 mini_program。",
            "dirty_examples": ["APP", "小程序"],
        })
        data["policies"]["synonym_groups"].extend(deepcopy(ACTIONS))
        data["entities"]["tables"]["dws_loan_summary_daily"]["usage_scope"] = "explicit_only"
        editor._validate_for_save(data)
        summary = f"审定 {len(changes)} 个短别名，核验 {len(metric_ids)} 张更新的指标卡，补齐清洗、同义词和手册"
        if not apply:
            return {"summary": summary}
        updated = {**files,
                   **{_JSON_FILES[section]: _json_bytes(data[section])
                      for section in ("entities", "metrics", "values", "policies")},
                   "handbook.md": files["handbook.md"].rstrip() + b"\n\n" + HANDBOOK_SECTION.encode("utf-8")}
        return editor._commit(files, updated, "catalog", "stage2", summary,
                              {"metrics": original_count},
                              {"metrics": len(data["metrics"]["metrics"]), "fields": changes, "metric_ids": metric_ids})


def main():
    parser = argparse.ArgumentParser(description="校验并发布阶段 2 审定目录")
    parser.add_argument("--apply", action="store_true", help="发布目录版本，默认只校验")
    parser.add_argument("--catalog-dir", type=Path, default=CATALOG_DIR)
    parser.add_argument("--db-path", type=Path, default=DB_PATH)
    args = parser.parse_args()
    try:
        result = publish(CatalogEditor(args.catalog_dir, SQLiteConnector(args.db_path)), apply=args.apply)
    except (OSError, ValueError) as error:
        parser.exit(1, f"目录迁移失败（{error}）\n")
    print(result["summary"])
    if args.apply:
        print(f"已发布目录版本 {result['revision_id']}")


if __name__ == "__main__":
    main()
