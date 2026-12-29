"""查询链路定义、执行时记录与按需读取技术详情。"""
from __future__ import annotations

import inspect
import json
import math
import re
import sqlite3
from collections import Counter, OrderedDict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from time import monotonic
from uuid import uuid4

if __package__ == "src":
    from .engine import tool_loop
    from .llm_audit import _redact, _request_secrets
    from .model_config import load_config
    from .project_paths import PROJECT_ROOT
    from .security_policy import effective_sensitive_columns
else:
    from engine import tool_loop
    from llm_audit import _redact, _request_secrets
    from model_config import load_config
    from project_paths import PROJECT_ROOT
    from security_policy import effective_sensitive_columns


FLOW_DEFINITION_VERSION = "3.0"
QUESTION_TIMEOUT_SECONDS = 35
INTAKE_RETRY_LIMIT = 1
SUPPLEMENT_LIMIT = 1
SEMANTIC_REVIEW_LIMIT = 1
FALLBACK_REWRITE_LIMIT = 1
FALLBACK_TIMEOUT_SECONDS = 8
ATTRIBUTION_MAX_ROUNDS = 8
ATTRIBUTION_MAX_TOKENS = 50_000
ATTRIBUTION_SOFT_TIMEOUT_SECONDS = 45
ATTRIBUTION_TIMEOUT_SECONDS = 55
ATTRIBUTION_VERIFY_RETRIES = 2
TRACE_FIELD_MAX_BYTES = 4_000
TRACE_MAX_BYTES = 100_000
TRACE_HISTORY_LIMIT = 200

_ENDS = {
    "verified": "已核实", "no_data": "暂无数据", "unverified": "答案未核实",
    "clarify": "等你确认", "rejected": "已拒答", "error": "查询失败",
}
_LANES = {
    "prepare": "接收与准备", "intake": "理解问题并选路", "direct": "标准指标直算",
    "loop": "模型工具循环", "policy": "制度问答", "attribution": "波动归因",
    "presentation": "整理结果",
}
# 编号、名称、执行者、分区、作用、输入、输出、判断规则。
_NODES = (
    ("ask", "接收提问", "程序", "prepare", "记录问句、观测日、范围并计时", "用户问句", "开始时间、单题时限",
     "单题最长 {question_seconds} 秒。"),
    ("rewrite", "追问改写与续跑", "程序，必要时模型", "prepare", "判断是否承接上文或恢复已点选口径",
     "会话摘要或澄清选项", "独立问句或锁定清单", "自由追问最多改写一次，限时 5 秒。点选直接续跑。"),
    ("time", "识别时间说法", "程序", "prepare", "将时间说法换算成起止日期", "用户问句", "已识别区间、未识别说法",
     "未识别的时间交给模型处理，答案不能标为已核实。"),
    ("guard", "安全硬规则", "程序", "prepare", "在调用模型前执行硬性安全检查", "用户问句", "安全规则命中情况",
     "命中硬性规则则拒答，其余继续。"),
    ("split", "拆成查询清单", "模型", "intake", "提取问句中的逐项要求", "提示词、目录候选", "查询清单",
     "格式错误可重试 {intake_retries} 次，仍失败则清单为空。"),
    ("map", "对应到目录", "程序", "intake", "匹配标准指标、字段、取值和统计时间", "查询清单", "映射清单及匹配程度",
     "逐项标记明确、推测、未匹配或有歧义。"),
    ("recheck", "安全复查", "程序", "intake", "按清单复查敏感信息和未来预测", "映射清单", "放行、歧义或拒答理由",
     "触及安全规则时拒答，已有歧义时直接进入歧义判断。"),
    ("omit", "漏列检查", "程序", "intake", "检查问句中尚未覆盖的要求", "问句、查询清单", "遗漏要求",
     "允许补拆 {supplements} 次，补拆后仍有遗漏则不走直算。"),
    ("supp", "补拆一次", "模型", "intake", "补充清单中的遗漏项", "遗漏要求", "补充项",
     "最多补拆 {supplements} 次，返回目录映射。"),
    ("ambig", "判断有没有歧义", "程序", "intake", "决定是否需要用户确认口径或时间", "候选项、问句依据", "歧义及澄清选项",
     "有待用户决断的歧义时先反问。"),
    ("route", "选择执行路径", "程序", "intake", "逐项检查直算条件并选择路径", "查询清单", "路径及选择理由",
     "复合题并行执行数据路径和制度检索。"),
    ("compile", "生成标准 SQL", "程序", "direct", "按指标目录编译标准查询", "清单、指标卡", "只读 SQL",
     "无法编译则转工具循环。"),
    ("exec", "只读执行", "程序", "direct", "执行标准查询", "SQL", "结果、耗时", "执行失败则转工具循环。"),
    ("dcheck", "直算核对", "程序", "direct", "对照清单和指标口径核对执行结果", "SQL、清单、结果", "逐条核对结论",
     "核对不通过则转工具循环。"),
    ("vqa", "参考已验证问答", "程序", "loop", "检索与目录兼容的历史已验证问答",
     "问句、当前目录", "最多两条只读参考", "仅日常查询执行，参考示例仍须经过完整交付核对。"),
    ("decide", "决定下一步", "模型", "loop", "决定查资料、试跑或提交", "对话及工具历史", "下一步操作",
     "主循环最多 {main_rounds} 轮，累计 {main_tokens} Token，软超时 {main_soft_seconds:g} 秒。"),
    ("tool", "查资料和试跑", "程序", "loop", "执行本轮全部资料和试跑工具", "工具名、参数", "各工具结果及耗时",
     "报错反馈给模型，敏感查询直接拒答。同一轮并行工具记一次。"),
    ("submit", "提交并执行 SQL", "程序", "loop", "执行准备交付的模型查询", "SQL", "结果或执行错误",
     "失败时退回模型修正。"),
    ("verify", "交付前核对", "程序", "loop", "核对 SQL、清单与结果", "SQL、清单、结果", "V0～V7 核对结论",
     "最多退回 {verify_retries} 次。程序无法判断时可发起语义复核。"),
    ("review", "语义复核", "模型", "loop", "复核程序无法判定的条件", "未确认的条件", "语义复核结果",
     "每题最多 {semantic_reviews} 次。"),
    ("fallback", "兜底作答", "程序，必要时模型", "loop", "整理可用结果或限时重写", "试跑、核对记录", "采用的数据及原因",
     "没有可用试跑时可在 {fallback_seconds} 秒内重写 {fallback_rewrites} 次，结果标明未核实。"),
    ("psearch", "检索制度手册", "程序", "policy", "查找相关手册章节", "制度子问题", "章节及匹配度",
     "无相关章节时如实说明。"),
    ("pread", "解读制度", "模型", "policy", "依据手册作答并标出处", "检索章节、复合题查数结果", "制度回答和引文",
     "复合题等待查数完成后解读，剔除无法定位的引文。"),
    ("attr_ctx", "归因拆解与算表", "程序", "attribution", "展开指标依赖，选择安全维度并计算变化", "指标、期间、目录", "拆解树及变化表",
     "按指标类型选择计算方法，屏蔽敏感和废弃字段。"),
    ("attr_decide", "归因研判", "模型", "attribution", "选择追查方向并提交结构化证据位置", "归因算表及试跑历史", "报告草稿与引用",
     "最多 {attribution_rounds} 轮，累计 {attribution_tokens} Token，软超时 {attribution_soft_seconds} 秒，单题上限 {attribution_seconds} 秒。"),
    ("attr_verify", "归因证据核对", "程序", "attribution", "核查来源、填充数字和校验数据边界", "草稿、归因算表、试跑证据", "核对结果与归因报告",
     "最多退回 {attribution_verify_retries} 次，依据真实执行结果填充数字。"),
    ("present", "整理结果", "程序", "presentation", "统一格式并呈现查询条件和最终状态", "原始结果、核对记录", "回答和状态",
     "依据执行结果与核对结论决定最终状态。"),
    ("chart", "自动图表与口径卡", "程序", "presentation", "按查数结果推荐图表并整理来源",
     "结果、核对标记、目录口径", "图表规格、口径卡", "未核实、空结果或含非有限数值时仅提供表格。"),
)


