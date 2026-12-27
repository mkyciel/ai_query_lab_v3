"use strict";

window.WorkbenchUI = (() => {
  function el(tag, attributes = {}, ...children) {
    const element = document.createElement(tag);
    for (const [key, value] of Object.entries(attributes)) {
      if (value === null || value === undefined || value === false) continue;
      if (key.startsWith("on")) element.addEventListener(key.slice(2), value);
      else if (value === true) element.setAttribute(key, "");
      else element.setAttribute(key, value);
    }
    for (const child of children.flat(Infinity)) {
      if (child !== null && child !== undefined) element.append(child);
    }
    return element;
  }

  function show(value) {
    if (value === undefined || value === null || value === "") return "—";
    if (typeof value === "boolean") return value ? "是" : "否";
    return typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
  }

  function badge(text, tone = "neutral") {
    return el("span", {class: `badge ${tone}`}, text);
  }

  function empty(text) {
    return el("p", {class: "block-muted"}, text);
  }

  function table(headers, rows, className = "") {
    if (!rows.length) return empty("暂无记录");
    return el("div", {class: `table-scroll ${className}`}, el("table", {},
      el("thead", {}, el("tr", {}, headers.map(header => el("th", {scope: "col"}, header)))),
      el("tbody", {}, rows.map(row => el("tr", {}, row.map(cell => el("td", {},
        cell instanceof Node ? cell : show(cell))))))));
  }

  function fold(title, content, open = false) {
    return el("details", {class: "trace-block", open}, el("summary", {}, title), content);
  }

  function pairs(items) {
    return el("dl", {class: "kv"}, items.map(([label, value]) => [
      el("dt", {}, label), el("dd", {}, value instanceof Node ? value : show(value))
    ]));
  }

  function ms(value) {
    return Number.isFinite(value) ? `${value.toLocaleString("zh-CN")} 毫秒` : "—";
  }

  return {el, show, badge, empty, table, fold, pairs, ms};
})();

