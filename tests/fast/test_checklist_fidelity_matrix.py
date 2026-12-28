"""用公开问句及目录生成的人工清单，验证双环境中的入口保真。"""

import json
import unittest

from catalog.store import CatalogStore
from distractor_eval import _DistractorCatalog
from intake_router import analyze_and_route


# 每张表挑选两项常用维度及实库中存在的筛选值。两项分别互换分组与筛选角色。
_DIMENSIONS = {
    "dim_loan_pricing_tier": (("risk_level", "风险等级", "A"), ("config_version", "定价版本", "pricing_1")),
    "dim_loan_product": (("product_type", "产品类型", "cash_loan"), ("product_status", "运营状态", "active")),
    "dim_mkt_campaign": (("channel_code", "投放渠道", "mini_program"), ("campaign_status", "活动状态", "completed")),
    "dwd_coll_action": (("action_type", "触达方式", "phone"), ("contact_channel", "触达渠道", "sms")),
    "dwd_coll_case": (("queue_type", "催收方式", "in_house"), ("region", "大区", "east_china")),
    "dwd_coll_ptp": (("ptp_status", "承诺结果", "kept"), ("ptp_channel", "登记渠道", "phone")),
    "dwd_credit_application": (("product_type", "产品类型", "cash_loan"), ("channel", "渠道", "h5")),
    "dwd_credit_bureau_snapshot": (("bureau_risk_tier", "风险分层", "medium"), ("report_vendor", "报告供应方", "bureau_sim_a")),
    "dwd_loan_application": (("product_type", "产品类型", "cash_loan"), ("region", "大区", "east_china")),
    "dwd_mkt_coupon_grant": (("coupon_type", "券用途", "fee_discount"), ("issue_channel", "发放渠道", "mini_program")),
    "dwd_repay_early_settlement": (("settle_channel", "办理渠道", "mini_program"), ("settlement_status", "结清结果", "completed")),
    "dwd_repay_loan_extension": (("extension_status", "展期状态", "effective"), ("extension_channel", "办理渠道", "app")),
    "dwd_repay_schedule": (("repayment_status", "还款状态", "paid"), ("delinquency_bucket", "账龄组", "M0")),
    "dwd_user_city_level_hist": (("city_level", "城市等级", "second"), ("change_reason", "变更原因", "tier_review")),
    "dwd_user_info": (("channel", "注册渠道", "mini_program"), ("region", "大区", "west_china")),
    "dwd_user_risk_level_hist": (("risk_level", "风险等级", "B"), ("review_channel", "评估渠道", "app")),
    "dwd_user_tag": (("lifecycle_stage", "生命周期阶段", "repeat"), ("preferred_channel", "偏好渠道", "h5")),
    "dws_loan_summary_daily": (("product_type", "产品类型", "cash_loan"), ("region", "大区", "east_china")),
    "dws_mkt_channel_cost_daily": (("channel", "投放渠道", "mini_program"), ("currency", "币种", "CNY")),
    "dws_risk_vintage_monthly": (("product_type", "产品类型", "cash_loan"), ("mob", "账龄月数", 3)),
}

# 这些指标的主表与时间字段同源。逐时间字段验证显式口径能覆盖指标默认时间。
_TIME_METRICS = {
    "dwd_coll_action": "coll_call_completed_cnt",
    "dwd_coll_case": "coll_entry_case_cnt",
    "dwd_coll_ptp": "coll_ptp_kept_cnt",
    "dwd_credit_application": "credit_apply_order_cnt",
    "dwd_loan_application": "loan_apply_order_cnt",
    "dwd_mkt_coupon_grant": "mkt_coupon_grant_cnt",
    "dwd_repay_early_settlement": "repay_early_settle_amt",
    "dwd_repay_loan_extension": "repay_extension_amt",
    "dwd_repay_schedule": "repay_due_inst_cnt",
    "dwd_user_info": "user_reg_cnt",
    "dws_mkt_channel_cost_daily": "mkt_acq_cost_amt",
}

_SELECTIONS = {"time_conditions": "time_event", "group_by": "field", "filters": "field", "metrics": "metric_id"}
_PERIODS = {
    "2025年12月": ("2025-12-01", "2026-01-01"),
    "2025年第二季度": ("2025-04-01", "2025-07-01"),
    "2026年3月": ("2026-03-01", "2026-04-01"),
    "2026年5月": ("2026-05-01", "2026-06-01"),
    "2026年": ("2026-01-01", "2027-01-01"),
}


def _metric(raw, metric_id=None, *, expression=None, identifier="m1"):
    item = {"id": identifier, "raw_text": raw, "metric_id": metric_id}
    if expression:
        item["expression_hint"] = expression
    return item


def _time(period, field, evidence=None):
    start, end = _PERIODS[period.replace(" ", "")]
    item = {"raw_text": period, "time_event": field, "start": start, "end_exclusive": end, "time_mode": "range"}
    if evidence:
        item["evidence_text"] = evidence
    return item