def _edge(source, target, condition, suffix="", *, style="normal", parallel=None):
    return {
        "id": f"{source}_to_{target}{suffix}", "from": source, "to": target,
        "condition": condition, "style": style, "parallel": parallel,
    }


# 并行条件由执行方在记录时声明，路径上的普通边可用于任意分支。
EDGES = (
    _edge("ask", "time", "单轮提问"), _edge("ask", "rewrite", "会话提问或点选澄清选项"),
    _edge("rewrite", "time", "以独立问句继续"), _edge("rewrite", "map", "使用已确认的查询清单续跑"),
    _edge("time", "guard", "提取时间完成"),
    _edge("guard", "split", "安全硬规则放行"), _edge("split", "split", "格式错误，重试", style="return"),
    _edge("split", "map", "取得清单或用空清单继续"), _edge("map", "recheck", "目录映射完成"),
    _edge("recheck", "omit", "安全复查放行"), _edge("recheck", "ambig", "已发现歧义"),
    _edge("omit", "supp", "存在遗漏且可补拆", style="return"), _edge("supp", "map", "重新映射"),
    _edge("omit", "ambig", "漏列检查结束"), _edge("ambig", "route", "可继续执行"),
    _edge("ambig", "present", "需要用户确认"),
    _edge("route", "compile", "标准指标直算", parallel="data"),
    _edge("route", "decide", "评测模式需要使用模型工具", parallel="data"),
    _edge("route", "vqa", "日常查询需要使用模型工具", parallel="data"),
    _edge("vqa", "decide", "已完成参考检索，开始工具循环"),
    _edge("route", "psearch", "需要检索制度，复合题并行查数", parallel="policy"),
    _edge("route", "attr_ctx", "需要波动归因", parallel="data"),
    _edge("route", "fallback", "进入数据执行前已耗尽预算", style="fallback", parallel="data"),
    *(_edge(source, "fallback", "直算结束后模型预算已耗尽", style="fallback")
      for source in ("compile", "exec", "dcheck")),
    _edge("compile", "exec", "生成标准查询"), _edge("exec", "dcheck", "标准查询执行成功"),
    *(_edge(node, "decide", "评测模式下直算未完成，转工具循环", style="fallback")
      for node in ("compile", "exec", "dcheck")),
    *(_edge(node, "vqa", "日常查询直算未完成，转工具循环并检索参考", style="fallback")
      for node in ("compile", "exec", "dcheck")),
    _edge("decide", "decide", "模型未提交可执行操作，继续决策", style="return"),
    _edge("tool", "submit", "执行完探查工具后提交 SQL"),
    _edge("tool", "verify", "预算用完，核对最后一次试跑"),
    _edge("decide", "verify", "预算用完，核对已完成的试跑"),
    _edge("tool", "fallback", "试跑结束时预算用完", style="fallback"),
    _edge("submit", "fallback", "执行失败且预算用完", style="fallback"),
    _edge("decide", "tool", "执行一批工具"), _edge("tool", "decide", "返回本轮工具结果"),
    _edge("decide", "submit", "模型提交 SQL"), _edge("submit", "verify", "查询执行成功"),
    _edge("submit", "decide", "查询执行失败", style="return"),
    _edge("verify", "review", "程序无法判断"), _edge("review", "verify", "合并语义复核结果"),
    _edge("verify", "decide", "退回修正", style="return"),
    _edge("verify", "fallback", "退回预算用完", style="fallback"),
    _edge("decide", "fallback", "工具循环预算用完", style="fallback"),
    _edge("psearch", "pread", "检索已完成；复合题的数据路径也已完成"),
    _edge("psearch", "present", "未找到相关章节"),
    _edge("attr_ctx", "fallback", "算表占用归因预算，直接整理已取得证据", style="fallback"),
    _edge("attr_ctx", "attr_decide", "算表完成"), _edge("attr_ctx", "present", "归因取数失败或无数据"),
    _edge("attr_decide", "attr_decide", "未提交工具操作，提示模型重试", style="return"),
    _edge("attr_decide", "tool", "继续试跑或查询归因资料"),
    _edge("tool", "attr_decide", "返回归因所需的工具结果"),
    _edge("tool", "attr_verify", "工具执行完成，核对同轮提交的报告"),
    _edge("attr_verify", "fallback", "归因报告核对失败且退回预算耗尽", style="fallback"),
    _edge("attr_decide", "attr_verify", "提交归因报告"),
    _edge("attr_decide", "fallback", "归因循环预算用完", style="fallback"),
    _edge("attr_verify", "attr_decide", "证据核对退回", style="return"),
    *(_edge(node, "present", condition)
      for node, condition in (("dcheck", "直算已核对"), ("verify", "交付核对通过"),
                              ("fallback", "兜底完成"), ("pread", "制度解读完成"),
                              ("attr_verify", "归因核对完成"))),
    *(_edge(node, "pread", "复合题的数据路径结束，制度检索完成后解读", parallel="join")
      for node in ("dcheck", "verify", "fallback", "attr_verify", "attr_ctx")),
    *(_edge(node, "present", "触及敏感数据，立即拒答", "_rejected", style="reject")
      for node in ("guard", "recheck", "exec", "dcheck", "tool", "submit", "verify", "fallback", "attr_ctx", "attr_verify")),
    *(_edge("present", end, label) for end, label in _ENDS.items()),
    _edge("present", "chart", "查数结果可整理图表和口径"),
    *(_edge("chart", end, _ENDS[end]) for end in ("verified", "no_data", "unverified")),
)
_EDGE_INDEX = {edge["id"]: edge for edge in EDGES}
_TRANSITIONS = {(edge["from"], edge["to"]) for edge in EDGES}
_NODE_IDS = frozenset(node[0] for node in _NODES)
_INCOMPLETE = "链路记录不完整"
_TRUNCATED = "…（已截断，完整内容见技术详情）"
_MASK = "********"
_TRACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_CREDENTIAL = re.compile(
    r"""(?ix)\b(password|passwd|(?:client[_-]?)?secret|(?:x[_-]?)?api[_-]?key|
             access[_-]?token|refresh[_-]?token|authorization)\b["']?\s*[:=] *"""
    r"""(?:bearer\s+)?(?:"[^"]*"|'[^']*'|[^\s,;}`]+)"""
)
_KEY_TOKEN = re.compile(r"(?i)\b(?:sk-[a-z0-9_-]{8,}|gh[pousr]_[a-z0-9_]{12,}|AKIA[A-Z0-9]{16})\b")
_EXTRA_SECRET_KEYS = frozenset({"password", "passwd", "secret", "client_secret", "refresh_token", "token"})
_DATA_END_NODES = frozenset(edge["from"] for edge in EDGES if edge["parallel"] == "join")


