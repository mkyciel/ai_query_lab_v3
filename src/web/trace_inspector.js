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

  function table(headers, rows, className = "", numericColumns = []) {
    if (!rows.length) return empty("暂无记录");
    const alignment = index => numericColumns[index] ? {class: "numeric-cell"} : {};
    const scrollAttributes = className === "data-table" ? {tabindex: 0, role: "region", "aria-label": "查询结果表格"} : {};
    return el("div", {class: `table-scroll ${className}`, ...scrollAttributes}, el("table", {},
      el("thead", {}, el("tr", {}, headers.map((header, index) => el("th", {scope: "col", ...alignment(index)}, header)))),
      el("tbody", {}, rows.map(row => el("tr", {}, row.map((cell, index) => el("td", alignment(index),
        cell instanceof Node ? cell : show(cell))))))));
  }

  function codeBlock(value) {
    const text = show(value);
    const code = el("pre", {}, text);
    const status = el("span", {class: "code-copy-status sr-only", role: "status"});
    let timer;
    const copy = el("button", {type: "button", onclick: async () => {
      clearTimeout(timer);
      try {
        await navigator.clipboard.writeText(text);
      } catch {
        const area = el("textarea", {class: "code-copy-buffer", readonly: true});
        area.value = text;
        (copy.closest("dialog") || document.body).append(area);
        area.select();
        let copied = false;
        try { copied = document.execCommand("copy"); } catch {}
        area.remove();
        copy.focus({preventScroll: true});
        if (!copied) {
          const selection = window.getSelection();
          const range = document.createRange();
          range.selectNodeContents(code);
          selection?.removeAllRanges();
          selection?.addRange(range);
          copy.textContent = "复制";
          status.classList.remove("sr-only");
          status.textContent = selection ? "请手动复制已选中的内容" : "复制失败，请手动选择内容";
          return;
        }
      }
      status.classList.add("sr-only");
      status.textContent = "已复制";
      copy.textContent = "已复制";
      timer = setTimeout(() => {
        copy.textContent = "复制";
        status.textContent = "";
      }, 1500);
    }}, "复制");
    return el("div", {class: "code-block"}, el("div", {class: "code-copy"}, status, copy), code);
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

  return {el, show, badge, empty, table, fold, pairs, ms, codeBlock};
})();

window.TraceInspector = (() => {
  const {el, show, badge, empty, table, fold, pairs, ms, codeBlock} = window.WorkbenchUI;
  const routes = {
    direct_metric: "标准指标直算", tool_loop: "模型工具循环",
    policy_qa: "制度问答", attribution_loop: "波动归因分析", reject: "合规拒答", clarify: "澄清确认"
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
    if (data.verification_badge === "部分证据未核实") {
      return badge(data.verification_badge, "warn");
    }
    if (data.status === "unverified_fallback" || data.verification_badge === "答案未核实") {
      return badge("答案未核实", "warn");
    }
    const labels = {
      rejected: ["合规拒答", "bad"], clarified: ["待确认", "blue"],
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
        checklist.sort_limit ? codeBlock(checklist.sort_limit) : el("p", {class: "muted"}, "无此要求")),
      checklist.ambiguities?.length ? fold("歧义与候选口径", codeBlock(checklist.ambiguities)) : null);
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
          el("div", {}, codeBlock(argumentsText), preview ? codeBlock(preview) : null)),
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
    const rawRows = data.rows?.length ? data.rows : rows;
    const numericColumns = columns.map((_, index) => {
      const values = rawRows.map(row => row[index]).filter(value => value != null);
      return values.length > 0 && values.every(Number.isFinite);
    });
    return table(columns, rows, "data-table", numericColumns);
  }

  function render(data, {showResults = true} = {}) {
    const usage = data.token_usage || {};
    const summary = pairs([["耗时", ms(data.latency_ms)], ["模型调用", data.llm_call_count],
      ["词元总数", data.total_tokens], ["输入 / 输出 / 思考词元",
        [usage.prompt_tokens ?? data.prompt_tokens, usage.completion_tokens ?? data.completion_tokens,
          usage.reasoning_tokens ?? data.reasoning_tokens].map(show).join(" / ")],
      ["目录版本", data.catalog_revision]]);
    return el("div", {class: "stack"},
      fold("完整查询清单", checklistView(data.checklist)),
      fold("程序路径判定依据", routeView(data)),
      fold("模型工具调用轨迹", toolView(data.tool_trace)),
      fold("交付前核对闸门 · V1–V7", verificationView(data)),
      fold("最终只读 SQL 与消耗汇总", el("div", {class: "stack"}, outcome(data), summary,
        data.sql ? codeBlock(data.sql) : empty("暂无最终 SQL"), showResults ? results(data) : null)));
  }

  function draftSummaryView(legacy) {
    const checklist = legacy?.checklist || {};
    const metricNames = (checklist.metrics || []).map(item =>
      [item.raw_text, item.metric_id ? `(${item.metric_id})` : null].filter(Boolean).join(" ")
    ).filter(Boolean);
    const timeLabels = (checklist.time_conditions || []).map(item => {
      if (item.start || item.end_exclusive) {
        return `${item.time_event ? `${item.time_event} ` : ""}[${item.start || "不限"}, ${item.end_exclusive || "不限"})`;
      }
      return [item.raw_text, item.as_of ? `观测日 ${item.as_of}` : null].filter(Boolean).join(" · ");
    }).filter(Boolean);
    const filterParts = [
      ...(checklist.filters || []).map(f => [f.field || f.raw_text, f.operator, f.value != null ? show(f.value) : null].filter(Boolean).join(" ")),
      ...(checklist.group_by || []).map(g => `按 ${g.field || g.raw_text} 分组`),
      ...(checklist.exists_conditions || []).map(e => `${e.negated ? "排除" : "存在"} ${e.raw_text || e.target_table || ""}`)
    ].filter(Boolean);
    const path = legacy?.route || legacy?.actual_route;
    const usage = legacy?.token_usage || {};
    const tokenTotal = legacy?.total_tokens ?? usage.total_tokens;
    const rawDraft = {
      question: legacy?.question,
      status: legacy?.status,
      verification_badge: legacy?.verification_badge,
      route: path,
      route_reason: legacy?.route_reason,
      catalog_revision: legacy?.catalog_revision,
      latency_ms: legacy?.latency_ms,
      llm_call_count: legacy?.llm_call_count,
      total_tokens: tokenTotal,
      checklist,
      sql: legacy?.sql,
      verification: legacy?.verification,
      tool_trace: legacy?.tool_trace
    };
    const rawJsonText = JSON.stringify(rawDraft, null, 2);
    return el("div", {class: "stack flow-draft-view"},
      el("section", {class: "flow-draft-summary"},
        el("div", {class: "section-head"},
          el("h4", {}, "本次查询速览"),
          el("div", {class: "actions"}, outcome(legacy || {}), path ? badge(routes[path] || path, "blue") : null)),
        pairs([
          ["查什么指标", metricNames.length ? metricNames.join("；") : (intents[checklist.intent] || "自由取数 / 未命中标准指标")],
          ["时间范围", timeLabels.length ? timeLabels.join("；") : "未限定时间区间"],
          ["筛选与分组", filterParts.length ? filterParts.join("；") : "无额外筛选或分组"],
          ["执行与消耗", [
            ms(legacy?.latency_ms),
            legacy?.llm_call_count != null ? `模型调用 ${legacy.llm_call_count} 次` : null,
            tokenTotal != null ? `词元 ${tokenTotal}` : null,
            legacy?.catalog_revision ? `目录 ${legacy.catalog_revision}` : null
          ].filter(Boolean).join(" · ")]
        ])),
      el("section", {class: "trace-block stack"},
        el("h4", {}, "最终只读 SQL"),
        legacy?.sql ? codeBlock(legacy.sql) : empty("本次未执行 SQL（如制度问答、澄清或拒答）")),
      fold("结构化查询清单、工具轨迹与 V1–V7 核对明细", render(legacy || {}, {showResults: false}), false),
      el("details", {class: "trace-block"},
        el("summary", {}, "完整原始底稿 JSON（可展开查看或复制）"),
        codeBlock(rawJsonText)));
  }

  return {render, draftSummaryView, outcome, results, routes};
})();

