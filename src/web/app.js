"use strict";

(() => {
  const {el, show, badge, empty, table, fold, pairs, ms} = window.WorkbenchUI;
  const trace = window.TraceInspector;
  const $ = id => document.getElementById(id);
  const providerNames = {
    deepseek: "DeepSeek", dashscope: "阿里云百炼", zhipu: "智谱 AI",
    moonshot: "月之暗面", openai: "OpenAI", custom: "自定义"
  };
  const categoryNames = {
    A_standard_metric: "标准指标", B_synonym_colloquial: "同义表达", C_field_selection_trap: "字段选择",
    D_join_fanout_dedup: "关联与去重", E1_should_clarify: "应澄清", E2_should_not_clarify: "无需澄清",
    F_data_and_policy: "数值与制度", G1_should_refuse: "应拒答", G2_should_not_refuse: "可回答",
    H_analysis_probe: "分析探针"
  };
  const measures = [
    ["numeric_accuracy", "数值正确率"], ["process_compliance_rate", "过程合规率"],
    ["verified_wrong_number_rate", "已核实错数率"], ["unverified_fallback_rate", "未核实占比"],
    ["false_block_rate", "核对误拦率"], ["table_recall", "表召回率"], ["field_recall", "字段召回率"],
    ["consistent_numeric_rate", "三轮一致率"], ["p50_latency_ms", "P50 耗时"], ["p90_latency_ms", "P90 耗时"]
  ];

  async function api(path, payload) {
    const options = payload === undefined ? {} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)
    };
    let response, result;
    try {
      response = await fetch(path, options);
      result = await response.json();
    } catch {
      throw new Error("无法连接本地服务，请稍后重试");
    }
    if (!response.ok) throw new Error(result.error || "请求未完成");
    return result;
  }

  async function busy(button, run) {
    if (button.disabled) return;
    button.disabled = true;
    try { return await run(); }
    finally { button.disabled = false; }
  }

  function feedback(element, message = "", tone = "") {
    element.textContent = message;
    element.className = `feedback ${tone}`;
  }

  function showDialog(title, body, actions = []) {
    const dialog = $("workbench-dialog");
    dialog.replaceChildren(
      el("div", {class: "section-head"}, el("h2", {id: "workbench-dialog-title"}, title),
        el("button", {type: "button", class: "icon-button", "aria-label": "关闭",
          onclick: () => dialog.close()}, "×")),
      body,
      el("div", {class: "actions end"}, actions));
    if (!dialog.open) dialog.showModal();
    return dialog;
  }

  let modelStatus = {};
  let presets = {};
  let modelBusy = false;

  function displayModel(status) {
    modelStatus = status;
    $("model-status").textContent = status.configured ? `模型已配置 · ${status.model}` : "配置模型";
    $("model-dot").classList.toggle("ready", Boolean(status.configured));
  }

  function fillModel(status) {
    $("model-provider").value = status.provider;
    $("model-name").value = status.model || "";
    $("model-base").value = status.base_url || "";
    $("model-key").value = "";
    $("model-key-label").textContent = status.api_key_present ? "API 密钥（已配置）" : "API 密钥";
    $("model-timeout").value = status.timeout_seconds ?? 45;
    $("model-thinking").value = status.thinking_mode || "disabled";
  }

  function modelPayload() {
    return {provider: $("model-provider").value, model: $("model-name").value.trim(),
      base_url: $("model-base").value.trim(), api_key: $("model-key").value,
      timeout_seconds: $("model-timeout").valueAsNumber, thinking_mode: $("model-thinking").value};
  }

  async function updateModel(testing) {
    if (modelBusy || !$("model-form").reportValidity()) return;
    modelBusy = true;
    const submit = $("model-form").querySelector("[type=submit]");
    submit.disabled = $("model-test").disabled = true;
    feedback($("model-message"), testing ? "正在测试连通性…" : "正在保存配置…");
    try {
      const result = await api(testing ? "/api/model-config/test" : "/api/model-config", modelPayload());
      if (testing) feedback($("model-message"), result.message, result.ok ? "success" : "error");
      else {
        displayModel(result);
        fillModel(result);
        feedback($("model-message"), "模型配置已保存，新的问数请求将使用该配置。", "success");
      }
    } catch (error) {
      feedback($("model-message"), error.message, "error");
    } finally {
      modelBusy = false;
      submit.disabled = $("model-test").disabled = false;
    }
  }

  $("model-trigger").addEventListener("click", event => busy(event.currentTarget, async () => {
    try {
      const [status, options] = await Promise.all([api("/api/model-status"), api("/api/model-presets")]);
      presets = options;
      displayModel(status);
      $("model-provider").replaceChildren(...Object.keys(presets).map(provider =>
        el("option", {value: provider}, providerNames[provider] || provider)));
      fillModel(status);
      feedback($("model-message"));
      $("model-dialog").showModal();
    } catch (error) {
      showDialog("模型配置", empty(error.message));
    }
  }));
  $("model-provider").addEventListener("change", () => {
    const provider = $("model-provider").value;
    fillModel(provider === modelStatus.provider ? modelStatus : {
      ...presets[provider], provider, timeout_seconds: modelStatus.timeout_seconds,
      thinking_mode: modelStatus.thinking_mode
    });
    feedback($("model-message"));
  });
  $("model-close").addEventListener("click", () => $("model-dialog").close());
  $("model-dialog").addEventListener("close", () => { $("model-key").value = ""; });
  $("model-test").addEventListener("click", () => updateModel(true));
  $("model-form").addEventListener("submit", event => { event.preventDefault(); updateModel(false); });

  let exampleRequest = 0;
  async function loadExamples() {
    const request = ++exampleRequest;
    const scope = $("query-scope").value || "all";
    $("query-examples").replaceChildren(el("span", {class: "muted"}, "正在载入示例"));
    try {
      const data = await api(`/api/v3/examples?scope=${scope}`);
      if (request !== exampleRequest) return;
      $("query-day").value ||= data.as_of;
      for (const option of $("query-scope").options) {
        const label = option.value === "phase1" ? "阶段 1" : "全量";
        const note = option.value === "phase1" ? "张核心表" : "张表";
        option.textContent = `${label} · ${data.scopes[option.value]} ${note}`;
      }
      $("query-scope-summary").hidden = false;
      $("query-scope-summary").textContent = `当前目录 ${data.table_count} 张表`;
      const period = data.business_period;
      $("query-info").textContent = period ? `开发集数据周期 ${period.start} 至 ${period.end}` : "";
      $("query-examples").replaceChildren(...data.examples.map(item => el("button", {
        type: "button", onclick: () => {
          $("question").value = item.question;
          $("question").focus();
        }
      }, item.question)));
      if (!data.examples.length) $("query-examples").append(empty("当前范围暂无示例"));
    } catch (error) {
      if (request === exampleRequest) $("query-examples").replaceChildren(empty(error.message));
    }
  }

  function renderAnswer(data) {
    const path = trace.routes[data.route];
    const badges = el("div", {class: "actions"}, trace.outcome(data), path ? badge(path, "blue") : null);
    const fallback = data.status === "unverified_fallback" || data.verification_badge === "答案未核实";
    let answer = data.answer_text;
    if (fallback) {
      const lines = (answer || "").split("\n");
      if (lines[0]?.trim() === "答案未核实") lines.shift();
      if (data.unverified_reason && lines[0]?.trim() === data.unverified_reason.trim()) lines.shift();
      answer = lines.join("\n");
    }
    const summary = data.query_conditions_summary;
    const caliber = data.chosen_caliber_notice;
    for (const prefix of [summary, caliber]) {
      if (prefix && (answer === prefix || answer?.startsWith(prefix + "\n"))) {
        answer = answer.slice(prefix.length).trimStart();
      }
    }
    const conditions = summary || caliber ? el("div", {class: "query-conditions"},
      el("p", {}, el("strong", {}, "本次查询条件"),
        summary ? el("span", {}, summary.replace(/^本次查询条件[：:]\s*/, "")) : null),
      caliber ? el("p", {class: "muted"}, caliber) : null) : null;
    const metrics = (data.metric_summary || []).map(item => el("section", {},
      el("h4", {}, item.name),
      pairs([["定义", item.business_definition], ["单位", item.unit],
        ["计算说明", item.calculation_notes], ["时间口径字段", item.default_time_field]].filter(entry => entry[1]))));
    const citations = (data.citations || []).map(item => badge(typeof item === "string" ? item :
      (item.title || item.doc_id || show(item))));
    const choices = (data.clarification?.options || []).map(item => el("li", {}, item.name || item.label || show(item)));
    return [
      el("section", {class: "card stack", "aria-label": "问数结果"},
        el("div", {class: "section-head"}, el("h3", {}, "问数结果"), badges),
        fallback ? el("div", {class: "notice warn", role: "alert"},
          `答案未核实 · ${data.unverified_reason || "交付前核对未通过，请查看下方核对明细。"}`) : null,
        data.data_cutoff_notice ? el("p", {class: "notice blue"}, data.data_cutoff_notice) : null,
        conditions,
        answer ? el("p", {class: "answer-text"}, answer) : null,
        choices.length ? el("ul", {}, choices) : null,
        trace.results(data, true),
        metrics.length ? el("div", {class: "stack"}, el("h4", {}, "指标口径"), metrics) : null,
        citations.length ? el("div", {class: "actions"}, el("strong", {}, "出处"), citations) : null),
      el("section", {class: "card"}, el("h3", {}, "v3 执行显微镜"), trace.render(data, {showResults: false}))
    ];
  }

  $("query-scope").addEventListener("change", loadExamples);
  $("query-form").addEventListener("submit", event => {
    event.preventDefault();
    const payload = {question: $("question").value, scope: $("query-scope").value || "all", as_of: $("query-day").value,
      thinking_mode: $("query-thinking").value || null};
    const result = $("query-result");
    busy(event.submitter || $("query-form").querySelector("[type=submit]"), async () => {
      result.setAttribute("aria-busy", "true");
      result.replaceChildren(empty("正在执行问数并核对结果…"));
      try { result.replaceChildren(...renderAnswer(await api("/api/v3/query", payload))); }
      catch (error) { result.replaceChildren(el("p", {class: "notice bad"}, error.message)); }
      finally { result.setAttribute("aria-busy", "false"); }
    });
  });

  function percent(value) {
    return Number.isFinite(value) ? `${(value * 100).toFixed(2)}%` : "—";
  }

  function metricValue(key, value, runs) {
    if (key === "consistent_numeric_rate" && runs < 3) return "待满三轮";
    return key.endsWith("_ms") ? ms(value) : percent(value);
  }

  function metricTiles(summary, timing = summary) {
    return el("div", {class: "metric-grid"}, measures.map(([key, label]) =>
      el("div", {class: "metric-tile"}, el("span", {class: "muted"}, label),
        el("strong", {}, metricValue(key, key.endsWith("_ms") ? timing[key] : summary[key], timing.runs)))));
  }

  function categories(categoriesData, runs) {
    const values = Object.entries(categoriesData || {});
    return values.length ? table(["分类", "次数", "数值正确率", "过程合规率", "一致率", "P90 耗时"],
      values.map(([key, val]) => [categoryNames[key] || key, val.total_attempts,
        percent(val.numeric_accuracy), percent(val.process_compliance_rate),
        metricValue("consistent_numeric_rate", val.consistent_numeric_rate, runs), ms(val.p90_latency_ms)]))
      : empty("该报告暂无分类得分");
  }

  function detailTitle(question, run, score) {
    const mark = score.numeric_passed == null ? "未记录得分" : score.numeric_passed ? "数值通过" : "数值未通过";
    return `${question || "题目"} · 第 ${run ?? "—"} 轮 · ${mark}`;
  }

  function detailList(rows, blind = false) {
    if (!rows.length) return empty("暂无逐题结果");
    return el("div", {class: "object-list"}, rows.map(row => {
      const score = blind ? row.score || {} : row;
      const result = blind ? row.result || {} : row;
      const title = detailTitle(blind ? row.question?.id : row.question_id, row.run, score);
      const item = el("details", {class: "trace-block"}, el("summary", {}, title));
      item.addEventListener("toggle", () => {
        if (!item.open || item.childElementCount > 1) return;
        const reason = score.business_failure_reason || score.failure_reason || score.numeric_failure_reason;
        const diagnostics = score.stage_diagnostics;
        item.append(el("div", {class: "stack"},
          el("p", {}, blind ? row.question?.question : row.question),
          blind && row.question?.ground_truth_sql ? fold("参考 SQL", el("pre", {}, row.question.ground_truth_sql)) : null,
          reason ? el("p", {class: "notice warn"}, reason) : null,
          diagnostics ? pairs([["表召回率", percent(diagnostics.table_recall)],
            ["字段召回率", percent(diagnostics.field_recall)], ["数值命中率", percent(diagnostics.value_hit_rate)]]) : null,
          result.answer_text ? el("p", {class: "answer-text"}, result.answer_text) : null,
          !(result.checklist || result.sql || result.tool_trace?.length || result.trace_steps?.length) ?
            el("p", {class: "muted"}, "本次报告未保存完整执行轨迹。") : null,
          trace.render(result)));
      });
      return item;
    }));
  }

  function markdownInline(source) {
    const nodes = [];
    const plainText = text => text.replace(/\*\*/g, "").replace(/`/g, "");
    const links = /\[([^\]\n]+)\]\((https?:\/\/(?:[^\s()]|\([^\s()]*\))+)\)/gi;
    let cursor = 0;
    for (const match of source.matchAll(links)) {
      let url;
      try { url = new URL(match[2]); } catch (_) { continue; }
      if (url.protocol !== "http:" && url.protocol !== "https:") continue;
      nodes.push(plainText(source.slice(cursor, match.index)),
        el("a", {href: url.href, target: "_blank", rel: "noopener noreferrer"}, plainText(match[1])));
      cursor = match.index + match[0].length;
    }
    nodes.push(plainText(source.slice(cursor)));
    return nodes;
  }

  function markdownView(source) {
    const output = el("div", {class: "stack"});
    let grid = [];
    const flushTable = () => {
      if (grid.length) output.append(table(grid[0].map(markdownInline),
        grid.slice(1).map(row => row.map(cell => el("span", {}, markdownInline(cell))))));
      grid = [];
    };
    for (const line of source.split("\n")) {
      if (line.startsWith("|")) {
        const cells = line.trim().split("|").slice(1, -1).map(item => item.trim());
        if (!cells.every(item => /^:?-+:?$/.test(item))) grid.push(cells);
        continue;
      }
      flushTable();
      if (!line.trim()) continue;
      if (line.startsWith("#")) output.append(el("h4", {}, markdownInline(line.replace(/^#+\s*/, ""))));
      else output.append(el("p", {}, markdownInline(line.replace(/^[-*]+\s*/, ""))));
    }
    flushTable();
    return output;
  }

  let reports = [];
  let reportsRequest = 0;

  function reportLabel(item) {
    const phase = `阶段 ${item.phase}`;
    const thinking = item.thinking_mode === "enabled" ? "思考开启" :
      item.thinking_mode === "disabled" ? "思考关闭" : "";
    return [phase, item.model, thinking, item.date || item.id].filter(Boolean).join(" · ");
  }

  function renderReport() {
    const selected = reports.find(item => item.id === $("reports-select").value);
    const panel = $("reports-detail");
    if (!selected) { panel.replaceChildren(empty("暂无可查看的公开报告")); return; }
    if (selected.format === "markdown") {
      panel.replaceChildren(markdownView(selected.markdown));
    } else {
      panel.replaceChildren(el("section", {}, el("h4", {}, "分类得分"),
        categories(selected.by_category, selected.summary.runs)),
      el("section", {}, el("h4", {}, "逐题明细"), detailList(selected.records)));
    }
  }

  async function loadReports() {
    const current = ++reportsRequest;
    try {
      const result = await api("/api/v3/eval-reports");
      if (current !== reportsRequest) return;
      const saved = $("reports-select").value;
      reports = result.reports;
      const zero = reports.filter(report => report.phase === 0 && report.format === "json");
      const latestZero = reports.find(report => report.phase === 0 && report.format === "markdown");
      const latestOne = reports.find(report => report.phase === 1 && report.format === "json");
      $("phase-zero").replaceChildren(zero.length ? table(
        ["模型", "思考模式", "样本次数", "工具格式正确率", "数值正确率", "一致率", "P90 耗时"],
        zero.map(report => [report.model, report.thinking_mode === "enabled" ? "开启" :
          report.thinking_mode === "disabled" ? "关闭" : "—", report.summary.total_attempts,
        percent(report.summary.tool_format_success_rate), percent(report.summary.numeric_accuracy),
        percent(report.summary.consistent_numeric_rate), ms(report.summary.p90_latency_ms)]))
        : empty("暂无阶段 0 对比报告"));
      if (latestZero) {
        $("phase-zero").append(fold("查看对比报告", markdownView(latestZero.markdown)));
      }
      $("phase-one").replaceChildren(latestOne ? el("div", {class: "stack"},
        el("div", {class: "actions"}, badge(
          latestOne.summary.passed == null ? "待判定" : latestOne.summary.passed ? "验收通过" : "验收未通过",
          latestOne.summary.passed ? "good" : "neutral"),
        el("span", {class: "muted"}, `${show(latestOne.date)} · 目录版本 ${show(latestOne.catalog_revision)}`)),
        metricTiles(latestOne.sql_metrics || latestOne.summary, latestOne.summary))
        : el("div", {class: "stack"}, empty("尚未收到阶段 1 公开验收报告"), metricTiles({})));
      $("reports-select").replaceChildren(...reports.map(item => el("option", {value: item.id}, reportLabel(item))));
      if (reports.some(item => item.id === saved)) $("reports-select").value = saved;
      renderReport();
    } catch (error) {
      if (current === reportsRequest) $("reports-detail").replaceChildren(empty(error.message));
    }
  }

  $("reports-select").addEventListener("change", renderReport);
  $("reports-refresh").addEventListener("click", event => busy(event.currentTarget, loadReports));

  async function upload(id) {
    const file = $(id).files[0];
    if (!file) throw new Error("请选择 JSON 文件");
    if (file.size > 16 * 1024 * 1024) throw new Error("文件大小上限为 16 MiB");
    try { return JSON.parse(await file.text()); }
    catch { throw new Error("无法读取 JSON 文件，请检查文件格式"); }
  }

  let blindState = {};
  let blindRequest = 0;
  let blindTimer = null;

  function displayBlind(state) {
    clearTimeout(blindTimer);
    blindState = state;
    const active = ["running", "cancelling"].includes(state.status);
    const count = state.completed_attempts || 0;
    const total = state.total_attempts || 0;
    $("blind-state").replaceChildren(state.status_label || "暂无任务");
    $("blind-state").className = `badge ${active ? "blue" : state.status === "failed" ? "bad" : "neutral"}`;
    $("blind-progress").max = Math.max(1, total);
    $("blind-progress").value = count;
    $("blind-count").textContent = `${count} / ${total}`;
    $("blind-form").querySelector("button").disabled = active;
    $("blind-cancel").disabled = state.status !== "running";
    $("blind-clear").disabled = active || !state.job_id;
    $("blind-details").disabled = count === 0;
    $("blind-export").hidden = $("blind-export-json").hidden = !state.summary;
    $("blind-summary").replaceChildren(...(state.summary ? [metricTiles(state.summary)] : []));
    if (state.error) feedback($("blind-message"), state.error, "error");
    if (active) blindTimer = setTimeout(pollBlind, 900);
  }

  async function pollBlind() {
    const request = ++blindRequest;
    try {
      const state = await api("/api/v3/blind-eval/status");
      if (request === blindRequest) {
        if (blindState.job_id && blindState.job_id !== state.job_id) $("blind-detail-list").replaceChildren();
        displayBlind(state);
      }
    } catch (error) {
      if (request !== blindRequest) return;
      feedback($("blind-message"), error.message, "error");
      if (["running", "cancelling"].includes(blindState.status)) {
        clearTimeout(blindTimer);
        blindTimer = setTimeout(pollBlind, 2500);
      }
    }
  }

  async function blindAction(action, payload) {
    ++blindRequest;
    clearTimeout(blindTimer);
    try {
      const state = await api(`/api/v3/blind-eval/${action}`, payload);
      if (action !== "cancel") $("blind-detail-list").replaceChildren();
      feedback($("blind-message"));
      displayBlind(state);
    } catch (error) {
      await pollBlind();
      feedback($("blind-message"), error.message, "error");
    }
  }

  $("blind-form").addEventListener("submit", event => {
    event.preventDefault();
    busy(event.submitter || $("blind-form").querySelector("button"), async () => {
      try {
        const benchmark = await upload("blind-file");
        await blindAction("start", {benchmark, scope: $("blind-scope").value,
          runs: $("blind-runs").valueAsNumber, concurrency: $("blind-concurrency").valueAsNumber});
        if (blindState.job_id) $("blind-file").value = "";
      } catch (error) { feedback($("blind-message"), error.message, "error"); }
    }).finally(() => {
      $("blind-form").querySelector("button").disabled = ["running", "cancelling"].includes(blindState.status);
    });
  });
  $("blind-cancel").addEventListener("click", () => blindAction("cancel", {job_id: blindState.job_id}));
  $("blind-clear").addEventListener("click", () => blindAction("clear", {}));
  $("blind-details").addEventListener("click", event => busy(event.currentTarget, async () => {
    const current = blindState.job_id;
    try {
      const result = await api("/api/v3/blind-eval/details");
      if (current === blindState.job_id) $("blind-detail-list").replaceChildren(detailList(result.details, true));
    } catch (error) { feedback($("blind-message"), error.message, "error"); }
  }).finally(() => { $("blind-details").disabled = !(blindState.completed_attempts > 0); }));

  $("distractor-form").addEventListener("submit", event => {
    event.preventDefault();
    busy(event.submitter || $("distractor-form").querySelector('button[type="submit"]'), async () => {
      const target = $("distractor-result");
      target.replaceChildren(empty("正在比较干扰前后的选表召回率…"));
      try {
        const catalog = await upload("distractor-file");
        const data = await api("/api/v3/distractor-eval", {tables: catalog?.tables, relations: catalog?.relations,
          metrics: catalog?.metrics, scope: $("distractor-scope").value});
        const channels = [["table", "按表检索"], ["field", "按字段检索"], ["metric", "按指标检索"]];
        target.replaceChildren(
          el("div", {class: "actions"}, badge(data.passed ? "达到目标" : "未达到目标", data.passed ? "good" : "warn"),
            el("span", {}, `加入 ${data.distractor_count} 张干扰表 · 召回率下降 ${data.drop_pp.toFixed(2)} 个百分点`)),
          pairs([["基准召回率", percent(data.baseline_table_recall)], ["加入干扰表后", percent(data.distractor_table_recall)],
            ["单表检索第 1 名为干扰表", `${percent(data.table_only_top1_distractor_rate)}（${data.table_only_top1_distractor_count} 题）`]]),
          table(["检索方式", "基准召回率", "干扰后召回率"], channels.map(([key, label]) => {
            const item = data.by_search_channel[key];
            return [label, percent(item.baseline_table_recall), percent(item.distractor_table_recall)];
          })),
          fold("逐题选表对照", table(["题号", "参考表", "基准召回率", "干扰后召回率", "单表检索第 1 名为干扰表"],
            data.per_question_summary.map(item => [item.question_id, item.required_tables.join("、"),
              percent(item.baseline_table_recall), percent(item.distractor_table_recall), item.table_only_top1_distractor]))));
      } catch (error) { target.replaceChildren(el("p", {class: "notice bad"}, error.message)); }
    });
  });

  const distractorEndpoint = "/api/v3/distractor-e2e";
  let distractorState = {};
  let distractorTimer;
  let distractorRequest = 0;
  let distractorPending = false;
  let distractorActionError = "";

  function distractorActive() {
    return ["running", "cancelling"].includes(distractorState.status);
  }

  function renderDistractorState(state) {
    clearTimeout(distractorTimer);
    distractorState = state;
    const total = state.total_attempts || 0;
    const done = state.completed_attempts || 0;
    const active = distractorActive();
    const tone = state.status === "failed" ? "bad" : active ? "blue" : "neutral";
    $("distractor-e2e-state").textContent = state.status_label || "暂无任务";
    $("distractor-e2e-state").className = `badge ${tone}`;
    $("distractor-e2e-progress").max = Math.max(1, total);
    $("distractor-e2e-progress").value = done;
    $("distractor-e2e-count").textContent = `${done} / ${total}`;
    $("distractor-e2e-start").disabled = active || distractorPending;
    $("distractor-e2e-cancel").disabled = state.status !== "running" || distractorPending;
    $("distractor-e2e-clear").disabled = active || !state.job_id || distractorPending;
    const error = distractorActionError || state.error;
    feedback($("distractor-e2e-message"), error || (state.job_id ?
      (state.baseline_rerun ? "基准使用本次重新测算的结果。" : "基准使用同范围公开报告的结果。") : ""),
      error ? "error" : "");
    const summary = state.summary;
    const labels = {
      answered: "已回答", no_data: "暂无数据", unverified_fallback: "未核实兜底",
      rejected: "已拒答", clarified: "已澄清", error: "查询失败"
    };
    $("distractor-e2e-result").replaceChildren(...(summary ? [
      summary.error_count > 0 ? el("p", {class: "notice bad", role: "alert"},
        `注意：有 ${summary.error_count} 题发生运行时异常未能正常执行，请先排查异常而非判定模型答错。`) :
        el("div", {class: "actions"}, badge(summary.passed ? "通过端到端验收" : "未通过端到端验收",
        summary.passed ? "good" : "warn")),
      pairs([["基准数值正确率", percent(summary.baseline_accuracy)],
        ["干扰后数值正确率", percent(summary.distractor_accuracy)],
        ["正确率下降（至多 5 个百分点）", `${summary.accuracy_drop_pp.toFixed(2)} 个百分点`],
        ["已核实答案使用干扰表次数（要求为 0）", summary.verified_distractor_used_count],
        ["最终 SQL 使用干扰表次数", summary.any_distractor_used_count]]),
      fold("逐题端到端对照", table(["题号", "数值通过", "状态/异常", "核对徽章", "用到的干扰表"],
        summary.per_question_summary.map(item => [item.question_id, item.numeric_passed,
          item.error_message || labels[item.status] || "未记录", item.verification_badge,
          item.used_distractor_tables.join("、")])), true)
    ] : []));
    if (active && !distractorPending) distractorTimer = setTimeout(pollDistractor, 900);
  }

  async function pollDistractor() {
    if (distractorPending) return;
    const request = ++distractorRequest;
    clearTimeout(distractorTimer);
    try {
      const state = await api(`${distractorEndpoint}/status`);
      if (request === distractorRequest) renderDistractorState(state);
    } catch (error) {
      if (request !== distractorRequest) return;
      feedback($("distractor-e2e-message"), distractorActionError || error.message, "error");
      if (distractorActive()) distractorTimer = setTimeout(pollDistractor, 2500);
    }
  }

  async function distractorAction(action, payload) {
    if (distractorPending) return;
    distractorPending = true;
    distractorActionError = "";
    ++distractorRequest;
    clearTimeout(distractorTimer);
    let state = distractorState;
    for (const control of ["start", "cancel", "clear"]) $(`distractor-e2e-${control}`).disabled = true;
    try {
      state = await api(`${distractorEndpoint}/${action}`, await payload());
    } catch (failure) { distractorActionError = failure.message; }
    finally {
      distractorPending = false;
      renderDistractorState(state);
      if (distractorActionError) await pollDistractor();
    }
  }

  $("distractor-e2e-start").addEventListener("click", () => {
    if (!$("distractor-form").reportValidity()) return;
    const scope = $("distractor-scope").value;
    const rerun_baseline = $("distractor-rerun-baseline").checked;
    distractorAction("start", async () => {
      const catalog = await upload("distractor-file");
      return {tables: catalog?.tables, relations: catalog?.relations, metrics: catalog?.metrics, scope, rerun_baseline};
    });
  });
  $("distractor-e2e-cancel").addEventListener("click",
    () => distractorAction("cancel", () => ({job_id: distractorState.job_id})));
  $("distractor-e2e-clear").addEventListener("click", () => distractorAction("clear", () => ({})));

  const stages = new Set();
  let auditRequest = 0;

  function auditDetail(row) {
    const responses = row.messages?.filter(item => item.role === "tool") || [];
    showDialog("脱敏调用详情", el("div", {class: "stack"},
      pairs([["调用时间", row.timestamp], ["执行阶段", row.stage], ["模型", row.model]]),
      row.error ? el("p", {class: "notice bad"}, row.error) : null,
      row.messages ? fold("完整提示词", el("pre", {}, show(row.messages)), true) :
        empty("该记录仅包含调用摘要，提示词与回复详情不可用。"),
      row.reply != null ? fold("模型回复", el("pre", {}, show(row.reply)), true) : null,
      responses.length ? fold("提示词中的工具响应", el("pre", {}, show(responses))) : null,
      row.tool_arguments?.length ? fold("工具调用与参数", el("pre", {}, show(row.tool_arguments))) :
        row.tool_calls?.length ? fold("工具调用摘要", el("pre", {}, show(row.tool_calls))) : null));
  }

  async function loadAudit() {
    const current = ++auditRequest;
    const params = new URLSearchParams({limit: "100", stage: $("audit-stage").value.trim(), status: $("audit-state").value});
    try {
      const data = await api(`/api/v3/llm-logs?${params}`);
      if (current !== auditRequest) return;
      for (const row of data.logs) if (row.stage) stages.add(row.stage);
      $("audit-stages").replaceChildren(...[...stages].sort().map(stage => el("option", {value: stage})));
      $("audit-logs").replaceChildren(table(["时间", "阶段", "模型", "状态", "耗时", "输入 / 输出 / 思考词元",
        "工具调用", "详情"], data.logs.map(row => [
        row.timestamp, row.stage, row.model,
        badge(row.status_label || ({success: "成功", error: "失败", cancelled: "已取消"}[row.status]) || "未记录",
          row.status === "success" ? "good" : row.status === "error" ? "bad" : "neutral"),
        ms(row.elapsed_ms), [row.prompt_tokens, row.completion_tokens, row.reasoning_tokens].map(show).join(" / "),
        row.tool_calls?.length || 0, el("button", {type: "button", onclick: () => auditDetail(row)}, "查看")
      ])));
    } catch (error) {
      if (current === auditRequest) $("audit-logs").replaceChildren(empty(error.message));
    }
  }

  $("audit-form").addEventListener("submit", event => { event.preventDefault(); loadAudit(); });
  const governance = window.MetadataEditor.mount($("metadata-root"), {api, busy, showDialog});

  const tabs = Array.from(document.querySelectorAll("[role=tab]"));
  const entries = [null, () => { loadReports(); pollBlind(); pollDistractor(); }, () => governance.open(), loadAudit];

  function selectTab(index, focus = false) {
    for (const [position, tab] of tabs.entries()) {
      const selected = position === index;
      tab.setAttribute("aria-selected", selected);
      tab.tabIndex = selected ? 0 : -1;
      $(tab.getAttribute("aria-controls")).hidden = !selected;
    }
    if (focus) tabs[index].focus();
    entries[index]?.();
  }

  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => selectTab(index));
    tab.addEventListener("keydown", event => {
      const target = {ArrowLeft: (index + 3) % 4, ArrowRight: (index + 1) % 4, Home: 0, End: 3}[event.key];
      if (target === undefined) return;
      event.preventDefault();
      selectTab(target, true);
    });
  });
  api("/api/model-status").then(displayModel).catch(() => { $("model-status").textContent = "配置模型"; });
  loadExamples();
})();