def get_end_label(end):
    return _ENDS[end]


_NODE_GUIDES = {
    "ask": "统一接住用户提问，固定本次观测日（as_of）、目录范围（全量或阶段 1）和单题总超时预算，后续所有相对时间换算和权限检查都以这里锁定为准。",
    "rewrite": "仅在多轮对话或点击澄清按钮时启用：若为自由追问，结合最近几轮对话将省略语改写为可独立执行的完整问句；若为用户点选了澄清选项，则直接锁定口径并续跑。",
    "time": "不依赖大模型，先用确定性程序把问句中的相对时间（如上月、近30天、今年以来）精确换算为半开日期区间 [开始, 结束)，无法确定的时间说法会标记出来防止误判为已核实。",
    "guard": "在调用任何大模型前执行硬性合规拦截：如果问句触及个人敏感列、写库请求或明确禁查规则，立即停止并给出标准化拒答说明，不消耗模型额度。",
    "split": "由轻量入口模型把自然语言问句拆成结构化「查询清单」（意图、涉及指标、时间条件、筛选条件、分组维度、排序与制度子问等），供后续程序逐项查表对齐。",
    "map": "纯程序把清单里的口语词逐项映射到统一语义目录中的标准指标卡、物理表字段、标准枚举码值和默认时间字段，并标记每项是精确匹配、别名匹配还是未匹配。",
    "recheck": "结合映射后的真实目录对象做二次安全与边界复查，例如识别隐性敏感字段、越权列或未来预测请求；如果已发现待确认的口径歧义，直接送入歧义判定。",
    "omit": "纯程序反向扫描原问句与已拆清单，检查是否遗漏了时间范围、限定条件、分组维度或关键业务词；若发现遗漏且未超过补拆上限，则触发一次补拆。",
    "supp": "仅当漏列检查发现问句中有未覆盖要求时触发，将遗漏词反馈给入口模型补全清单，随后重新回到目录映射进行程序核对。",
    "ambig": "基于共享别名和目录时间角色判断是否真的存在口径冲突（例如多个指标共享同一别名、或同一表存在多个业务时间字段）。确实无法唯一确定时才向用户发起反问澄清，不瞎猜。",
    "route": "纯程序按严格条件决定执行引擎：命中标准指标且筛选/分组可安全编译则走毫秒级「标准指标直算」；涉及波动原因分析走「波动归因」；问规则定义走「制度问答」；其余复杂自由取数走「模型工具循环」。",
    "compile": "不调用大模型，直接读取指标卡与目录关系，由程序确定性拼装标准只读 SQL（自动补齐固定过滤条件、时间半开区间、分母防除零和表关联），速度快且口径 100% 稳定。",
    "exec": "在只读权限和单题超时保护下执行标准 SQL，自动拦截敏感列与越权表访问；如果执行异常会自动降级转入工具循环处理。",
    "dcheck": "对直算产出的 SQL 和结果执行交付前程序核对（V1–V7 闸门），确保口径、时间区间、空值与结果形态全部与清单一致；通过即可直接交付并标为「已核实」。",
    "vqa": "仅在日常问数模式下运行（评测与盲测模式强制跳过），从人工审核通过的历史「已验证问答库」中检索目录版本兼容的参考 SQL，帮助模型少走弯路；参考结果仍须过完整核对。",
    "decide": "复杂自由取数的核心大脑：模型根据查询清单与目录工具返回的信息，自主决定先查表结构/取值/关联路径，还是试跑 SQL 或直接提交最终答案。",
    "tool": "统一执行本轮模型发起的所有目录查询和只读试跑工具（查表字段、枚举值、关联路径、试跑 SQL 等），所有工具严格受只读与敏感列白名单保护。",
    "submit": "执行模型正式提交的最终只读 SQL，获取完整结果集与耗时；若数据库报错，立即把错误信息退回给模型修正，不把错误直接抛给用户。",
    "verify": "用 sqlglot 语法树解析和目录规则逐项硬核对模型提交的 SQL（V0–V7：安全只读、表字段有效、时间区间、筛选口径、分组、防扇出、结果形态），绝不轻信模型自证。",
    "review": "仅当程序静态检查遇到自然语言语义边界难以完全判定时启用，发起一次轻量语义复核，并将结论合并回交付前核对闸门。",
    "fallback": "当轮次、时间或核对退回次数耗尽且未能完全通过核对时，优先整理最后一次可运行的试跑结果或做一次限时兜底，但强制标记「答案未核实」并说明原因，绝不冒充已核实。",
    "psearch": "纯程序在目录制度手册中按关键词与章节结构检索相关规则段落；复合题会与数据取数并行执行，缩短等待时间。",
    "pread": "结合检索到的制度章节（以及复合题已算出的真实数据结果）生成带章节出处的制度解读，程序会自动剔除无法定位到手册原文的虚假引文。",
    "attr_ctx": "纯程序先展开目标指标的组成与转化漏斗血缘，挑选合规维度并直接算出两期变化表（自动按指标类型选择可加贡献、去重差值或比率双效应分解）。",
    "attr_decide": "归因模型基于程序算好的两期变化表做最多两轮定向下钻或交叉试跑，然后提交带结构化证据引用（{{ref:编号}}）的归因报告草稿，禁止手写统计数字。",
    "attr_verify": "纯程序按真实算表与试跑结果把报告中的引用令牌替换为精确数字，并强制检查数字来源、主拖累环节一致性和外部归因边界（V-ATTR-1～3）。",
    "present": "把最终结果统一整理为清晰易读的中文回答、查询条件摘要、口径说明与最终核对状态徽章。",
    "chart": "仅针对核实通过且含有效数值的查数结果，按维度与指标形态自动推荐 KPI 卡、折线图、柱状图或占比图，并生成透明的口径出处卡。",
}