def _group(raw, field):
    return {"raw_text": raw, "field": field, "grain": "raw"}


def _filter(raw, field, value, operator="="):
    return {"raw_text": raw, "field": field, "operator": operator, "value": value}


def _business_times(table):
    # 部分业务时间同时是联合主键的一列，目录以 time_role 标注其时间语义。
    for column, field in table["fields"].items():
        if (field["exposed"] and field.get("status") != "deprecated" and field.get("time_role") != "technical"
                and (field.get("semantic_role") == "time" or field.get("time_role"))):
            yield column, field["business_name"]


def _catalog_cases(catalog, tables):
    period = "2026年5月"
    for table in tables:
        name = table["table"]
        label = table["name"]
        count = _metric("记录数", expression=f'COUNT({name}.{table["primary_key"][0]})')
        for column, event in _business_times(table):
            ref = f"{name}.{column}"
            yield f"自由时间/{ref}", f"按{event}统计{period}的{label}记录数。", {
                "metrics": [count], "time_conditions": [_time(period, ref)],
            }
            if name in _TIME_METRICS:
                metric_id = _TIME_METRICS[name]
                metric_name = catalog.get_metric(metric_id)["name"]
                yield f"指标时间/{ref}", f"按{event}统计{period}的{metric_name}。", {
                    "metrics": [_metric(metric_name, metric_id)],
                    "time_conditions": [_time(period, ref, event)],
                }

        first, second = _DIMENSIONS[name]
        for group, condition in ((first, second), (second, first)):
            group_column, group_label, _ = group
            column, field_label, value = condition
            group_text = f"按{group_label}分组"
            filter_text = f"{field_label}为{value}"
            yield f"维度/{name}.{group_column}/{column}", f"{label}中仅看{filter_text}的记录，{group_text}统计记录数。", {
                "metrics": [count],
                "group_by": [_group(group_text, f"{name}.{group_column}")],
                "filters": [_filter(filter_text, f"{name}.{column}", value)],
            }


def _review_cases():
    early = "dwd_repay_early_settlement"
    loan = "dwd_loan_application"
    coupon = "dwd_mkt_coupon_grant"
    city = "dwd_user_city_level_hist"
    vintage = "dws_risk_vintage_monthly"
    cost = "dws_mkt_channel_cost_daily"
    channel = _filter("小程序渠道", f"{cost}.channel", "mini_program")
    return [
        ("Q1", "2025年12月提交提前结清申请的借款有多少笔？", {
            "time_conditions": [_time("2025年12月", f"{early}.request_time", "提交提前结清申请")],
            "metrics": [_metric("借款有多少笔", expression=f"COUNT(DISTINCT {early}.loan_apply_id)")],
        }),
        ("Q2", "2026年3月各产品类型的平均放款本金是多少？", {
            "time_conditions": [_time("2026年3月", f"{loan}.disbursement_time", "放款")],
            "group_by": [_group("各产品类型", f"{loan}.product_type")],
            "metrics": [_metric("平均放款本金", "loan_avg_amt")],
        }),
        ("Q3", "2026年5月发的券里还没领取的有多少张？", {
            "time_conditions": [_time("2026年5月", f"{coupon}.grant_time", "发的券")],
            "filters": [_filter("还没领取", f"{coupon}.claim_time", None, "is_null")],
            "metrics": [_metric("有多少张", expression=f"COUNT({coupon}.coupon_id)")],
        }),
        ("Q4", "2026年5月因城市分级调整换过城市等级的用户有多少？", {
            "time_conditions": [_time("2026年5月", f"{city}.valid_from", "因城市分级调整换过城市等级")],
            "filters": [_filter("因城市分级调整", f"{city}.change_reason", "tier_review")],
            "metrics": [_metric("用户有多少", expression=f"COUNT(DISTINCT {city}.user_id)")],
        }),
        ("Q5", "放款月在2025年第二季度、账龄满3个月的批次，一共包含多少笔借款？", {
            "time_conditions": [_time("2025年第二季度", f"{vintage}.cohort_month", "放款月")],
            "filters": [_filter("账龄满3个月", f"{vintage}.mob", 3)],
            "metrics": [_metric("一共包含多少笔借款", expression=f"SUM({vintage}.loan_cnt)")],
        }),
        ("Q6", "2026年3月小程序渠道的投放总花费和带来的注册人数各是多少？", {
            "time_conditions": [_time("2026年3月", f"{cost}.stat_date")],
            "filters": [channel],
            "metrics": [_metric("投放总花费", "mkt_acq_cost_amt"),
                        _metric("带来的注册人数", "mkt_ad_reg_user_cnt", identifier="m2")],
        }),
        ("Q7/MT15", "2026 年小程序渠道每拉来一个新注册用户，平均花多少钱？", {
            "time_conditions": [_time("2026 年", f"{cost}.stat_date")],
            "filters": [channel],
            "metrics": [_metric("每拉来一个新注册用户，平均花多少钱", "mkt_reg_cost_avg_amt")],
        }),
        ("Q8", "2026年获客费用一共花了多少钱？", {
            "time_conditions": [_time("2026年", f"{cost}.stat_date")],
            "metrics": [_metric("获客费用一共花了多少钱", "mkt_acq_cost_amt")],
        }),
    ]