window.ExecutionFlow = (() => {
  const {el, show, badge, empty, fold, pairs, ms, codeBlock} = window.WorkbenchUI;
  const prefix = "/api/v3";
  const definitionCache = new WeakMap();
  const stageLabels = ["接收与准备", "理解问题并选路", "分流执行", "整理结果与终点状态"];
  const branchOrder = ["direct", "loop", "attribution", "policy"];
  const endIcons = {
    verified: ["✓", "good"], no_data: ["∅", "neutral"], unverified: ["!", "warn"],
    clarify: ["?", "blue"], rejected: ["⊘", "bad"], error: ["×", "bad"]
  };
  const edgeLabels = {
    active: "本次走过", returned: "退回或兜底", refused: "安全拒答", idle: "登记路径"
  };
  const nodeStates = {
    good: ["通过", "good"], retry: ["退回 / 重试", "warn"], fallback: ["兜底", "warn"],
    blocked: ["拦截", "bad"], failed: ["失败", "bad"], skipped: ["跳过", "neutral"],
    pending: ["未完成", "neutral"], unvisited: ["未走到", "neutral"]
  };
  const list = value => value == null ? [] : Array.isArray(value) ? value : [value];
  let graphId = 0;
  let exitActiveFullscreen = null;

  function getDefinition(api) {
    if (!definitionCache.has(api)) {
      definitionCache.set(api, api(`${prefix}/flow-definition`).then(response => response.definition ?? response)
        .catch(error => { definitionCache.delete(api); throw error; }));
    }
    return definitionCache.get(api);
  }

  function svgElement(name, attributes = {}) {
    const item = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const [key, value] of Object.entries(attributes)) item.setAttribute(key, value);
    return item;
  }

  function legibleLines(value, fallback) {
    const entries = list(value);
    if (!entries.length) return empty(fallback);
    return el("ul", {class: "trace-items"}, entries.map(item => el("li", {}, show(item))));
  }

  function stepState(step, edgeIndex) {
    if (!step) return "unvisited";
    const edges = stepEdges(step, edgeIndex);
    const status = step.status;
    if (edges.some(edge => edge.style === "reject") || /block|reject|拒答|拦截/i.test(status)) return "blocked";
    if (edges.some(edge => edge.style === "fallback") || step.node_id === "fallback" || /fallback|兜底/i.test(status)) return "fallback";
    if (edges.some(edge => edge.style === "return") || /return|retry|退回|重试/i.test(status)) return "retry";
    if (edges.some(edge => edge.to === "error") || /fail|error|未通过|不通过|失败/i.test(status)) return "failed";
    if (/skip|跳过/i.test(status)) return "skipped";
    return status === "running" ? "pending" : "good";
  }

  function stepEdges(step, edgeIndex) {
    return list(step?.exit_edge).map(id => edgeIndex.get(id)).filter(edge => edge?.from === step.node_id);
  }

  // 将线布在节点周围的空隙内。优先用三段正交线，长距离连线可共用横向通道。
  function wireRoute(from, to, boxes, width, height, track) {
    const offset = (track % 5 - 2) * 3;
    const port = (box, side) => ({x: side === 1 ? box.right : box.left, y: box.y + offset});
    const free = (a, b) => boxes.every(box => {
      const minX = Math.min(a.x, b.x), maxX = Math.max(a.x, b.x);
      const minY = Math.min(a.y, b.y), maxY = Math.max(a.y, b.y);
      return maxX <= box.left || minX >= box.right || maxY <= box.top - 3 || minY >= box.bottom + 3;
    });
    const channels = [8, height - 8, ...boxes.flatMap(box => [box.top - 5, box.bottom + 5])]
      .filter(y => y > 4 && y < height - 4);
    const horizontal = to.left >= from.right ? [[1, -1], [1, 1], [-1, -1], [-1, 1]] :
      from.left >= to.right ? [[-1, 1], [1, 1], [-1, -1], [1, -1]] : [[1, 1], [-1, -1]];
    let best = null;
    let bestCost = Infinity;
    function offer(points) {
      let cost = 0;
      for (let i = 1; i < points.length; i++) {
        const a = points[i - 1], b = points[i];
        if (!free(a, b)) return;
        cost += Math.abs(a.x - b.x) + Math.abs(a.y - b.y) + 5;
      }
      if (cost < bestCost) { bestCost = cost; best = points; }
    }
    for (const [startSide, endSide] of horizontal) {
      const a = port(from, startSide);
      const b = port(to, endSide);
      if (from === to) {
        const x = a.x + startSide * (9 + track % 4 * 2);
        if (x < 3 || x > width - 3) continue;
        offer([{x: a.x, y: a.y - 9}, {x, y: a.y - 9}, {x, y: a.y + 9}, {x: a.x, y: a.y + 9}]);
        continue;
      }
      const startX = a.x + startSide * (10 + track % 5 * 2);
      const endX = b.x + endSide * (10 + track % 5 * 2);
      const between = (a.x + b.x) / 2 + offset;
      if ((between - a.x) * startSide > 0 && (between - b.x) * endSide > 0) {
        offer([a, {x: between, y: a.y}, {x: between, y: b.y}, b]);
      }
      if (startX < 3 || endX < 3 || Math.max(startX, endX) > width - 3) continue;
      if (startSide === endSide) {
        const outside = startSide === 1 ? Math.max(startX, endX) : Math.min(startX, endX);
        offer([a, {x: outside, y: a.y}, {x: outside, y: b.y}, b]);
      }
      for (const y of channels) {
        if (y === a.y || y === b.y) continue;
        offer([a, {x: startX, y: a.y}, {x: startX, y}, {x: endX, y}, {x: endX, y: b.y}, b]);
      }
    }
    return best;
  }

  function roundedPath(points) {
    const distinct = points.filter((point, i) => i === 0 ||
      point.x !== points[i - 1].x || point.y !== points[i - 1].y);
    const toward = (a, b) => {
      const distance = Math.hypot(b.x - a.x, b.y - a.y);
      const ratio = Math.min(4 / distance, .45);
      return `${a.x + (b.x - a.x) * ratio} ${a.y + (b.y - a.y) * ratio}`;
    };
    let path = `M ${distinct[0].x} ${distinct[0].y}`;
    for (let i = 1; i < distinct.length - 1; i++) {
      const point = distinct[i];
      path += ` L ${toward(point, distinct[i - 1])} Q ${point.x} ${point.y} ${toward(point, distinct[i + 1])}`;
    }
    const last = distinct[distinct.length - 1];
    return `${path} L ${last.x} ${last.y}`;
  }

  function render(definition, data, api) {
    const trace = data?.flow_trace;
    const partial = data?.verification_badge === "部分证据未核实";
    const endLabel = end => partial && end.id === "unverified" && trace?.end === end.id ?
      data.verification_badge : end.name;
    const steps = [...(trace?.steps || [])].sort((a, b) => a.seq - b.seq);
    const nodes = new Map(definition.nodes.map(node => [node.id, node]));
    const ends = new Map(definition.end_states.map(end => [end.id, end]));
    const edgeIndex = new Map(definition.edges.map(edge => [edge.id, edge]));
    const states = steps.map(step => stepState(step, edgeIndex));
    const usedFallback = states.includes("fallback") || data?.status === "unverified_fallback";
    const abnormal = steps.find((step, i) => ["retry", "fallback", "blocked", "failed"].includes(states[i])) ||
      (usedFallback || ["rejected", "error"].includes(trace?.end) || data?.retry_passed ? steps.at(-1) : null);
    const retries = states.filter(state => state === "retry").length;
    const elapsed = data?.latency_ms ?? Math.max(0, ...steps.map(step => (step.started_ms || 0) + (step.elapsed_ms || 0)));
    const calls = data?.llm_call_count ?? steps.reduce((total, step) => total + (step.llm_call_count || 0), 0);
    const route = window.TraceInspector.routes[data?.route ?? data?.actual_route ?? data?.legacy?.route];
    const seen = new Map();
    for (const step of steps) {
      if (!seen.has(step.node_id)) seen.set(step.node_id, []);
      seen.get(step.node_id).push(step);
    }
    const activeEdges = new Set(steps.flatMap(step => stepEdges(step, edgeIndex).map(edge => edge.id)));
    const traceId = data?.trace_id ?? trace?.trace_id;
    const detailCache = new Map();
    const id = ++graphId;
    let mode = trace ? "run" : "all";
    let activeTab = "flow";
    let zoom = 1;
    let userZoomed = false;
    let selected = steps[0]?.node_id ?? definition.nodes[0]?.id;
    let cursor = steps[0];
    let technical = false;
    const cards = new Map();
    const arrows = new Map();
    const button = (title, callback, attrs = {}) => el("button", {type: "button", onclick: callback, ...attrs}, title);
    const canvas = el("div", {class: "flow-canvas", role: "group", "aria-label": "执行链路四阶段"});
    const wires = svgElement("svg", {class: "flow-wires", "aria-hidden": "true"});
    const markerDefs = svgElement("defs");
    for (const style of Object.keys(edgeLabels)) {
      const marker = svgElement("marker", {id: `flow-${id}-${style}`, viewBox: "0 0 10 10",
        refX: 9, refY: 5, markerWidth: 8, markerHeight: 8, markerUnits: "userSpaceOnUse", orient: "auto"});
      marker.append(svgElement("path", {d: "M 0 1 L 9 5 L 0 9 L 2.5 5 Z", class: `flow-arrow ${style}`}));
      markerDefs.append(marker);
    }
    const paths = svgElement("g");
    wires.append(markerDefs, paths);
    canvas.append(wires);
    const zoomStage = el("div", {class: "flow-zoom-stage"}, canvas);
    const scrollBox = el("div", {class: "flow-scroll"}, zoomStage);
    const detail = el("aside", {class: "flow-details stack", "aria-label": "节点详情"});
    const count = el("span", {class: "flow-step-count", role: "status"});
    const allButton = button("看完整链路", () => { mode = "all"; refresh(); });
    const runButton = button("看本次执行", () => { mode = "run"; refresh(); }, {disabled: !trace});
    const previous = button("◀ 上一步", () => move(-1));
    const next = button("下一步 ▶", () => move(1));
    const zoomReset = button("100%", () => applyZoom(1, true), {title: "恢复原始大小"});
    const zoomLabel = el("output", {class: "flow-zoom-readout", "aria-label": "当前缩放比例"}, "100%");
    const zoomOut = button("−", () => applyZoom(zoom - 0.1, true), {"aria-label": "缩小链路图", title: "缩小"});
    const zoomIn = button("+", () => applyZoom(zoom + 0.1, true), {"aria-label": "放大链路图", title: "放大"});
    const zoomFit = button("适应画布", () => { userZoomed = false; fitCanvas(); }, {title: "按画布宽度自动缩放"});
    const full = button("⛶ 全屏展示", () => setFullscreen(!shell.classList.contains("is-fullscreen")),
      {"aria-pressed": "false"});
    const hasDraft = Boolean(data?.legacy);
    const tabFlowBtn = button("分步链路", () => switchTab("flow"), {role: "tab", "aria-selected": "true"});
    const tabDraftBtn = hasDraft ? button("本次查询底稿", () => switchTab("draft"), {role: "tab", "aria-selected": "false"}) : null;
    const differentVersion = trace && trace.definition_version !==
      (data.current_definition_version ?? definition.definition_version ?? definition.version);
    const legend = el("div", {class: "flow-legend"}, Object.entries(edgeLabels).map(([style, label]) =>
      el("span", {}, el("i", {class: style, "aria-hidden": "true"}), label)));
    const flowControls = el("div", {class: "flow-toolbar flow-subbar"},
      el("div", {class: "flow-modes", role: "group", "aria-label": "链路查看模式"}, allButton, runButton),
      el("div", {class: "flow-stepper", role: "group", "aria-label": "执行步骤"}, previous, count, next),
      el("div", {class: "flow-zoom-bar", role: "group", "aria-label": "缩放控制"}, zoomOut, zoomReset, zoomIn, zoomFit, zoomLabel));
    const workspace = el("div", {class: "flow-workspace"},
      el("div", {class: "flow-graph-pane stack"}, scrollBox, legend),
      detail);
    const draftPane = hasDraft ? el("div", {class: "flow-draft-pane", hidden: true},
      window.TraceInspector.draftSummaryView(data.legacy)) : null;
    const shell = el("section", {class: "card flow-shell stack", "aria-label": "执行链路图"},
      el("div", {class: "flow-toolbar flow-controls"},
        el("h3", {}, "执行链路与查询底稿"),
        badge(`版本 ${definition.definition_version ?? definition.version}`),
        hasDraft ? el("div", {class: "flow-modes flow-top-tabs", role: "tablist", "aria-label": "视图切换"},
          tabFlowBtn, tabDraftBtn) : null,
        full),
      trace ? el("div", {class: "flow-execution-summary", "aria-label": "执行摘要"},
        badge(route || "路径未记录", route ? "blue" : "neutral"),
        el("span", {}, "总耗时 ", steps.length || data.latency_ms != null ? ms(elapsed) : "—"),
        el("span", {}, `模型调用 ${calls} 次`),
        retries || data.retry_passed ? badge(retries ? `重试 / 退回 ${retries} 次` : "已重试", "warn") : null,
        usedFallback ? badge("已兜底", "warn") : null,
        abnormal ? button("跳至异常/重试步", () => {
          if (activeTab !== "flow") switchTab("flow");
          mode = "run";
          choose(abnormal.node_id, abnormal, true);
          requestAnimationFrame(() => cards.get(abnormal.node_id)?.scrollIntoView({block: "nearest", inline: "nearest"}));
        }, {class: "flow-jump"}) : null) : null,
      trace?.incomplete ? el("p", {class: "notice warn", role: "status"},
        "本次链路记录不完整（相邻步骤存在未登记跳转，不自动补线）") : null,
      differentVersion ? el("p", {class: "notice warn"}, "该记录生成后程序链路已更新") : null,
      trace?.truncated ? el("p", {class: "notice warn"}, trace.truncation_notice || "链路摘要已截断") : null,
      flowControls,
      workspace,
      draftPane);

    function switchTab(nextTab) {
      activeTab = nextTab;
      const isFlow = activeTab === "flow";
      tabFlowBtn.setAttribute("aria-selected", String(isFlow));
      if (tabDraftBtn) tabDraftBtn.setAttribute("aria-selected", String(!isFlow));
      flowControls.hidden = !isFlow;
      workspace.hidden = !isFlow;
      if (draftPane) draftPane.hidden = isFlow;
      if (isFlow) requestAnimationFrame(() => { if (userZoomed) paintWires(); else fitCanvas(); });
    }

    function syncZoomStage() {
      const baseW = canvas.offsetWidth || 1010;
      const baseH = canvas.offsetHeight || 520;
      canvas.style.transform = `scale(${zoom})`;
      zoomStage.style.width = `${Math.ceil(baseW * zoom)}px`;
      zoomStage.style.height = `${Math.ceil(baseH * zoom)}px`;
      zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
      zoomOut.disabled = zoom <= 0.2;
      zoomIn.disabled = zoom >= 1.5;
    }

    function applyZoom(nextZoom, manual = false) {
      if (manual) userZoomed = true;
      zoom = Math.max(0.2, Math.min(1.5, nextZoom));
      syncZoomStage();
      requestAnimationFrame(paintWires);
    }

    function fitCanvas() {
      if (!scrollBox.clientWidth || !canvas.offsetWidth) return;
      const available = scrollBox.clientWidth;
      applyZoom(Math.min(1, available / canvas.offsetWidth));
      scrollBox.scrollLeft = 0;
    }

    function choose(nodeId, step, focus = false) {
      selected = nodeId;
      if (step) cursor = step;
      refresh();
      if (focus) cards.get(nodeId)?.focus({preventScroll: true});
    }

    function move(direction) {
      const position = cursor ? steps.indexOf(cursor) : -1;
      const step = steps[position + direction];
      if (!step) return;
      mode = "run";
      choose(step.node_id, step, shell.contains(document.activeElement) &&
        document.activeElement.matches(".flow-node, .flow-end"));
      cards.get(step.node_id)?.scrollIntoView({block: "nearest", inline: "nearest"});
    }

    async function showTechnical(outlet, step) {
      const seq = step?.seq ?? step?.detail_ref;
      let result = data?.flow_step_details?.[String(seq)] ?? step?.details;
      if (result == null && traceId && seq != null) {
        outlet.replaceChildren(empty("正在读取技术详情…"));
        if (!detailCache.has(seq)) {
          const path = `${prefix}/flow-traces/${encodeURIComponent(traceId)}/steps/${encodeURIComponent(seq)}`;
          detailCache.set(seq, api(path).then(response => response.details ?? response.detail ?? response)
            .catch(error => {
              if (error.status === 404) return null;
              detailCache.delete(seq);
              throw error;
            }));
        }
        try {
          result = await detailCache.get(seq);
        } catch (error) {
          if (outlet.isConnected && !outlet.hidden) {
            outlet.replaceChildren(empty(error.message), button("重试", () => showTechnical(outlet, step)));
          }
          return;
        }
      }
      if (!outlet.isConnected || outlet.hidden) return;
      const blocks = [["raw_input", "完整输入"], ["raw_output", "完整输出"],
        ["prompt", "模型提示词"], ["model_reply", "模型原始回复"]]
        .filter(([key]) => result?.[key] != null)
        .map(([key, label]) => el("section", {class: "flow-detail-tile"}, el("h4", {}, label), codeBlock(result[key])));
      if (blocks.length) outlet.replaceChildren(...blocks);
      else outlet.replaceChildren(el("div", {class: "stack"},
        empty("这一步仅有摘要，可在上方查看输入、输出和检查项。"),
        data?.legacy ? fold("查看本次查询清单、工具轨迹与最终 SQL",
          window.TraceInspector.render(data.legacy, {showResults: false})) : null));
    }

    function notVisited(node) {
      const terminal = ends.get(trace?.end);
      const route = steps.find(step => step.node_id === "route");
      const branches = stepEdges(route, edgeIndex).map(edge => nodes.get(edge.to)?.swimlane).filter(Boolean);
      const lane = definition.swimlanes.find(item => item.id === node.swimlane);
      const names = [...new Set(branches)].map(key => definition.swimlanes.find(item => item.id === key)?.name || key);
      const end = terminal ? `，终点为“${terminal.name}”` : "";
      if (trace.incomplete || trace.truncated) return `现有记录中未找到这一步${end}。链路记录可能缺少部分步骤。`;
      if (!route && terminal) return `本次在选择执行路径前结束，终点为“${terminal.name}”。`;
      if (branches.length && !branches.includes(node.swimlane) && branchOrder.includes(node.swimlane)) {
        return `选路时进入了${names.join("、")}${end}。“${lane?.name ?? node.name}”中的这一步未被执行。`;
      }
      return `本次${names.length ? `选路后进入${names.join("、")}` : "执行过程中"}未进入这一步${end}。`;
    }

    function detailView() {
      detail.replaceChildren();
      const node = nodes.get(selected);
      const run = mode === "run";
      const visits = seen.get(selected) || [];
      const step = run ? (cursor?.node_id === selected ? cursor : visits[0]) : null;
      const endState = ends.get(selected);
      if (!node) {
        detail.append(endState ? el("div", {}, el("h4", {}, endLabel(endState), " · 终点状态"),
          empty(run && trace?.end === selected ? "本次执行停在此状态。" : "这是链路中登记的终点状态。")) :
          empty("当前定义未收录这一步"));
        return;
      }
      const actor = node.actor?.includes("模型") && !node.actor.startsWith("程序") ? "model" : "program";
      const state = nodeStates[stepState(step, edgeIndex)];
      const outlet = el("div", {class: "flow-technical stack", hidden: !technical, "aria-live": "polite"});
      const tech = button("技术详情", () => {
        technical = !technical;
        outlet.hidden = !technical;
        tech.setAttribute("aria-pressed", technical);
        if (technical) {
          showTechnical(outlet, step);
          outlet.scrollIntoView({block: "nearest"});
        }
        else outlet.replaceChildren();
      }, {"aria-pressed": String(technical && Boolean(step)), disabled: step == null});
      const checks = list(step?.checks);
      const exits = stepEdges(step, edgeIndex);
      const nextText = exits.length ? exits.map(edge => ends.has(edge.to) ?
        `结束并标记为“${ends.get(edge.to).name}”` :
        nodes.has(edge.to) ? `进入“${nodes.get(edge.to).name}”` : "去向未登记").join("；") :
        "未记录已登记的后续去向";
      const section = (title, body) => el("section", {class: "flow-detail-tile"},
        el("h4", {}, title), body);
      const guideBlock = el("details", {class: "flow-module-guide"},
        el("summary", {}, "查看流转与预算规则"),
        pairs([["设计输入", node.input], ["设计输出", node.output], ["流转与预算规则", node.rule]]));
      detail.append(...[
        el("div", {class: "flow-toolbar flow-detail-head"},
          el("h3", {}, node.name),
          badge(`由${node.actor}完成`, `flow-actor ${actor}`),
          run ? badge(...state) : null),
        run && visits.length > 1 ? el("div", {class: "flow-modes", role: "group", "aria-label": "访问次数"},
          visits.map((entry, i) => button(`第 ${entry.visit ?? i + 1} 次`, () => {
            choose(node.id, entry);
            detail.querySelector(".flow-modes [aria-pressed=true]")?.focus({preventScroll: true});
          }, {"aria-pressed": String(entry === step)}))) : null,
        el("div", {class: "flow-detail-stack stack"},
          section("模块作用", el("div", {class: "stack"},
            el("p", {}, node.guide || node.purpose || "此节点暂无说明"), guideBlock)),
          run && !step ? section("未走到的原因", el("p", {}, notVisited(node))) : null,
          (!run || step) ? section(run ? "输入摘要" : "设计输入",
            legibleLines(step ? step.input_summary : node.input, "未记录输入摘要")) : null,
          (!run || step) ? section(run ? "输出摘要" : "设计输出",
            legibleLines(step ? step.output_summary : node.output, "未记录输出摘要")) : null,
          section("检查项与耗时", step ? el("div", {class: "stack"},
            pairs([["步骤耗时", ms(step.elapsed_ms)]]),
            checks.length ? el("ul", {class: "flow-checks"}, checks.map(check => {
              const status = check?.passed === true ? ["✓", "通过", "good"] :
                check?.passed === false ? ["✕", "未通过", "bad"] : ["·", "未记录结论", "neutral"];
              return el("li", {}, badge(`${status[0]} ${status[1]}`, status[2]),
                el("div", {}, el("strong", {}, check?.rule ?? show(check)),
                  check?.actual != null ? el("p", {}, show(check.actual)) : null));
            })) : empty("本环节未触发额外核对项"),
            el("p", {}, el("strong", {}, "接下来"), " · ", nextText)) :
            empty(run ? "这一步未执行" : "运行问数后可查看实际核对结果")),
          el("div", {class: "actions"}, tech)),
        outlet
      ].filter(Boolean));
      if (technical && step) showTechnical(outlet, step);
      else outlet.hidden = true;
    }

    function nodeCard(node) {
      const actor = node.actor?.includes("模型") && !node.actor.startsWith("程序") ? "model" : "program";
      const visits = seen.get(node.id) || [];
      const duration = visits.reduce((total, step) => total + (Number(step.elapsed_ms) || 0), 0);
      const card = button(el("span", {class: "flow-node-content"},
        el("span", {class: "flow-node-title"}, node.name),
        el("span", {class: "flow-node-meta"}, badge(node.actor, `flow-actor ${actor}`),
          el("span", {class: "flow-run-mark flow-node-status"}),
          visits.length ? el("span", {class: "flow-run-mark flow-time"}, ms(duration)) : null,
          visits.length > 1 ? el("span", {class: "flow-run-mark flow-repeats"}, `×${visits.length}`) : null)),
        () => choose(node.id, seen.get(node.id)?.[0]), {class: `flow-node ${actor}`, "data-node-id": node.id});
      if (visits.length) card.append(el("span", {class: "flow-run-mark flow-seq", "aria-label": `首次执行序号 ${visits[0].seq}`}, visits[0].seq));
      cards.set(node.id, card);
      return card;
    }

    const group = lane => {
      const members = definition.nodes.filter(node => node.swimlane === lane.id);
      return el("section", {class: "flow-branch"}, el("h5", {}, lane.name),
        el("div", {class: "flow-branch-nodes"}, members.map(nodeCard)));
    };
    const groups = [[], [], [], []];
    for (const lane of definition.swimlanes) {
      const stage = lane.id === "prepare" ? 0 : lane.id === "intake" ? 1 : lane.id === "presentation" ? 3 : 2;
      groups[stage].push(lane);
    }
    groups[2].sort((a, b) => (branchOrder.indexOf(a.id) + 5) % 5 - (branchOrder.indexOf(b.id) + 5) % 5);
    const endings = el("section", {class: "flow-end-list"}, el("h5", {}, "终点状态"),
      definition.end_states.map(end => {
        const [symbol, tone] = endIcons[end.id] || ["·", "neutral"];
        const card = button(el("span", {class: "flow-end-label"},
          el("span", {class: "flow-end-icon", "aria-hidden": "true"}, symbol), endLabel(end)),
          () => choose(end.id), {class: `flow-end ${tone}`});
        cards.set(end.id, card);
        return card;
      }));
    canvas.append(...groups.map((lanes, i) => el("section", {class: `flow-lane flow-stage-${i + 1}`},
      el("h4", {class: "flow-lane-title"}, el("span", {"aria-hidden": "true"}, i + 1),
        i < 2 && lanes.length === 1 ? lanes[0].name : stageLabels[i]),
      i === 2 ? lanes.map(group) : lanes.flatMap(lane =>
        definition.nodes.filter(node => node.swimlane === lane.id).map(nodeCard)),
      i === 3 ? endings : null)));
    // 保留定义中尚未归入泳道的节点，以便查看新版本或历史版本。
    for (const node of definition.nodes) if (!cards.has(node.id)) canvas.querySelector(".flow-stage-3").append(nodeCard(node));

    function paintWires() {
      if (!canvas.isConnected || !canvas.clientWidth || activeTab !== "flow") return;
      const scale = zoom || 1;
      const rect = canvas.getBoundingClientRect();
      const width = canvas.offsetWidth || rect.width / scale;
      const height = canvas.offsetHeight || rect.height / scale;
      const boxes = new Map([...cards].map(([key, card]) => {
        const box = card.getBoundingClientRect();
        return [key, {
          left: (box.left - rect.left) / scale,
          right: (box.right - rect.left) / scale,
          top: (box.top - rect.top) / scale,
          bottom: (box.bottom - rect.top) / scale,
          y: ((box.top + box.bottom) / 2 - rect.top) / scale
        }];
      }));
      const obstacles = [...boxes.values()];
      paths.replaceChildren();
      arrows.clear();
      for (const [i, edge] of definition.edges.entries()) {
        const from = boxes.get(edge.from), to = boxes.get(edge.to);
        if (!from || !to) continue;
        const points = wireRoute(from, to, obstacles, width, height, i);
        if (!points) continue;
        const path = svgElement("path", {d: roundedPath(points), "data-edge-id": edge.id});
        const title = svgElement("title");
        title.textContent = edge.condition || "";
        path.append(title);
        arrows.set(edge.id, path);
      }
      refreshWires();
    }

    function refreshWires() {
      const current = new Set(stepEdges(cursor, edgeIndex).map(edge => edge.id));
      const front = [];
      for (const edge of definition.edges) {
        const path = arrows.get(edge.id);
        if (!path) continue;
        const active = mode === "run" && activeEdges.has(edge.id);
        if (mode === "run" && !active) {
          path.remove();
          continue;
        }
        const semantic = edge.style === "reject" || edge.to === "rejected" ? "refused" :
          ["return", "fallback"].includes(edge.style) ? "returned" : "idle";
        const style = active && semantic === "idle" ? "active" : active || mode === "all" ? semantic : "idle";
        path.setAttribute("class", `flow-wire ${style}${active ? " travelled" : ""}${mode === "run" && current.has(edge.id) ? " current" : ""}`);
        path.setAttribute("marker-end", `url(#flow-${id}-${style})`);
        if (active) front.push(path);
        else paths.append(path);
      }
      paths.append(...front);
      legend.querySelector(".idle").parentElement.hidden = mode === "run";
    }

    function refresh() {
      const run = mode === "run";
      canvas.classList.toggle("flow-run", run);
      allButton.setAttribute("aria-pressed", !run);
      runButton.setAttribute("aria-pressed", run);
      const index = steps.indexOf(cursor);
      count.textContent = steps.length ? `步骤 ${index + 1} / ${steps.length}` : "暂无执行记录";
      previous.disabled = index <= 0;
      next.disabled = index >= steps.length - 1;
      for (const [key, card] of cards) {
        const isEnd = ends.has(key);
        const visited = isEnd ? trace?.end === key : seen.has(key);
        card.setAttribute("aria-pressed", selected === key);
        card.classList.toggle("flow-visited", run && visited);
        card.classList.toggle("flow-off", run && !visited);
        if (!isEnd) {
          const visit = cursor?.node_id === key ? cursor : seen.get(key)?.[0];
          const state = stepState(visit, edgeIndex);
          card.dataset.state = run ? state : "";
          card.querySelector(".flow-node-status").textContent = nodeStates[state][0];
          if (visit) {
            const seq = card.querySelector(".flow-seq");
            seq.textContent = visit.seq;
            seq.setAttribute("aria-label", `执行序号 ${visit.seq}`);
          }
        }
      }
      refreshWires();
      detailView();
    }

    function exitFullscreen() {
      setFullscreen(false);
    }

    function onFullscreenKeydown(event) {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      const dialog = event.target.closest?.("dialog[open]");
      if (dialog && !dialog.contains(shell)) return;
      event.preventDefault();
      exitFullscreen();
    }

    function setFullscreen(active) {
      if (active === shell.classList.contains("is-fullscreen")) return;
      if (active) {
        exitActiveFullscreen?.();
        exitActiveFullscreen = exitFullscreen;
        document.addEventListener("keydown", onFullscreenKeydown);
      } else {
        exitActiveFullscreen = null;
        document.removeEventListener("keydown", onFullscreenKeydown);
      }
      shell.classList.toggle("is-fullscreen", active);
      full.textContent = active ? "✕ 退出全屏" : "⛶ 全屏展示";
      full.setAttribute("aria-pressed", String(active));
      document.body.classList.toggle("flow-fullscreen-open", active);
      requestAnimationFrame(() => {
        if (!userZoomed) fitCanvas();
        else { syncZoomStage(); paintWires(); }
      });
    }

    shell.addEventListener("keydown", event => {
      if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey ||
          !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      if (event.target.closest("input, textarea, select, pre")) return;
      const direction = event.key === "ArrowLeft" ? -1 : 1;
      if (mode === "all" && event.target.closest(".flow-node, .flow-end")) {
        const order = [...canvas.querySelectorAll(".flow-node, .flow-end")];
        const target = order[order.indexOf(event.target) + direction];
        target?.focus();
        target?.click();
        event.preventDefault();
      } else if (steps.length) {
        event.preventDefault();
        move(direction);
      }
    });
    // 容器替换或关闭画布时断开尺寸监听。
    const observer = new ResizeObserver(() => {
      if (activeTab !== "flow") return;
      if (!userZoomed && scrollBox.clientWidth > 0) {
        fitCanvas();
      } else {
        syncZoomStage();
        paintWires();
      }
    });
    observer.observe(canvas);
    observer.observe(scrollBox);
    for (const card of cards.values()) observer.observe(card);
    shell.disposeFlow = () => {
      exitFullscreen();
      observer.disconnect();
    };
    refresh();
    requestAnimationFrame(() => {
      if (!userZoomed && scrollBox.clientWidth > 0) fitCanvas();
      else { syncZoomStage(); paintWires(); }
    });
    return shell;
  }

  function mount(container, api, data = null) {
    container.querySelector(".flow-shell")?.disposeFlow();
    const loading = el("section", {class: "card stack"}, el("h3", {}, "执行链路图"), empty("正在读取链路定义…"));
    container.replaceChildren(loading);
    getDefinition(api).then(current => {
      if (!loading.isConnected || loading.closest("dialog")?.open === false) return;
      const historic = data?.definition ?? data?.flow_definition ?? data?.flow_trace?.definition ?? data?.flow_trace?.flow_definition;
      const definition = historic?.nodes && historic?.edges ? historic : current;
      if (!definition.nodes?.length || !Array.isArray(definition.edges) ||
          !Array.isArray(definition.swimlanes) || !Array.isArray(definition.end_states)) {
        throw new Error("服务返回的链路定义不完整");
      }
      loading.replaceWith(render(definition, data && {...data, current_definition_version:
        current.definition_version ?? current.version}, api));
    }).catch(error => {
      if (!loading.isConnected || loading.closest("dialog")?.open === false) return;
      loading.replaceChildren(...[
        el("h3", {}, "执行链路图"),
        el("p", {class: "notice warn"}, `暂时无法读取链路定义。 ${error.message}`),
        el("div", {class: "actions"}, el("button", {type: "button", onclick: () => mount(container, api, data)}, "重试")),
        data?.legacy ? fold("完整清单 / 工具调用 / 最终 SQL 速览",
          window.TraceInspector.render(data.legacy, {showResults: false})) : null
      ].filter(Boolean));
    });
  }

  return {mount};
})();