def get_flow_definition() -> dict:
    """返回图、节点规则与当前预算的独立快照。"""
    defaults = inspect.signature(tool_loop.run_tool_loop).parameters
    budgets = {
        "question_seconds": QUESTION_TIMEOUT_SECONDS, "intake_retries": INTAKE_RETRY_LIMIT,
        "supplements": SUPPLEMENT_LIMIT, "main_rounds": defaults["max_main_steps"].default,
        "main_tokens": tool_loop._MAX_TOTAL_TOKENS, "main_soft_seconds": defaults["soft_timeout_sec"].default,
        "verify_retries": defaults["max_verify_retries"].default, "semantic_reviews": SEMANTIC_REVIEW_LIMIT,
        "fallback_rewrites": FALLBACK_REWRITE_LIMIT, "fallback_seconds": FALLBACK_TIMEOUT_SECONDS,
        "attribution_rounds": ATTRIBUTION_MAX_ROUNDS, "attribution_tokens": ATTRIBUTION_MAX_TOKENS,
        "attribution_soft_seconds": ATTRIBUTION_SOFT_TIMEOUT_SECONDS, "attribution_seconds": ATTRIBUTION_TIMEOUT_SECONDS,
        "attribution_verify_retries": ATTRIBUTION_VERIFY_RETRIES,
    }
    nodes, counts = [], Counter()
    for identifier, name, actor, lane, purpose, inputs, outputs, rule in _NODES:
        nodes.append({"id": identifier, "name": name, "actor": actor, "swimlane": lane,
                      "purpose": purpose, "guide": _NODE_GUIDES.get(identifier, purpose),
                      "input": inputs, "output": outputs, "rule": rule.format(**budgets),
                      "x": 40 + 240 * list(_LANES).index(lane), "y": 60 + counts[lane] * 88})
        counts[lane] += 1
    return {
        "version": FLOW_DEFINITION_VERSION, "definition_version": FLOW_DEFINITION_VERSION, "nodes": nodes,
        "swimlanes": [{"id": key, "name": name} for key, name in _LANES.items()],
        "end_states": [{"id": key, "name": name, "x": 40 + 240 * len(_LANES), "y": 60 + index * 88}
                       for index, (key, name) in enumerate(_ENDS.items())],
        "edges": deepcopy(list(EDGES)), "budgets": budgets,
    }