window.TraceInspector = (() => {
  const {el, show, badge, empty, table, fold, pairs, ms} = window.WorkbenchUI;
  const routes = {
    direct_metric: "标准指标直算", tool_loop: "模型工具循环",
    policy_qa: "制度问答", reject: "合规拒答", clarify: "澄清确认"
  };
  const intents = {
    data_query: "数据查询", hybrid_query: "数据与制度", policy_qa: "制度问答",
    clarify_needed: "需要澄清", reject: "拒答"
  };
  const rules = ["安全与只读", "表和字段有效性", "查询时间", "筛选与存在性", "分组维度",
    "关联与防扇出", "清洗、结果形态与空值"];
  const issuesTone = {
    note: ["提示", "warn"], failed: ["退回修改", "warn"], security_blocked: ["安全拦截", "bad"]
  };
  const relationLabels = {
    after_main: "晚于主事件", before_main: "早于主事件", during_main: "与主事件同周期"
  };
  const windowLabels = {prev_1_month: "前一月", prev_1_quarter: "前一季度", prev_1_year: "前一年"};
  const lineList = lines => lines?.length ? el("ul", {class: "trace-items"},
    lines.map(line => el("li", {}, line))) : null;
  const checklistSections = [
    ["metrics", "指标", ["原始表述", "指标编号", "匹配方式", "分项"], item => [
      item.raw_text, item.metric_id, item.match, item.expand_components ? "展开分项" : null
    ]],
    ["time_conditions", "时间半开区间", ["时间表述", "时间字段", "区间", "观测日"], item => [
      item.raw_text, item.time_event, item.start || item.end_exclusive ?
        `[${item.start || "起点未定"}, ${item.end_exclusive || "终点未定"})` : null, item.as_of
    ]],
    ["filters", "筛选条件", ["原始表述", "字段", "运算符", "值"], item => [
      item.raw_text, item.field, item.operator, item.value
    ]],
    ["group_by", "分组维度", ["原始表述", "字段", "粒度", "历史时点"], item => [
      item.raw_text, item.field, item.grain, item.point_in_time
    ]],
    ["exists_conditions", "存在性条件", ["原始表述", "目标表", "谓词", "子表筛选", "子表时间", "与主事件关系", "取反"], item => [
      item.raw_text, item.target_table, item.predicate,
      lineList(item.filters?.map(filter => [filter.field, filter.operator, filter.value].filter(value => value != null)
        .map(show).join(" ") || filter.raw_text)),
      lineList(item.time_conditions?.map(time => time.start || time.end_exclusive ?
        `${time.time_event || time.raw_text || ""} [${time.start || "起点未定"}, ${time.end_exclusive || "终点未定"})` :
        [time.time_event, time.raw_text, time.as_of].filter(Boolean).join(" "))),
      relationLabels[item.temporal_relation] || item.temporal_relation, item.negated
    ]],
    ["aggregate_conditions", "聚合条件", ["原始表述", "分组键", "表达式"], item => [
      item.raw_text, item.entity_key, item.agg_expr
    ]],
    ["derived_calcs", "派生计算", ["原始表述", "计算类型", "基础指标", "对比指标", "程序推导的额外时间窗"], item => [
      item.raw_text, item.calc_type, item.base_metric, item.compare_metric,
      windowLabels[item.extra_window_needed] || item.extra_window_needed
    ]]
  ];

  function outcome(data) {
    if (data.status === "unverified_fallback" || data.verification_badge === "答案未核实") {
      return badge("答案未核实", "warn");
    }
    const labels = {
      rejected: ["合规拒答", "bad"], clarified: ["已澄清", "blue"],
      no_data: ["暂无数据", "neutral"], error: ["查询失败", "bad"]
    };
    const label = labels[data.status];
    if (label) return badge(...label);
    return data.verification_badge === "已核实" ? badge("已核实", "good") :
      badge(data.status === "answered" ? "已回答" : (data.verification_badge || "未记录状态"));
  }

  function checklistView(checklist) {
    if (!checklist || !Object.keys(checklist).length) return empty("暂无查询清单");
    return el("div", {class: "stack"},
      pairs([["意图", intents[checklist.intent] || checklist.intent], ["结果形态", checklist.result_shape],
        ["指定来源", checklist.requested_source], ["制度子问", checklist.policy_questions?.join("、") || null]]),
      checklistSections.map(([key, title, columns, row]) => el("section", {},
        el("h4", {}, title), checklist[key]?.length
          ? table(columns, checklist[key].map(row)) : el("p", {class: "muted"}, "无此要求"))),
      el("section", {}, el("h4", {}, "排序与条数"),
        checklist.sort_limit ? el("pre", {}, show(checklist.sort_limit)) : el("p", {class: "muted"}, "无此要求")),
      checklist.ambiguities?.length ? fold("歧义与候选口径", el("pre", {}, show(checklist.ambiguities))) : null);
  }

  function routeView(data) {
    const path = data.route || data.actual_route;
    return el("div", {class: "stack"},
      pairs([["采用路径", routes[path] || path], ["判定依据", data.route_reason]]),
      data.trace_steps?.length ? table(["执行阶段", "状态", "依据或耗时"], data.trace_steps.map(step => [
        step.label || step.stage, step.status,
        step.table_choice_reason ? `选表依据：${step.table_choice_reason}` : step.reason || ms(step.elapsed_ms)
      ])) : el("p", {class: "muted"}, "报告未记录阶段明细"));
  }

  function toolView(trace) {
    if (!trace?.length) return empty("暂无工具调用轨迹");
    return table(["工具", "参数与响应摘要", "状态", "截断", "耗时"], trace.map(step => {
      const argumentsText = show(step.arguments ?? step.args);
      const preview = step.result_preview ?? step.result;
      return [
        step.tool_name || step.name,
        fold(argumentsText.length > 100 ? `${argumentsText.slice(0, 100)}…` : argumentsText,
          el("div", {}, el("pre", {}, argumentsText), preview ? el("pre", {}, show(preview)) : null)),
        step.ok == null ? badge("未记录") : badge(step.ok ? "成功" : "失败", step.ok ? "good" : "bad"),
        step.truncated, ms(step.elapsed_ms ?? step.latency_ms)
      ];
    }));
  }

  function verificationView(data) {
    const current = data.verification || {};
    const issues = Array.isArray(current.issues) ? current.issues : [];
    const earlyStop = issues.some(issue => ["V1", "V2"].includes(issue.rule_id) && issue.severity !== "note");
    const ran = Boolean(data.sql && current.level);
    const viaTools = data.trace_steps?.some(step => step.stage === "tool_loop");
    const direct = data.route === "direct_metric" && !viaTools;
    const checks = rules.map((rule, index) => {
      const id = `V${index + 1}`;
      const matching = issues.filter(issue => issue.rule_id === id);
      const strongest = matching.find(item => item.severity === "security_blocked") ||
        matching.find(item => item.severity === "failed") || matching[0];
      const directRetry = direct && index === 6 && issues.some(issue => issue.severity === "failed");
      const checked = ran && !directRetry && (!earlyStop || index === 0 && !matching.length);
      const covered = checked && direct && index >= 2 && index < 6 && index !== 3;
      let state = ["未记录", "neutral"];
      if (strongest) state = issuesTone[strongest.severity] || ["有记录", "neutral"];
      else if (covered) state = ["直算编译覆盖", "blue"];
      else if (checked) state = ["通过", "good"];
      return [id, rule, badge(...state), matching.map(item =>
        item.message_for_user || item.message || item.message_for_model).filter(Boolean).join("；") || null];
    });
    const retries = (data.trace_steps || []).flatMap(step => {
      const previous = step.issues || step.verification?.issues || [];
      return previous.length ? [[step.label, step.status, previous.map(item => {
        const label = issuesTone[item.severity]?.[0] || "有记录";
        return `${item.rule_id} ${label} · ${item.message_for_user || item.message_for_model || ""}`;
      }).join("；")]] : [];
    });
    return el("div", {class: "stack"},
      table(["规则", "核对项", "结论", "明细"], checks),
      retries.length ? fold("阶段核对与退回记录", table(["阶段", "状态", "明细"], retries)) : null);
  }

  function results(data, single = false) {
    const rows = data.formatted_rows?.length ? data.formatted_rows : data.rows || [];
    if (!rows.length) return null;
    const columns = data.display_columns?.length ? data.display_columns
      : data.columns?.length ? data.columns : Array.from({length: rows[0].length},
        (_, index) => `结果列 ${index + 1}`);
    if (single && rows.length === 1 && columns.length === 1) {
      return el("div", {class: "result-value"}, el("p", {class: "muted"}, columns[0]),
        el("div", {class: "big-value"}, show(rows[0][0])));
    }
    return table(columns, rows, "data-table");
  }

  function render(data, {showResults = true} = {}) {
    const usage = data.token_usage || {};
    const summary = pairs([["耗时", ms(data.latency_ms)], ["模型调用", data.llm_call_count],
      ["词元总数", data.total_tokens], ["输入 / 输出 / 思考词元",
        [usage.prompt_tokens ?? data.prompt_tokens, usage.completion_tokens ?? data.completion_tokens,
          usage.reasoning_tokens ?? data.reasoning_tokens].map(show).join(" / ")],
      ["目录版本", data.catalog_revision]]);
    return el("div", {class: "stack"},
      fold("查询清单", checklistView(data.checklist), true),
      fold("程序路径判定依据", routeView(data)),
      fold("模型工具调用轨迹", toolView(data.tool_trace)),
      fold("交付前核对闸门 · V1–V7", verificationView(data)),
      fold("最终只读 SQL 与消耗汇总", el("div", {class: "stack"}, outcome(data), summary,
        data.sql ? el("pre", {}, data.sql) : empty("暂无最终 SQL"), showResults ? results(data) : null)));
  }

  return {render, outcome, results, routes};
})();