def _distractors():
    tables = {}
    for index in range(90):
        tables[f"mock_calendar_{index:03d}"] = {
            "name": f"日期月度维表{index}",
            "default_time_field": "month",
            "fields": {
                "month": {"business_name": "月份", "semantic_role": "time", "time_role": "business", "time_grain": "month",
                          "time_aliases": ["按月", "放款月", "入催月"]},
                "stat_date": {"business_name": "统计日期", "semantic_role": "time", "time_role": "business",
                              "time_grain": "day", "time_aliases": ["日期", "统计日", "投放日期"]},
            },
        }
        tables[f"mock_business_{index:03d}"] = {
            "name": f"产品渠道大区统计表{index}",
            "search_aliases": ["借款", "优惠券", "投放", "用户", "注册人数"],
            "fields": {
                "product_id": {"business_name": "产品类型", "semantic_role": "dimension", "short_aliases": ["产品"]},
                "channel": {"business_name": "渠道", "semantic_role": "dimension", "short_aliases": ["投放渠道", "注册渠道"]},
                "region": {"business_name": "大区", "semantic_role": "dimension", "short_aliases": ["业务大区"]},
                "grant_date": {"business_name": "发放日期", "semantic_role": "time", "time_role": "business",
                               "time_grain": "day", "time_aliases": ["发的券", "发放时间"]},
            },
        }
    return tables


def _selections(checklist):
    return {section: [item.get(key) for item in checklist.get(section, ())]
            for section, key in _SELECTIONS.items()}


def _route(question, catalog, payload):
    model_reply = {"content": json.dumps({"intent": "data_query", **payload}, ensure_ascii=False)}

    def llm_caller(_stage, _question, messages, **_options):
        return {"content": "{}"} if '"supplement"' in messages[-1]["content"] else model_reply

    return analyze_and_route(question, catalog, llm_caller=llm_caller)


class ChecklistFidelityMatrixTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.baseline = CatalogStore(scope="all")
        cls.tables = cls.baseline.list_tables()
        cls.distractors = _distractors()
        cls.noisy = _DistractorCatalog(scope="all", distractor_tables=cls.distractors)
        cls.cases = [*_catalog_cases(cls.baseline, cls.tables), *_review_cases()]

    def test_correct_checklists_survive_baseline_and_180_distractor_tables(self):
        official = set(self.baseline.get_scope_tables())
        self.assertEqual(len(official), 20)
        self.assertEqual(set(_DIMENSIONS), official)
        self.assertEqual(len(self.distractors), 180)
        self.assertEqual(set(self.noisy.get_scope_tables()) - official, set(self.distractors))
        self.assertGreaterEqual(len(self.cases), 100)
        self.assertEqual(len({case for case, _, _ in self.cases}), len(self.cases))
        self.assertEqual(sum(case.startswith("自由时间/") for case, _, _ in self.cases), 54)

        for environment, catalog in (("原目录", self.baseline), ("180 张干扰表", self.noisy)):
            for case, question, payload in self.cases:
                with self.subTest(环境=environment, 用例=case):
                    expected = _selections(payload)
                    result = _route(question, catalog, payload)
                    actual = _selections(result["checklist"])
                    distractor_fields = {
                        value for section in ("time_conditions", "group_by", "filters")
                        for value in actual[section] if value and value.partition(".")[0] in self.distractors
                    }
                    self.assertFalse(distractor_fields, f"{question} 命中干扰字段 {sorted(distractor_fields)}")
                    self.assertEqual(actual, expected, f"{question}；路由 {result['route_reason']}")

    def test_deprecated_time_fields_are_replaced(self):
        replacements = {
            "dwd_credit_application.submit_ts": "dwd_credit_application.apply_time",
            "dwd_credit_application.approve_time_legacy": "dwd_credit_application.decision_time",
            "dwd_user_info.reg_dt_legacy": "dwd_user_info.register_time",
        }
        for catalog in (self.baseline, self.noisy):
            for ref, replacement in replacements.items():
                with self.subTest(字段=ref, 表数=len(catalog.get_scope_tables())):
                    table, column = ref.split(".")
                    metadata = catalog.get_field(table, column)
                    self.assertEqual(metadata["status"], "deprecated")
                    event = metadata["business_name"]
                    metric = catalog.get_metric(_TIME_METRICS[table])
                    period = "2026年5月"
                    question = f'按{event}统计{period}的{metric["name"]}。'
                    result = _route(question, catalog, {
                        "metrics": [_metric(metric["name"], metric["metric_id"])],
                        "time_conditions": [_time(period, ref, event)],
                    })
                    self.assertEqual(_selections(result["checklist"])["time_conditions"], [replacement])