def _json_bytes(value, *, ascii_only=False):
    return json.dumps(value, ensure_ascii=ascii_only, allow_nan=False).encode("utf-8")


def _clip(text, limit=TRACE_FIELD_MAX_BYTES):
    suffix = _TRUNCATED.encode("utf-8")
    return text.encode("utf-8")[:limit - len(suffix)].decode("utf-8", errors="ignore") + _TRUNCATED


def _summary(value):
    if isinstance(value, str):
        if len(value.encode("utf-8")) > TRACE_FIELD_MAX_BYTES:
            return _clip(value)
    elif len(_json_bytes(value)) > TRACE_FIELD_MAX_BYTES:
        if isinstance(value, list):
            marker = {"rule": _TRUNCATED} if value and isinstance(value[0], dict) else _TRUNCATED
            retained_items = []
            used = len(_json_bytes([marker]))
            for item in value:
                size = len(_json_bytes(item)) + 2
                if used + size > TRACE_FIELD_MAX_BYTES:
                    if isinstance(item, str) and not retained_items and used + 10 < TRACE_FIELD_MAX_BYTES:
                        text = _clip(item, TRACE_FIELD_MAX_BYTES - used - 10)
                        if len(_json_bytes([text])) <= TRACE_FIELD_MAX_BYTES:
                            return [text]
                    break
                retained_items.append(item)
                used += size
            return [*retained_items, marker]
        return _TRUNCATED
    return value


def _value(value):
    if isinstance(value, dict):
        return {str(key): _value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_value(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return "非有限数值"
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


class FlowRecorder:
    """调用方实时提供节点、所走出口和并行前驱。时间以本题起点为零。"""

    def __init__(self, *, trace_id=None, eval_mode=False, sensitive_terms=(), secrets=(), config=None, catalog=None):
        self.trace_id = uuid4().hex if trace_id is None else trace_id
        if not isinstance(self.trace_id, str) or not _TRACE_ID.fullmatch(self.trace_id):
            raise ValueError("链路编号格式无效")
        self.eval_mode = eval_mode
        self.created_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self.metadata = {}
        self._started = monotonic()
        self._lock = RLock()
        self._steps = []
        self._previous = {}
        self._visits = Counter()
        self._last = {}
        self._details = {}
        self._end = None
        self.incomplete = False
        self._definition = get_flow_definition()
        self._redaction_ready = True
        patterns = set()
        configured_secrets = ()
        try:
            if catalog is None:
                patterns.update(column for _, column in effective_sensitive_columns())
            else:
                catalog.reload_if_changed()
                patterns.update(column for _, column in effective_sensitive_columns(catalog._data["entities"]))
                aliases = catalog._data["policies"].get("guardrail_rules", {}).get("sensitive_column_aliases", {})
                patterns.update(str(alias) for alias in aliases)
            configured_secrets = _request_secrets(load_config() if config is None else config)
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
            self._mark_incomplete()
            self._redaction_ready = False
        patterns.update(str(term) for term in sensitive_terms if term)
        self._sensitive = re.compile("|".join(re.escape(term) for term in sorted(patterns, key=len, reverse=True)),
                                     re.IGNORECASE) if patterns else None
        self._secrets = tuple(sorted(set(configured_secrets)
                                     | {item for item in secrets if isinstance(item, str) and item},
                                     key=len, reverse=True))

    def _redact(self, value):
        if not self._redaction_ready:
            return "【已脱敏】"

        def scrub(item):
            if isinstance(item, str):
                if self._sensitive and self._sensitive.search(item):
                    return "【已脱敏】"
                item = _CREDENTIAL.sub(lambda match: match[1] + "=" + _MASK, item)
                return _KEY_TOKEN.sub(_MASK, item)
            if isinstance(item, dict):
                # 带受限列名的结果集可能以序列保存原始值，一并移除。
                columns = item.get("columns")
                if isinstance(columns, (tuple, list)) and self._sensitive and any(
                    self._sensitive.search(str(column)) for column in columns
                ):
                    return "【已脱敏】"
                sensitive_field = any(isinstance(item.get(key), str) and self._sensitive
                                      and self._sensitive.search(item[key]) for key in ("column", "field"))
                result = {}
                for key, val in item.items():
                    safe_key = scrub(key)
                    restricted = (safe_key == "【已脱敏】" or key.casefold().replace("-", "_") in _EXTRA_SECRET_KEYS
                                  or sensitive_field and key in {"value", "values", "actual", "expected"})
                    result[safe_key] = _MASK if restricted else scrub(val)
                return result
            if isinstance(item, list):
                return [scrub(part) for part in item]
            return item

        return scrub(_redact(_value(value), self._secrets))

    def _now_ms(self):
        return int((monotonic() - self._started) * 1000)

    def _mark_incomplete(self):
        self.incomplete = True

    @property
    def incomplete_reason(self):
        return _INCOMPLETE if self.incomplete else None

    @staticmethod
    def _exit_ids(exit_edge):
        return exit_edge if isinstance(exit_edge, (list, tuple)) else [exit_edge] if exit_edge is not None else []

    def _check_transition(self, prior, node):
        source = prior["node_id"]
        edge_ids = self._exit_ids(prior["exit_edge"])
        if (source, node) not in _TRANSITIONS or edge_ids and not any(
            _EDGE_INDEX.get(edge_id, {}).get("to") == node for edge_id in edge_ids
        ):
            self._mark_incomplete()

    def record_step(self, node_id, *, status="完成", started_ms=None, elapsed_ms=None,
                    input_summary=None, output_summary=None, checks=None, exit_edge=None,
                    raw_input=None, raw_output=None, prompt=None, model_reply=None,
                    branch=None, previous_seq=None, llm_call_count=0):
        """写入一次节点访问，返回 seq。并行分支或合流可显式传入一个或多个前驱。"""
        with self._lock:
            try:
                if branch is not None and not isinstance(branch, str):
                    self._mark_incomplete()
                    return None
                seq = len(self._steps) + 1
                if isinstance(previous_seq, int):
                    predecessors = [previous_seq]
                elif previous_seq is not None:
                    predecessors = list(previous_seq)
                else:
                    prior = self._last.get(branch)
                    predecessors = [prior] if prior is not None else []
                if (node_id not in _NODE_IDS or (not predecessors and (seq != 1 or node_id != "ask"))
                        or any(type(prior) is not int or not 1 <= prior < seq for prior in predecessors)):
                    self._mark_incomplete()
                if node_id not in _NODE_IDS:
                    return None
                now = self._now_ms()
                started = now if started_ms is None else max(0, int(started_ms))
                elapsed = max(0, now - started if elapsed_ms is None else int(elapsed_ms))
                safe_branch = _summary(self._redact(branch)) if branch is not None else None
                self._visits[node_id] += 1
                step = {"seq": seq, "node_id": node_id, "visit": self._visits[node_id],
                        "started_ms": started, "elapsed_ms": elapsed, "llm_call_count": llm_call_count}
                if safe_branch is not None:
                    step["branch"] = safe_branch
                self._set_step(step, status=status, input_summary=input_summary, output_summary=output_summary,
                               checks=checks, exit_edge=exit_edge, raw_input=raw_input, raw_output=raw_output,
                               prompt=prompt, model_reply=model_reply)
                self._steps.append(step)
                self._last[branch] = seq
                valid = [prior for prior in predecessors if type(prior) is int and 1 <= prior < seq]
                self._previous[seq] = valid
                if previous_seq is not None:
                    step["previous_seq"] = _summary(valid)
                for prior in valid:
                    self._check_transition(self._steps[prior - 1], node_id)
                hybrid = node_id == "pread" and any(
                    step["node_id"] == "route" and {edge.get("parallel") for edge in (
                        _EDGE_INDEX[edge_id] for edge_id in self._exit_ids(step["exit_edge"])
                    )} >= {"data", "policy"} for step in self._steps
                )
                if node_id == "pread" and (hybrid or len(valid) > 1):
                    entered = {self._steps[prior - 1]["node_id"] for prior in valid}
                    if "psearch" not in entered or not entered.intersection(_DATA_END_NODES):
                        self._mark_incomplete()
                return seq
            except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
                self._mark_incomplete()
                return None

    def _set_step(self, step, *, status, input_summary, output_summary, checks, exit_edge,
                  raw_input, raw_output, prompt, model_reply):
        for key, value in (("status", status), ("input_summary", input_summary),
                           ("output_summary", output_summary), ("checks", checks)):
            if value is not None or key not in step:
                step[key] = _summary(self._redact(value if value is not None else []))
        if exit_edge is not None or "exit_edge" not in step:
            edges = self._exit_ids(exit_edge)
            if (any(not isinstance(edge_id, str) or _EDGE_INDEX.get(edge_id, {}).get("from") != step["node_id"]
                    for edge_id in edges) or len(set(edges)) != len(edges)):
                self._mark_incomplete()
                step["exit_edge"] = None
            else:
                step["exit_edge"] = deepcopy(exit_edge)
        details = {key: self._redact(value) for key, value in (
            ("raw_input", raw_input), ("raw_output", raw_output), ("prompt", prompt), ("model_reply", model_reply)
        ) if value is not None}
        if details:
            reference = str(step["seq"])
            self._details.setdefault(reference, {}).update(details)
            step["detail_ref"] = reference

    def start_step(self, node_id, **kwargs):
        """在节点开始时分配序号，便于保留并发开始顺序。"""
        return self.record_step(node_id, status="running", **kwargs)

    def finish_step(self, seq, *, status="完成", elapsed_ms=None, input_summary=None,
                    output_summary=None, checks=None, exit_edge=None, raw_input=None, raw_output=None,
                    prompt=None, model_reply=None, llm_call_count=None):
        with self._lock:
            try:
                if type(seq) is not int or not 1 <= seq <= len(self._steps):
                    self._mark_incomplete()
                    return
                step = self._steps[seq - 1]
                if llm_call_count is not None:
                    step["llm_call_count"] = llm_call_count
                step["elapsed_ms"] = max(0, self._now_ms() - step["started_ms"] if elapsed_ms is None else int(elapsed_ms))
                self._set_step(step, status=status, input_summary=input_summary, output_summary=output_summary,
                               checks=checks, exit_edge=exit_edge, raw_input=raw_input, raw_output=raw_output,
                               prompt=prompt, model_reply=model_reply)
                for following in self._steps[seq:]:
                    if seq in self._previous[following["seq"]]:
                        self._check_transition(step, following["node_id"])
            except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
                self._mark_incomplete()

    def last_seq(self, branch=None):
        with self._lock:
            return self._last.get(branch)

    def link(self, seq, target, *, rejected=False):
        """登记已完成节点的实际下一个节点，保留原有耗时。"""
        with self._lock:
            if type(seq) is not int or not 1 <= seq <= len(self._steps):
                self._mark_incomplete()
                return
            step = self._steps[seq - 1]
            edge_id = f"{step['node_id']}_to_{target}" + ("_rejected" if rejected else "")
            if _EDGE_INDEX.get(edge_id, {}).get("from") != step["node_id"]:
                self._mark_incomplete()
                return
            existing = step["exit_edge"]
            if isinstance(existing, list):
                lane = _EDGE_INDEX[edge_id]["parallel"]
                updated = [edge_id if _EDGE_INDEX[item]["parallel"] == lane else item for item in existing]
                step["exit_edge"] = list(dict.fromkeys(updated if edge_id in updated else [*updated, edge_id]))
            else:
                step["exit_edge"] = edge_id

    def summarize(self, **metadata):
        try:
            self.metadata = {key: _summary(self._redact(value)) for key, value in metadata.items()}
        except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            self._mark_incomplete()

    def retain_review_data(self, *, question, rewritten_question, sql, checklist, verification_badge, catalog_revision):
        """审核需要完整清单与 SQL。脱敏改变 SQL 时保留空值以阻止入库。"""
        safe_sql = self._redact(sql)
        safe_checklist = self._redact(checklist)
        self.metadata.update(
            question=self._redact(question), rewritten_question=self._redact(rewritten_question),
            sql=safe_sql if safe_sql == sql and isinstance(safe_checklist, dict) else None,
            checklist=safe_checklist if isinstance(safe_checklist, dict) else {},
            verification_badge=verification_badge, catalog_revision=catalog_revision,
        )

    def finish(self, end):
        """记录实际终点并返回主响应使用的链路摘要。"""
        with self._lock:
            if not isinstance(end, str) or end not in _ENDS:
                self._mark_incomplete()
            else:
                self._end = end
                if self._steps:
                    self._check_transition(self._steps[-1], end)
                    if end != "rejected" and any(
                        _EDGE_INDEX[edge_id]["style"] == "reject"
                        for step in self._steps for edge_id in self._exit_ids(step["exit_edge"])
                    ):
                        self._mark_incomplete()
                else:
                    self._mark_incomplete()
                if any(step["status"] == "running" for step in self._steps) and end != "rejected":
                    self._mark_incomplete()
            return self.flow_trace

    @property
    def flow_trace(self):
        return self._trace_summary(bounded=True)

    def _trace_summary(self, *, bounded):
        with self._lock:
            result = {"trace_id": self.trace_id, "definition_version": self._definition["version"], "end": self._end,
                      "incomplete": self.incomplete, "incomplete_reason": self.incomplete_reason, "steps": []}
            if not bounded:
                result["steps"] = deepcopy(self._steps)
                return result
            # 为截断提示预留空间，并同时兼顾两种 JSON 字符串编码。
            occupied = max(len(_json_bytes(result, ascii_only=ascii_only)) for ascii_only in (False, True)) + 150
            for step in self._steps:
                size = max(len(_json_bytes(step, ascii_only=ascii_only)) for ascii_only in (False, True)) + 2
                if occupied + size >= TRACE_MAX_BYTES:
                    result.update(truncated=True, truncation_notice="链路摘要已截断，可按步骤读取技术详情。")
                    break
                result["steps"].append(deepcopy(step))
                occupied += size
            return result

    @property
    def step_details(self):
        with self._lock:
            return deepcopy(self._details)

    def _archive(self):
        with self._lock:
            return {"flow_trace": self._trace_summary(bounded=False), "step_details": self.step_details,
                    "definition": deepcopy(self._definition),
                    "metadata": {"trace_id": self.trace_id, "created_at": self.created_at, "end": self._end,
                                 **self.metadata}}


_retain_eval_trace = ContextVar("retain_eval_trace", default=True)


@contextmanager
def keep_eval_trace_in_result():
    """由本地盲测任务持有详情，跳过共享链路缓存。"""
    token = _retain_eval_trace.set(False)
    try:
        yield
    finally:
        _retain_eval_trace.reset(token)


class FlowTraceStore:
    """最近 200 次日常记录按原定义留存，评测记录仅保存在当前实例内存。"""

    def __init__(self, runtime_dir=PROJECT_ROOT / "data" / "runtime"):
        self.path = Path(runtime_dir) / "flow_traces.sqlite3"
        self._memory = OrderedDict()
        self._lock = RLock()

    def save(self, recorder, *, eval_mode=False):
        """保存实时记录。磁盘出错时返回内存记录并标记不完整。"""
        trace_id = recorder.trace_id
        isolated = bool(eval_mode or recorder.eval_mode or recorder.metadata.get("is_blind_or_eval"))
        if isolated and not _retain_eval_trace.get():
            return trace_id
        entry = recorder._archive()
        entry["metadata"]["is_blind_or_eval"] = isolated
        with self._lock:
            if isolated:
                self._remember(trace_id, entry)
                return trace_id
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("PRAGMA foreign_keys = ON")
                    db.execute("PRAGMA secure_delete = ON")
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS traces (
                            history_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                            trace_id TEXT NOT NULL UNIQUE, summary BLOB NOT NULL, definition BLOB NOT NULL
                        )
                    """)
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS trace_metadata (
                            trace_id TEXT PRIMARY KEY REFERENCES traces(trace_id) ON DELETE CASCADE, payload BLOB NOT NULL
                        )
                    """)
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS details (
                            trace_id TEXT NOT NULL REFERENCES traces(trace_id) ON DELETE CASCADE,
                            step_seq TEXT NOT NULL, payload BLOB NOT NULL, PRIMARY KEY (trace_id, step_seq)
                        )
                    """)
                    db.execute("DELETE FROM traces WHERE trace_id = ?", (trace_id,))
                    db.execute("INSERT INTO traces (trace_id, summary, definition) VALUES (?, ?, ?)",
                               (trace_id, _json_bytes(entry["flow_trace"]), _json_bytes(entry["definition"])))
                    db.execute("INSERT INTO trace_metadata VALUES (?, ?)", (trace_id, _json_bytes(entry["metadata"])))
                    db.executemany("INSERT INTO details (trace_id, step_seq, payload) VALUES (?, ?, ?)",
                                   ((trace_id, seq, _json_bytes(value)) for seq, value in entry["step_details"].items()))
                    db.execute("DELETE FROM traces WHERE history_seq IN (SELECT history_seq FROM traces "
                               "ORDER BY history_seq DESC LIMIT -1 OFFSET ?)", (TRACE_HISTORY_LIMIT,))
                self._memory.pop(trace_id, None)
            except (OSError, sqlite3.Error, ValueError, TypeError):
                recorder._mark_incomplete()
                entry["flow_trace"].update(incomplete=True, incomplete_reason=_INCOMPLETE)
                self._remember(trace_id, entry)
        return trace_id

    def _remember(self, trace_id, entry):
        self._memory[trace_id] = entry
        self._memory.move_to_end(trace_id)
        while len(self._memory) > TRACE_HISTORY_LIMIT:
            self._memory.popitem(last=False)

    def _read(self, trace_id, key, sql, *, seq=None):
        if not isinstance(trace_id, str) or not _TRACE_ID.fullmatch(trace_id):
            return None
        with self._lock:
            if trace_id in self._memory:
                value = self._memory[trace_id][key]
                return deepcopy(value.get(seq) if seq is not None else value)
            try:
                with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    row = db.execute(sql, (trace_id, seq) if seq is not None else (trace_id,)).fetchone()
                return json.loads(row[0]) if row else None
            except (OSError, sqlite3.Error, ValueError):
                return None

    def get_trace(self, trace_id):
        trace = self._read(trace_id, "flow_trace", "SELECT summary FROM traces WHERE trace_id = ?")
        if trace is None:
            return None
        if trace["definition_version"] != FLOW_DEFINITION_VERSION:
            trace["definition_notice"] = "程序已更新"
        return trace

    def get_step_details(self, trace_id, seq):
        return self._read(trace_id, "step_details",
                          "SELECT payload FROM details WHERE trace_id = ? AND step_seq = ?", seq=str(seq))

    def get_definition(self, trace_id):
        return self._read(trace_id, "definition", "SELECT definition FROM traces WHERE trace_id = ?")

    def get_record(self, trace_id):
        trace = self.get_trace(trace_id)
        if trace is None:
            return None
        metadata = self._read(trace_id, "metadata", "SELECT payload FROM trace_metadata WHERE trace_id = ?")
        return {**(metadata or {}), "flow_trace": trace, "definition": self.get_definition(trace_id)}

    def list_recent(self, limit=50):
        with self._lock:
            try:
                with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    return [{key: row.get(key) for key in (
                        "trace_id", "created_at", "question", "route", "end", "latency_ms", "llm_call_count",
                        "status", "verification_badge",
                    )} for (payload,) in db.execute(
                        "SELECT m.payload FROM traces AS t JOIN trace_metadata AS m USING (trace_id) "
                        "ORDER BY t.history_seq DESC LIMIT ?", (limit,)
                    ) if (row := json.loads(payload))]
            except (OSError, sqlite3.Error, ValueError):
                return []

    def clear_eval(self):
        with self._lock:
            self._memory.clear()

    clear_memory = clear_eval


FLOW_TRACE_STORE = FlowTraceStore()
