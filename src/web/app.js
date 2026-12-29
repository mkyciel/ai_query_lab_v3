"use strict";

(() => {
  const {el, show, badge, empty, table, fold, pairs, ms, codeBlock} = window.WorkbenchUI;
  const trace = window.TraceInspector;
  const $ = id => document.getElementById(id);
  const providerNames = {
    deepseek: "DeepSeek", dashscope: "阿里云百炼", zhipu: "智谱 AI",
    moonshot: "月之暗面", openai: "OpenAI", ollama: "本机 Ollama", custom: "自定义"
  };
  const categoryNames = {
    A_standard_metric: "标准指标", B_synonym_colloquial: "同义表达", C_field_selection_trap: "字段选择",
    D_join_fanout_dedup: "关联与去重", E1_should_clarify: "应澄清", E2_should_not_clarify: "无需澄清",
    F_data_and_policy: "数值与制度", G1_should_refuse: "应拒答", G2_should_not_refuse: "可回答",
    H_analysis_probe: "分析探针", I_attribution_probe: "归因探针"
  };
  const measures = [
    ["numeric_accuracy", "数值正确率"], ["process_compliance_rate", "过程合规率"],
    ["verified_wrong_number_rate", "已核实错数率"], ["unverified_fallback_rate", "未核实占比"],
    ["false_block_rate", "核对误拦率"], ["table_recall", "表召回率"], ["field_recall", "字段召回率"],
    ["consistent_numeric_rate", "三轮一致率"], ["p50_latency_ms", "P50 耗时"], ["p90_latency_ms", "P90 耗时"]
  ];
  async function request(path, payload, method = payload === undefined ? "GET" : "POST") {
    let response;
    try {
      response = await fetch(path, payload === undefined ? {method} : {
        method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)
      });
    } catch {
      throw new Error("无法连接本地服务，请稍后重试");
    }
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      const error = new Error(result.error || "请求未完成");
      error.status = response.status;
      error.payload = result;
      throw error;
    }
    return response;
  }

  async function api(path, payload, method) {
    const response = await request(path, payload, method);
    return response.json();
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

  function showDialog(title, body, actions = [], variant = "") {
    const dialog = $("workbench-dialog");
    dialog.querySelector(".flow-shell")?.disposeFlow();
    delete dialog.dataset.blindJobId;
    dialog.className = variant;
    dialog.replaceChildren(
      el("div", {class: "section-head"}, el("h2", {id: "workbench-dialog-title"}, title),
        el("button", {type: "button", class: "icon-button", "aria-label": "关闭",
          onclick: () => dialog.close()}, "×")),
      body,
      ...(actions.length ? [el("div", {class: "actions end"}, actions)] : []));
    if (!dialog.open) dialog.showModal();
    return dialog;
  }

  $("workbench-dialog").addEventListener("close", event => {
    const dialog = event.currentTarget;
    if (dialog.open || !dialog.classList.contains("flow-dialog")) return;
    dialog.querySelector(".flow-shell")?.disposeFlow();
    dialog.replaceChildren();
    delete dialog.dataset.blindJobId;
  });

  let modelStatus = {};
  let presets = {};
  let editingProfile = null;
  let manualProfileName = false;
  let modelBusy = false;
  const modelDialog = $("model-dialog");
  const modelQuickSelect = $("model-quick-select");

  function providerName(provider) {
    return providerNames[provider] || provider;
  }

  function defaultProfileName(provider, model) {
    return `${providerName(provider)} · ${model.trim() || "未命名模型"}`;
  }

  function setModelBusy(value) {
    modelBusy = value;
    modelQuickSelect.disabled = value || !modelStatus.profiles?.length;
    for (const id of ["model-trigger", "model-fields", "model-close", "model-new", "model-test", "model-save", "model-activate"]) {
      $(id).disabled = value;
    }
    $("model-delete").disabled = value || !editingProfile || modelStatus.profiles?.length <= 1;
    for (const button of $("model-profiles").querySelectorAll("button")) button.disabled = value;
  }

  function displayModel(status) {
    modelStatus = status;
    modelQuickSelect.replaceChildren(...(status.profiles || []).map(profile =>
      el("option", {value: profile.id}, `${profile.name} · ${profile.configured ? "已就绪" : "待配置"}`)));
    modelQuickSelect.value = status.active_profile_id;
    const dot = $("model-dot");
    dot.hidden = false;
    dot.classList.toggle("ready", Boolean(status.configured));
    feedback($("model-status"), status.configured ? `当前模型 ${status.model}` : "当前方案待配置");
  }

  function renderProfiles() {
    $("model-profiles").replaceChildren(...modelStatus.profiles.map(profile => el("li", {},
      el("button", {type: "button", class: "asset-option", "aria-current": profile.id === editingProfile?.id ? "true" : null,
        disabled: modelBusy, onclick: () => {
          selectProfile(profile);
          $("model-profile-name").focus();
        }},
      el("strong", {}, profile.name),
      el("span", {class: "actions"},
        badge(providerName(profile.provider), "neutral"),
        profile.active ? badge("当前生效", "blue") : null,
        badge(profile.configured ? "已就绪" : "待配置", profile.configured ? "good" : "warn"))))));
  }

  function modelOrigin(address) {
    try { return new URL(address).origin; }
    catch { return ""; }
  }

  function localModel() {
    if ($("model-provider").value === "ollama") return true;
    try { return ["localhost", "127.0.0.1", "[::1]"].includes(new URL($("model-base").value).hostname); }
    catch { return false; }
  }

  function updateModelKeyHint() {
    const local = localModel();
    const saved = editingProfile;
    const sameKey = saved?.api_key_present && saved.api_key_env === $("model-key-env").value.trim() &&
      modelOrigin(saved.base_url) === modelOrigin($("model-base").value);
    $("model-key-label").textContent = local ? "API 密钥（选填）" : "API 密钥";
    $("model-key-hint").textContent = local ? "本机服务无需密钥（选填）。" : sameKey ?
      "已配置密钥，留空保留已有密钥。" : "留空沿用对应环境变量中的密钥。接口地址变更时请使用该地址对应的密钥。";
  }

  function updateProfileName() {
    if (!manualProfileName) {
      $("model-profile-name").value = defaultProfileName($("model-provider").value, $("model-name").value);
    }
  }

  function clearDiscoveredModels() {
    $("model-discovered-label").hidden = true;
    $("model-discovered").replaceChildren();
  }

  function selectProfile(profile) {
    editingProfile = profile;
    const provider = profile?.provider || modelStatus.provider;
    const config = profile || presets[provider];
    manualProfileName = Boolean(profile && ![
      defaultProfileName(provider, profile.model),
      // 兼容服务端为旧方案生成的默认名称。
      `${{zhipu: "智谱", ollama: "Ollama"}[provider]} · ${profile.model || "未命名模型"}`
    ].includes(profile.name));
    $("model-edit-title").textContent = profile ? "编辑方案" : "新建方案";
    $("model-provider").value = provider;
    $("model-name").value = config.model || "";
    $("model-base").value = config.base_url || "";
    $("model-profile-name").value = profile?.name || defaultProfileName(provider, config.model || "");
    $("model-key-env").value = config.api_key_env || "";
    $("model-timeout").value = profile?.timeout_seconds ?? modelStatus.timeout_seconds;
    $("model-thinking").value = profile?.thinking_mode || "disabled";
    $("model-key").value = "";
    $("model-discover").hidden = provider !== "ollama";
    $("model-advanced").open = false;
    clearDiscoveredModels();
    updateModelKeyHint();
    renderProfiles();
    feedback($("model-message"));
    setModelBusy(modelBusy);
  }

  function modelPayload() {
    const provider = $("model-provider").value;
    const base_url = $("model-base").value.trim();
    const api_key = $("model-key").value;
    const api_key_env = $("model-key-env").value.trim();
    const keepSavedEnv = editingProfile && modelOrigin(editingProfile.base_url) === modelOrigin(base_url);
    const usePresetEnv = api_key_env === presets[provider].api_key_env;
    return {provider, base_url, api_key, model: $("model-name").value.trim(),
      api_key_env: localModel() && !api_key && !keepSavedEnv && usePresetEnv ? "" : api_key_env,
      timeout_seconds: $("model-timeout").valueAsNumber, thinking_mode: $("model-thinking").value};
  }

  function validateModel(testing) {
    if (!$("model-key-env").validity.valid || !$("model-timeout").validity.valid) $("model-advanced").open = true;
    for (const id of ["model-profile-name", "model-name", "model-base", "model-timeout", "model-key-env"]) {
      if (testing && id === "model-profile-name") continue;
      if (!$(id).reportValidity()) return false;
    }
    if (!testing && !$("model-profile-name").value.trim()) {
      feedback($("model-message"), "请输入方案名称。", "error");
      $("model-profile-name").focus();
      return false;
    }
    return true;
  }

  async function modelTask(outlet, progress, run) {
    if (modelBusy) return;
    setModelBusy(true);
    feedback(outlet, progress);
    try { await run(); }
    catch (error) { feedback(outlet, error.message, "error"); }
    finally { setModelBusy(false); }
  }

  async function updateModel(testing, activate = false) {
    if (modelBusy || !validateModel(testing)) return;
    const outlet = $("model-message");
    await modelTask(outlet, testing ? "正在测试连通性…" : "正在保存方案…", async () => {
      const payload = modelPayload();
      if (testing) {
        const result = await api("/api/model-config/test", {
          ...payload, ...(editingProfile ? {profile_id: editingProfile.id} : {})
        });
        feedback(outlet, result.message, result.ok ? "success" : "error");
        return;
      }
      const id = editingProfile?.id;
      const previousIds = new Set(modelStatus.profiles.map(profile => profile.id));
      const result = await api("/api/model-profiles", {
        ...payload, name: $("model-profile-name").value.trim(), ...(id ? {id} : {}), activate
      });
      displayModel(result);
      selectProfile(result.profiles.find(profile => id ? profile.id === id : !previousIds.has(profile.id))
        || result.profiles.find(profile => profile.active));
      feedback(outlet, activate ? `已保存并启用 ${editingProfile.name}` : `已保存 ${editingProfile.name}`, "success");
    });
  }

  modelQuickSelect.addEventListener("change", () => {
    const profile_id = modelQuickSelect.value;
    if (profile_id === modelStatus.active_profile_id) return;
    modelTask($("model-status"), "正在切换模型…", async () => {
      try {
        const result = await api("/api/model-profiles/switch", {profile_id});
        displayModel(result);
        feedback($("model-status"), `已切换至 ${result.model}${result.configured ? "" : "（待配置）"}`, "success");
      } catch (error) {
        const current = await api("/api/model-status").catch(() => modelStatus);
        displayModel(current);
        throw error;
      }
    });
  });

  $("model-trigger").addEventListener("click", async () => {
    let loaded = false;
    await modelTask($("model-status"), "正在读取模型方案…", async () => {
      const [status, options] = await Promise.all([api("/api/model-status"), api("/api/model-presets")]);
      presets = options;
      displayModel(status);
      $("model-provider").replaceChildren(...Object.keys(presets).map(provider =>
        el("option", {value: provider}, providerName(provider))));
      selectProfile(status.profiles.find(profile => profile.active));
      loaded = true;
    });
    if (loaded) {
      modelDialog.showModal();
      $("model-profile-name").focus();
    }
  });
  $("model-new").addEventListener("click", () => {
    selectProfile(null);
    $("model-profile-name").focus();
  });
  $("model-profile-name").addEventListener("input", () => { manualProfileName = true; });
  $("model-name").addEventListener("input", updateProfileName);
  $("model-provider").addEventListener("change", () => {
    const provider = $("model-provider").value;
    const config = provider === editingProfile?.provider ? editingProfile : presets[provider];
    $("model-name").value = config.model;
    $("model-base").value = config.base_url;
    $("model-key-env").value = config.api_key_env;
    $("model-key").value = "";
    $("model-discover").hidden = provider !== "ollama";
    clearDiscoveredModels();
    updateProfileName();
    updateModelKeyHint();
    feedback($("model-message"));
  });
  $("model-base").addEventListener("input", () => {
    clearDiscoveredModels();
    updateModelKeyHint();
  });
  $("model-key-env").addEventListener("input", updateModelKeyHint);
  $("model-discover").addEventListener("click", () => {
    if (!$("model-base").reportValidity()) return;
    modelTask($("model-message"), "正在检测本机模型…", async () => {
      clearDiscoveredModels();
      const result = await api(`/api/model-ollama-models?base_url=${encodeURIComponent($("model-base").value.trim())}`);
      if (!result.ok) throw new Error(result.message);
      const models = [...new Set(result.models)];
      $("model-discovered").replaceChildren(el("option", {value: ""}, "请选择模型"),
        ...models.map(model => el("option", {value: model}, model)));
      $("model-discovered-label").hidden = !models.length;
      feedback($("model-message"), models.length ? `找到 ${models.length} 个本机模型` : "本机尚未安装模型。",
        models.length ? "success" : "");
    });
  });
  $("model-discovered").addEventListener("change", () => {
    const model = $("model-discovered").value;
    if (!model) return;
    $("model-name").value = model;
    updateProfileName();
  });
  $("model-close").addEventListener("click", () => modelDialog.close());
  modelDialog.addEventListener("cancel", event => { if (modelBusy) event.preventDefault(); });
  modelDialog.addEventListener("close", () => { $("model-key").value = ""; });
  $("model-test").addEventListener("click", () => updateModel(true));
  $("model-form").addEventListener("submit", event => {
    event.preventDefault();
    updateModel(false, event.submitter !== $("model-save"));
  });
  $("model-delete").addEventListener("click", () => {
    if (modelBusy || !editingProfile || modelStatus.profiles.length <= 1) return;
    const {id, name, active} = editingProfile;
    const detail = active ? "删除后将自动启用剩余方案中的第一项。" : "";
    if (!window.confirm(`确定删除方案“${name}”？${detail}`)) return;
    modelTask($("model-message"), "正在删除方案…", async () => {
      const result = await api(`/api/model-profiles/${encodeURIComponent(id)}`, undefined, "DELETE");
      displayModel(result);
      selectProfile(result.profiles.find(profile => profile.active));
      feedback($("model-message"), active ? `已删除方案，当前方案为 ${result.active_profile_name}` : "已删除方案", "success");
    });
  });

  let exampleRequest = 0;
  function renderExamples(examples) {
    const filters = $("query-example-categories");
    const outlet = $("query-examples");
    const groups = new Map();
    for (const item of examples) {
      const category = item.category || "未分类";
      if (!groups.has(category)) groups.set(category, []);
      groups.get(category).push(item);
    }
    const options = [["全部", examples], ...Array.from(groups, ([category, items]) => [
      Object.hasOwn(categoryNames, category) ? categoryNames[category] : category, items
    ])];
    function select(index) {
      Array.from(filters.children).forEach((button, position) => button.setAttribute("aria-pressed", position === index));
      const items = options[index][1];
      outlet.replaceChildren(...(items.length ? items.map(item => el("button", {type: "button", onclick: () => {
        $("question").value = item.question;
        $("question").focus();
      }}, item.question)) : [empty("当前目录暂无示例")]));
    }
    filters.hidden = !groups.size;
    filters.replaceChildren(...options.map(([name], index) => el("button", {type: "button",
      "aria-controls": "query-examples", onclick: () => select(index)}, name)));
    select(0);
  }

  async function loadExamples() {
    const request = ++exampleRequest;
    $("query-example-categories").hidden = true;
    $("query-examples").replaceChildren(el("span", {class: "muted"}, "正在载入示例"));
    try {
      const data = await api("/api/v3/examples?scope=all");
      if (request !== exampleRequest) return;
      $("query-day").value ||= data.as_of;
      $("query-scope-summary").hidden = false;
      $("query-scope-summary").textContent = `当前目录 ${data.table_count} 张表`;
      const period = data.business_period;
      const start = period?.start ?? period?.start_date;
      const end = period?.end ?? period?.end_date;
      $("query-info").textContent = start && end ? `开发集数据周期 ${start} 至 ${end}` : "";
      renderExamples(data.examples);
    } catch (error) {
      if (request === exampleRequest) $("query-examples").replaceChildren(empty(error.message));
    }
  }

  function attributionView(report) {
    const kindNames = {
      additive: "可相加贡献占比", distinct_count: "去重计数变化量", ratio_or_composite: "双效应分解"
    };
    const period = report.baseline_vs_target_period || {};
    const records = value => Array.isArray(value) ? value : Object.values(value || {});
    const variance = records(report.variance_tables);
    const evidence = records(report.evidence_queries);
    const evidenceId = item => item.evidence_id ?? item.tool_call_id ?? item.call_id ?? item.id ?? item.source_id;
    const tableId = item => item.variance_table_id ?? item.table_id ?? item.id;
    const evidenceCard = new Map();
    const varianceCard = new Map();
    const number = value => typeof value === "number" ?
      value.toLocaleString("zh-CN", {maximumSignificantDigits: 12}) : value;
    const rate = value => typeof value === "number" ?
      value.toLocaleString("zh-CN", {style: "percent", maximumSignificantDigits: 8}) : value;
    const pp = value => typeof value === "number" ? `${number(value * 100)} 个百分点` : value;

    function resultTable(item) {
      const result = item.result ?? item.returned_result ?? item;
      if (Array.isArray(result)) {
        if (!result.length) return empty("未返回结果行");
        if (Array.isArray(result[0])) return trace.results({...item, rows: result});
        const columns = [...new Set(result.flatMap(row => Object.keys(row)))];
        return table(columns, result.map(row => columns.map(column => row[column])));
      }
      const rows = result.formatted_rows?.length ? result.formatted_rows : result.rows ?? result.result_rows;
      if (Array.isArray(rows) && rows.length && !Array.isArray(rows[0]) && typeof rows[0] === "object") {
        const columns = result.columns?.length ? result.columns : [...new Set(rows.flatMap(row => Object.keys(row)))];
        return table(columns, rows.map(row => columns.map(column => row[column])));
      }
      return trace.results({...result, rows}) || empty("未返回结果行");
    }

    const evidenceCards = evidence.map((item, index) => {
      const id = evidenceId(item);
      const card = fold([id || `证据 ${index + 1}`, item.label ?? item.title].filter(Boolean).join(" · "),
        el("div", {class: "stack"},
          item.sql ? codeBlock(item.sql) : empty("未返回执行 SQL"),
          item.params && Object.keys(item.params).length ? fold("执行参数", codeBlock(item.params)) : null,
          item.row_count != null ? el("p", {class: "muted"}, `返回 ${item.row_count} 行`) : null,
          resultTable(item)));
      if (id != null) evidenceCard.set(id, card);
      return card;
    });
    const varianceCards = variance.map(item => {
      const composite = item.kind === "ratio_or_composite";
      const additive = item.kind === "additive";
      const unit = String(item.unit ?? "").trim();
      const ratio = /[%％]|百分比|小数比例/.test(unit) || unit === "比例";
      const formatValue = ratio ? rate : number;
      const formatChange = ratio ? pp : number;
      const columns = composite ? ["维度值", ratio ? "基准率" : "基准期", ratio ? "目标率" : "目标期",
        "组内变化", ratio ? "自身比率变化影响" : "自身水平变化影响", "结构占比变化影响", "总影响（双效应合计）"] :
        ["维度值", "基准期", "目标期", "变化量", ...(additive ? ["贡献占比"] : [])];
      const rows = [...(item.total ? [item.total] : []), ...(item.rows || [])].map(row => {
        const label = row === item.total ? "总体" : row.dimension_label ?? row.dimension_value ?? row.row_key ?? row.label;
        const delta = row.delta ?? row.total_change ?? row.change;
        const values = [label, formatValue(row.baseline_value ?? row.baseline_rate ?? row.baseline),
          formatValue(row.target_value ?? row.target_rate ?? row.target), formatChange(delta)];
        if (composite) values.push(formatChange(row.rate_effect), formatChange(row.mix_effect), formatChange(row.total_effect));
        if (additive) values.push(rate(row.contribution_share));
        return values;
      });
      const card = el("section", {class: "stack", tabindex: "-1"},
        el("div", {class: "actions"},
          el("h4", {}, `${item.metric_name} · ${item.dimension_label || "总体"}`),
          kindNames[item.kind] ? badge(kindNames[item.kind], "blue") : null,
          unit && !ratio ? badge(unit) : null),
        table(columns, rows, "attribution-table"),
        [item.non_additive_notice, item.aggregation_notice, item.decomposition_notice, item.zero_weight_notice]
          .filter(Boolean).map(note => el("p", {class: "notice blue"}, note)));
      if (tableId(item) != null) varianceCard.set(tableId(item), card);
      return card;
    });

    const funnel = report.funnel_conversion_table;
    const stageCard = new Map();
    function funnelView() {
      const effect = funnel.volume_effect;
      const unit = funnel.stage_unit || "";
      const amount = value => value.toLocaleString("zh-CN", {maximumFractionDigits: 2});
      const percent = value => value.toLocaleString("zh-CN", {style: "percent", maximumFractionDigits: 2});
      const stages = records(funnel.rows).map(stage => {
        const mark = stage.row_key === funnel.top_drag_stage?.row_key ? badge("最大拖累", "bad") :
          stage.row_key === funnel.secondary_drag_stage?.row_key ? badge("次要拖累", "warn") : null;
        const queries = (stage.source_ids || []).map(id => evidence.find(item => evidenceId(item) === id)).filter(Boolean);
        const card = el("details", {class: "funnel-stage"},
          el("summary", {}, el("strong", {}, stage.stage_label), mark,
            el("span", {}, `转化率 ${percent(stage.baseline_value)} → ${percent(stage.target_value)}`),
            el("span", {class: "muted"}, `对整体转化率的影响 ${amount(stage.rate_effect * 100)} 个百分点`)),
          el("div", {class: "stack"},
            table(["取数项", "基准期", "目标期"], [
              [`${stage.from_label}${unit ? `（${unit}）` : ""}`, ...(stage.from_values || []).map(amount)],
              [`${stage.to_label}${unit ? `（${unit}）` : ""}`, ...(stage.to_values || []).map(amount)],
              ["环节转化率", percent(stage.baseline_value), percent(stage.target_value)]
            ], "attribution-table"),
            queries.length ? queries.map(item => fold(`来源 SQL · ${item.label}`, el("div", {class: "stack"},
              codeBlock(item.sql),
              item.params && Object.keys(item.params).length ? codeBlock(item.params) : null))) :
              empty("未返回该环节的来源 SQL")));
        stageCard.set(stage.row_key, card);
        return card;
      });
      return el("section", {class: "stack"}, el("h3", {}, "转化漏斗"),
        el("p", {class: "muted"}, "点击环节可查看两期取数和来源 SQL。", funnel.notice),
        el("div", {class: "evidence-list"}, stages),
        effect ? el("p", {class: "notice blue"}, `${effect.end_label}变化 ${amount(effect.end_delta)} ${unit}，其中`
          + `${effect.entry_label}的规模变化影响 ${amount(effect.entry_effect)} ${unit}，`
          + `整体转化率变化影响 ${amount(effect.conversion_effect)} ${unit}。`) : null);
    }
    const funnelCard = funnel?.rows?.length ? funnelView() : null;

    function citation(item) {
      const source = typeof item === "string" ? item : item.source_id ?? evidenceId(item);
      const label = typeof item === "string" ? item : item.label ?? item.ref_id ?? source;
      const value = item.formatted_value ?? item.value;
      const text = [label, value].filter(part => part != null).join(" · ");
      const target = source === funnel?.table_id ? stageCard.get(item.row_key) :
        evidenceCard.get(source) || varianceCard.get(source);
      if (!target) return badge(text || "程序引用", "blue");
      return el("button", {type: "button", class: "evidence-ref", onclick: () => {
        if (target.tagName === "DETAILS") target.open = true;
        (target.querySelector("summary") || target).focus({preventScroll: true});
        target.scrollIntoView({block: "nearest"});
      }}, text || "查看引用");
    }

    const kinds = [...new Set([report.kind, report.decomposition_kind, report.metric_kind, ...variance.map(item => item.kind)])];
    const summary = report.summary_markdown ?? report.summary ?? report.conclusion;
    const findings = report.key_findings ?? report.findings ?? [];
    const boundaries = report.limitations ?? report.data_boundary;
    return el("section", {class: "attribution-report stack", "aria-label": "波动归因报告"},
      el("div", {class: "section-head"}, el("h3", {}, report.title || "波动归因报告"),
        el("div", {class: "actions"}, kinds.filter(kind => kindNames[kind]).map(kind => badge(kindNames[kind], "blue")))),
      period.baseline_notice ? el("p", {class: "notice blue"}, period.baseline_notice) : null,
      summary ? markdownView(show(summary)) : null,
      findings.length ? el("section", {class: "stack"},
        el("h4", {}, "核心发现"), el("ol", {class: "finding-list"}, findings.map((finding, index) =>
          el("li", {}, el("h4", {}, finding.title ?? finding.label ?? `发现 ${index + 1}`),
            el("p", {}, finding.rendered_conclusion ?? finding.conclusion ?? finding.text),
            finding.contribution_summary ? el("p", {class: "muted"}, show(finding.contribution_summary)) : null,
            el("div", {class: "actions"}, (finding.citations ?? finding.metrics_cited ?? []).map(citation)))))) : null,
      report.citations?.length ? el("div", {class: "actions"}, el("strong", {}, "报告引用"), report.citations.map(citation)) : null,
      funnelCard,
      varianceCards.length ? el("section", {class: "stack"}, el("h3", {}, "程序计算的变化拆解表"), varianceCards) : null,
      boundaries ? el("section", {class: "notice blue"}, el("h4", {}, "数据边界说明"),
        Array.isArray(boundaries) ? el("ul", {class: "trace-items"}, boundaries.map(note => el("li", {}, show(note)))) :
          el("p", {class: "answer-text"}, show(boundaries))) : null,
      evidenceCards.length ? el("section", {class: "stack"}, el("h3", {}, "SQL 证据核查"),
        el("div", {class: "evidence-list"}, evidenceCards)) : null);
  }

  const voteLabels = {up: "点赞", down: "点踩"};
  let sessions = [];
  let sessionId = null;
  let turns = [];
  let sessionBusy = false;
  let votes = new Map();

  function latestVotes(events) {
    const latest = new Map();
    for (const entry of events) {
      if (!latest.has(entry.trace_id)) latest.set(entry.trace_id, entry);
    }
    return latest;
  }

  function caliberView(card) {
    if (!card?.metrics?.length && !card?.sources?.length) return null;
    return fold("统计口径与数据来源", el("div", {class: "stack caliber-card"},
      card.metrics.map(metric => el("section", {class: "caliber-metric"},
        el("h4", {}, metric.name || metric.metric_id),
        pairs([["业务定义", metric.business_definition], ["计算备注", metric.calculation_notes],
          ["单位", metric.unit], ...(metric.domain ? [["业务域", metric.domain]] : [])]))),
      card.sources.length ? table(["引用物理表", "最新数据日期"], card.sources.map(source => [
        el("span", {}, source.business_name, source.business_name !== source.table ?
          el("code", {class: "caliber-source-id"}, source.table) : null), source.latest_data_date
      ]), "caliber-sources") : null,
      card.as_of ? el("p", {class: "muted"}, `观测日 ${card.as_of}`) : null));
  }

  function downloadBlob(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = el("a", {href: url, download: name, hidden: true});
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function downloadResult(data, format) {
    const title = Array.from((data.question || "").replace(/[\\/:*?"<>|\u0000-\u001f\ufffe\uffff]/g, " ").trim())
      .slice(0, 120).join("") || "查询结果";
    if (format === "csv") {
      const cell = value => {
        // 文本使用与服务端相同的公式保护，数值保持原样。
        const text = typeof value === "string" && /^[=+\-@]/.test(value.trimStart()) ? `'${value}` : String(value ?? "");
        return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
      };
      const csv = [data.columns, ...data.rows].map(row => row.map(cell).join(",")).join("\r\n");
      downloadBlob(new Blob(["\uFEFF", csv, "\r\n"], {type: "text/csv;charset=utf-8"}), `${title}.csv`);
      return;
    }
    const response = await request("/api/v3/export", {
      export_id: data.export_id, session_id: data.session_id, turn_id: data.turn_id, format, title
    });
    const disposition = response.headers.get("Content-Disposition") || "";
    const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
    downloadBlob(await response.blob(), encoded ? decodeURIComponent(encoded) : `查询结果.${format}`);
  }

  function resultView(data) {
    const spec = data.chart_spec;
    const warning = spec?.unverified_chart_warning;
    if (!data.columns?.length || !Array.isArray(data.rows)) {
      return warning ? el("p", {class: "notice warn", role: "status"}, warning) : null;
    }
    const chart = data.verification_badge === "已核实" && spec?.chart_type !== "table_only" ?
      window.ResultCharts.render(spec, data.columns, data.display_columns) : null;
    const grid = el("div", {hidden: Boolean(chart)}, trace.results(data) || empty("结果表暂无数据"));
    const chartPane = chart ? el("div", {}, chart) : null;
    const message = el("p", {class: "feedback", role: "status"});
    const chartButton = el("button", {type: "button", "aria-pressed": "true", onclick: () => toggle(true)}, "图表");
    const gridButton = el("button", {type: "button", "aria-pressed": "false", onclick: () => toggle(false)}, "表格");
    function toggle(showChart) {
      chartPane.hidden = !showChart;
      grid.hidden = showChart;
      chartButton.setAttribute("aria-pressed", showChart);
      gridButton.setAttribute("aria-pressed", !showChart);
    }
    const download = (format, label) => el("button", {type: "button", onclick: event => busy(event.currentTarget, async () => {
      feedback(message, "正在生成下载文件…");
      try {
        await downloadResult(data, format);
        feedback(message, "已开始下载", "success");
      } catch (error) {
        feedback(message, error.message, "error");
      }
    })}, label);
    return el("section", {class: "result-view stack", "aria-label": "结果数据"},
      warning ? el("p", {class: "notice warn", role: "status"}, warning) : null,
      el("div", {class: "result-toolbar"},
        el("div", {class: "actions"},
          chart ? el("div", {class: "result-switch", role: "group", "aria-label": "结果展示方式"}, chartButton, gridButton) :
            el("h4", {}, "结果表"),
          badge(`${data.truncated ? "已截断 · " : "共 "}${data.rows.length.toLocaleString("zh-CN")} 行`)),
        data.rows.length ? el("div", {class: "actions"}, download("csv", "导出 CSV"), download("xlsx", "导出 Excel")) : null),
      chartPane, grid, message);
  }

  function clarificationView(data) {
    if (data.status !== "clarified") return null;
    const groups = data.clarification?.ambiguities?.length ? data.clarification.ambiguities : data.checklist?.ambiguities || [];
    const sections = groups.some(group => group.candidates?.length) ? groups :
      [{candidates: data.clarification_options || data.clarification?.options || []}];
    const message = el("p", {class: "feedback", role: "status"});
    const options = sections.flatMap(group => {
      const choices = group.candidates?.map(item => {
        const supplied = item.clarification_choice || item;
        const choice = supplied.metric_id ? {metric_id: supplied.metric_id} :
          supplied.time_event || supplied.field ? {time_event: supplied.time_event || supplied.field} : null;
        if (!choice) return null;
        for (const key of ["conflict_group", "raw_text", "id"]) {
          const value = (key === "id" ? null : group[key]) ?? item.clarification_choice?.[key];
          if (value != null) choice[key] = value;
        }
        return el("button", {type: "button", class: "clarification-choice",
          "data-clarify-turn": data.turn_id, onclick: () => {
            if (!sessionId || turns.at(-1)?.turn_id !== data.turn_id) return;
            runQuery({session_id: sessionId, turn_id: data.turn_id, clarification_choice: choice},
              data.question, data.turn_id, message);
          }},
          el("strong", {}, item.label || supplied.label || choice.metric_id || choice.time_event),
          item.description || supplied.description ? el("span", {}, item.description || supplied.description) : null);
      }).filter(Boolean);
      return choices?.length ? [el("section", {class: "stack"},
        group.raw_text ? el("h4", {}, group.raw_text) : null,
        el("div", {class: "clarification-options"}, choices))] : [];
    });
    return options.length ? el("div", {class: "clarification stack"},
      el("h4", {}, "请选择统计口径或时间事件"), options, message,
      el("p", {class: "muted clarification-past", hidden: true}, "只有当前会话最后一轮可以点选续跑。")) : null;
  }

  function answerFeedback(data) {
    if (!data.trace_id) return null;
    const existing = votes.get(data.trace_id);
    const input = el("input", {placeholder: "补充一句（可选）", maxlength: 1000, "aria-label": "反馈备注",
      value: existing?.comment || ""});
    const message = el("p", {class: "feedback", role: "status"});
    const up = voteButton("up", "👍 有帮助");
    const down = voteButton("down", "👎 需改进");
    function display(vote) {
      up.setAttribute("aria-pressed", vote === "up");
      down.setAttribute("aria-pressed", vote === "down");
      feedback(message, vote ? `已反馈 · ${voteLabels[vote]}` : "", "success");
    }
    function voteButton(vote, title) {
      return el("button", {type: "button", onclick: async () => {
        up.disabled = down.disabled = input.disabled = true;
        feedback(message, "正在提交反馈…");
        try {
          const event = await api("/api/v3/feedback", {trace_id: data.trace_id, vote, comment: input.value.trim()});
          votes.set(data.trace_id, event);
          display(event.vote);
        } catch (error) {
          feedback(message, error.message, "error");
        } finally {
          up.disabled = down.disabled = input.disabled = false;
        }
      }}, title);
    }
    display(existing?.vote);
    return el("div", {class: "answer-feedback", role: "group", "aria-label": "评价本轮回答"},
      el("div", {class: "actions"}, up, down), input, message);
  }

  const sessionDateFormat = new Intl.DateTimeFormat("zh-CN", {dateStyle: "medium", timeStyle: "short"});
  const narrowWorkbench = matchMedia("(max-width: 800px)");

  function setSessionSidebar(expanded) {
    $("session-sidebar").hidden = !expanded;
    $("query-workbench").classList.toggle("session-collapsed", !expanded);
    $("session-toggle").setAttribute("aria-expanded", expanded);
    $("session-toggle").textContent = expanded ? "收起会话栏" : "展开会话栏";
  }

  function renderSessions() {
    const term = $("session-search").value.trim().toLocaleLowerCase("zh-CN");
    const matches = sessions.filter(item => item.title.toLocaleLowerCase("zh-CN").includes(term));
    const cards = matches.map(item => {
      const current = item.session_id === sessionId;
      const updatedAt = new Date(item.updated_at);
      const updated = Number.isFinite(updatedAt.getTime()) ? sessionDateFormat.format(updatedAt) : "更新时间未知";
      return el("li", {class: `session-item${current ? " is-selected" : ""}`},
        el("button", {type: "button", class: "session-select", "aria-current": current ? "true" : null,
          disabled: sessionBusy, title: item.title, onclick: () => {
            if (!current) sessionAction(() => restoreSession(item.session_id), "正在读取会话…", $("session-message"));
          }}, el("strong", {}, item.title), el("time", {datetime: item.updated_at}, updated)),
        el("button", {type: "button", class: "session-delete danger", "aria-label": `删除会话 ${item.title}`,
          title: "删除会话", disabled: sessionBusy, onclick: () => confirmSessionDeletion(item)}, "删除"));
    });
    $("session-list").replaceChildren(...(cards.length ? cards : [el("li", {class: "muted session-empty"},
      term ? "没有匹配的会话" : "暂无历史会话")]));
  }

  function renderAnswer(data, index) {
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
    const options = clarificationView(data);
    if (options && answer === data.clarification?.answer_text) answer = null;
    const references = data.verified_qa_references || [];
    const citations = (data.citations || []).map(item => badge(typeof item === "string" ? item :
      (item.title || item.doc_id || show(item))));
    return el("article", {class: "card stack query-turn", "data-turn-id": data.turn_id, tabindex: -1},
      el("div", {class: "section-head turn-head"},
        el("div", {}, el("span", {class: "muted"}, `第 ${index + 1} 轮 · 提问`), el("h3", {}, data.question)),
        badges),
      data.is_followup && data.rewritten_question ? fold(`已结合上文理解为：${data.rewritten_question}`,
        el("p", {class: "muted"}, "本轮按这句话理解并执行。")) : null,
      [data.previous_unverified_notice, data.rewrite_fallback_notice].filter(Boolean)
        .map(notice => el("p", {class: "notice warn", role: "status"}, notice)),
      fallback ? el("div", {class: "notice warn", role: "alert"},
        `答案未核实 · ${data.unverified_reason || "交付前核对未通过，请查看执行链路。"}`) : null,
      data.data_cutoff_notice ? el("p", {class: "notice blue"}, data.data_cutoff_notice) : null,
      conditions,
      answer ? el("p", {class: "answer-text"}, answer) : null,
      Array.isArray(data.advisory_hints) && data.advisory_hints.length
        ? el("div", {class: "notice warn", role: "status"}, el("ul", {},
          data.advisory_hints.map(hint => el("li", {}, typeof hint === "string" ? hint : hint.message))))
        : null,
      options,
      data.attribution_report ? attributionView(data.attribution_report) : null,
      resultView(data),
      caliberView(data.caliber_card),
      !data.caliber_card && data.metric_summary?.length ? fold("指标口径", el("div", {class: "stack"},
        data.metric_summary.map(item => el("section", {}, el("h4", {}, item.name),
          pairs([["定义", item.business_definition], ["单位", item.unit], ["计算说明", item.calculation_notes]]))))) : null,
      citations.length ? el("div", {class: "actions"}, el("strong", {}, "出处"), citations) : null,
      references.length ? fold(`参考了 ${references.length} 条已验证历史问答`,
        el("ul", {class: "trace-items"}, references.map(item => el("li", {}, item.question)))) : null,
      data.trace_id ? el("div", {class: "actions"}, el("button", {type: "button",
        onclick: () => openExecutionFlow(data.trace_id, data.flow_trace ? data : null)}, "查看链路图")) : null,
      answerFeedback(data));
  }

  function syncSessionControls() {
    renderSessions();
    $("session-new").disabled = sessionBusy;
    $("session-clear").disabled = sessionBusy || !sessions.length;
    $("query-form").querySelector("[type=submit]").disabled = sessionBusy;
    $("query-result").setAttribute("aria-busy", sessionBusy);
    for (const button of $("query-result").querySelectorAll("[data-clarify-turn]")) {
      const current = Boolean(sessionId && button.dataset.clarifyTurn === turns.at(-1)?.turn_id);
      button.disabled = sessionBusy || !current;
      button.closest(".clarification").querySelector(".clarification-past").hidden = current;
    }
  }

  async function sessionAction(action, progress, message = $("query-message")) {
    if (sessionBusy) return;
    sessionBusy = true;
    syncSessionControls();
    feedback(message, progress);
    try {
      await action();
      feedback(message);
    } catch (error) {
      feedback(message, error.message, "error");
    } finally {
      sessionBusy = false;
      syncSessionControls();
    }
  }

  function resetConversation() {
    sessionId = null;
    turns = [];
    $("query-result").replaceChildren();
    $("question").value = "";
    $("query-examples").closest("details").open = true;
    feedback($("query-message"));
    feedback($("session-message"));
    syncSessionControls();
  }

  async function restoreSession(id) {
    const record = await api(`/api/v3/sessions/${encodeURIComponent(id)}`);
    if (record.turns.some(turn => turn.answer?.trace_id)) {
      try {
        const data = await api("/api/v3/feedback");
        for (const [traceId, entry] of latestVotes(data.feedback)) votes.set(traceId, entry);
      } catch {
        // 反馈接口暂不可用时仍可查看会话。
      }
    }
    sessionId = record.session_id;
    turns = record.turns.map(turn => ({
      answer_text: turn.result_summary?.summary, ...turn, ...turn.answer, session_id: record.session_id,
      is_followup: turn.answer?.is_followup ?? Boolean(turn.rewritten_question && turn.rewritten_question !== turn.question)
    }));
    $("query-result").replaceChildren(...turns.map(renderAnswer));
    $("question").value = "";
    const last = turns.at(-1);
    if (last?.as_of) $("query-day").value = last.as_of;
    $("query-examples").closest("details").open = !turns.length;
  }

  function runQuery(payload, question, resumedId = null, message) {
    const progress = resumedId ? "正在采用所选口径重新查询…" : "正在执行问数并核对结果…";
    return sessionAction(async () => {
      const examples = $("query-examples").closest("details");
      const wasOpen = examples.open;
      examples.open = false;
      const data = await api("/api/v3/query", {...payload, scope: "all"}).catch(error => {
        if (!turns.length) examples.open = wasOpen;
        throw error;
      });
      sessionId = data.session_id;
      const session = sessions.find(item => item.session_id === sessionId) || {
        session_id: sessionId, title: Array.from(question.trim()).slice(0, 60).join("") || "新对话"
      };
      sessions = [{...session, updated_at: new Date().toISOString()},
        ...sessions.filter(item => item.session_id !== sessionId)].slice(0, 200);
      const index = resumedId ? turns.findIndex(turn => turn.turn_id === data.turn_id) : turns.length;
      const turn = {...data, question};
      const outlet = $("query-result");
      if (index < 0) {
        await restoreSession(sessionId);
        return;
      }
      const rendered = renderAnswer(turn, index);
      turns[index] = turn;
      if (resumedId) outlet.children[index].replaceWith(rendered);
      else {
        outlet.append(rendered);
        if ($("question").value.trim() === question) $("question").value = "";
      }
      if (!$("panel-query").hidden) {
        if (resumedId) rendered.focus({preventScroll: true});
        rendered.scrollIntoView({block: "start"});
      }
    }, progress, message);
  }

  $("query-form").addEventListener("submit", event => {
    event.preventDefault();
    const question = $("question").value.trim();
    if (!question) {
      feedback($("query-message"), "请输入要查询的问题", "error");
      $("question").focus();
      return;
    }
    runQuery({question, as_of: $("query-day").value,
      thinking_mode: $("query-thinking").value || null, ...(sessionId ? {session_id: sessionId} : {})}, question);
  });
  $("session-new").addEventListener("click", () => {
    resetConversation();
    $("question").focus();
  });
  setSessionSidebar(!narrowWorkbench.matches);
  narrowWorkbench.addEventListener("change", event => setSessionSidebar(!event.matches));
  $("session-toggle").addEventListener("click", () => setSessionSidebar($("session-sidebar").hidden));
  $("session-search").addEventListener("input", renderSessions);
  $("session-clear").addEventListener("click", () => confirmSessionDeletion());

  function confirmSessionDeletion(item) {
    const title = item ? "删除会话" : "清空全部会话";
    const action = item ? "删除" : "清空";
    const message = el("p", {class: "feedback", role: "status"});
    const cancel = el("button", {type: "button", onclick: () => dialog.close()}, "取消");
    const confirm = el("button", {type: "button", class: "danger", onclick: async () => {
      confirm.disabled = true;
      let deleted = false;
      await sessionAction(async () => {
        const path = item ? `/api/v3/sessions/${encodeURIComponent(item.session_id)}` : "/api/v3/sessions";
        await api(path, undefined, "DELETE");
        sessions = item ? sessions.filter(other => other.session_id !== item.session_id) : [];
        if (!item || sessionId === item.session_id) resetConversation();
        deleted = true;
      }, `正在${action}会话…`, message);
      confirm.disabled = false;
      if (deleted && message.isConnected && dialog.open) {
        dialog.close();
        $("session-new").focus();
      }
    }}, `确认${action}`);
    const dialog = showDialog(title, el("div", {class: "stack"},
      el("p", {}, item ? `确定删除会话“${item.title}”及其中的问答记录？` : "确定清空全部会话及其中的问答记录？"),
      message), [cancel, confirm]);
  }

  function percent(value) {
    return Number.isFinite(value) ? `${(value * 100).toFixed(2)}%` : "—";
  }

  function metricValue(key, value, runs) {
    if (key === "consistent_numeric_rate" && runs < 3) return "待满三轮";
    return key.endsWith("_ms") ? ms(value) : percent(value);
  }

  function metricTiles(summary, timing = summary, extra = []) {
    return el("div", {class: "metric-grid"}, [...extra.map(([label, value]) =>
      el("div", {class: "metric-tile"}, el("span", {class: "muted"}, label), el("strong", {}, value))),
      ...measures.map(([key, label]) =>
      el("div", {class: "metric-tile"}, el("span", {class: "muted"}, label),
        el("strong", {}, metricValue(key, key.endsWith("_ms") ? timing[key] : summary[key], timing.runs))))]);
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
    if (!rows.length) return empty("暂无明细");
    const blindJobId = blind ? blindState.job_id : null;
    return el("div", {class: "eval-detail-list stack"}, rows.map(row => {
      const score = blind ? row.score || {} : row;
      const result = blind ? row.result || {} : row;
      const title = blind && row.turn_index != null ?
        `第 ${row.run} 次评测 · ${row.group_id} 组第 ${row.turn_index} 轮 · ${score.process_compliant ? "通过" : "未通过"}` :
        detailTitle(blind ? row.question?.id : row.question_id, row.run, score);
      const steps = result.flow_trace?.steps;
      const hasFlow = Array.isArray(steps) && steps.length > 0;
      const item = el("details", {class: "eval-detail-body"}, el("summary", {}, "查看问答与评分明细"));
      item.addEventListener("toggle", () => {
        if (!item.open || item.childElementCount > 1) return;
        const reason = (blind && blindState.error_labels?.[score.blind_failure_code]) ||
          score.business_failure_reason || score.failure_reason || score.numeric_failure_reason;
        const diagnostics = score.stage_diagnostics;
        const referenceSQL = row.question?.ground_truth_sql || row.question?.expected_sql;
        item.append(el("div", {class: "stack"},
          el("p", {}, blind ? row.question?.question : row.question),
          blind && referenceSQL ? fold("参考 SQL", codeBlock(referenceSQL)) : null,
          reason ? el("p", {class: "notice warn"}, reason) : null,
          diagnostics ? pairs([["表召回率", percent(diagnostics.table_recall)],
            ["字段召回率", percent(diagnostics.field_recall)], ["数值命中率", percent(diagnostics.value_hit_rate)]]) : null,
          result.answer_text ? el("p", {class: "answer-text"}, result.answer_text) : null,
          trace.render(result)));
      });
      return el("article", {class: "card eval-detail-card"},
        el("div", {class: "section-head"}, el("h4", {}, title),
          hasFlow ? el("button", {class: "primary", type: "button", onclick: () =>
            openExecutionFlow(result.trace_id, result, blindJobId)}, "查看链路图") : null), item);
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
    const isNote = item.format === "markdown";
    const source = isNote ? reports.find(report => report.id === item.id.replace(/\.md$/, ".json")) || item : item;
    const scopeLabel = source.scope === "all" ? "全量目录" :
      source.phase != null ? `历史归档 · 阶段 ${source.phase}` : "";
    const thinking = source.thinking_mode === "enabled" ? "思考开启" :
      source.thinking_mode === "disabled" ? "思考关闭" : "";
    return [scopeLabel, source.model, thinking, source.date || source.id,
      isNote ? "报告纪要" : "逐题结果"].filter(Boolean).join(" · ");
  }

  function renderReport() {
    const selected = reports.find(item => item.id === $("reports-select").value);
    const panel = $("reports-detail");
    if (!selected) { panel.replaceChildren(empty("暂无可查看的公开报告")); return; }
    if (selected.format === "markdown") {
      panel.replaceChildren(markdownView(selected.markdown));
    } else {
      const summary = selected.summary;
      panel.replaceChildren(
        metricTiles(selected.sql_metrics || summary, summary,
          selected.phase === 0 ? [["工具格式正确率", percent(summary.tool_format_success_rate)]] : []),
        el("section", {class: "stack"}, el("h4", {}, "分类得分"),
          categories(selected.by_category, summary.runs)),
        el("section", {class: "stack"}, el("h4", {}, "逐题明细"), detailList(selected.records)));
    }
  }

  function overviewReport(report) {
    const summary = report?.summary || {};
    const metrics = report?.sql_metrics || summary;
    const keys = ["numeric_accuracy", "process_compliance_rate", "consistent_numeric_rate",
      "verified_wrong_number_rate", "false_block_rate", "p90_latency_ms"];
    $("eval-overview-kpis").replaceChildren(...keys.map(key => {
      const value = metrics[key] ?? summary[key];
      return el("div", {class: "overview-tile"},
        el("span", {}, measures.find(([measure]) => measure === key)[1]),
        el("strong", {}, metricValue(key, value, metrics.runs ?? summary.runs)));
    }));
    const date = report?.date || (Number.isFinite(report?.updated_at) ?
      new Date(report.updated_at * 1000).toLocaleDateString("zh-CN") : "");
    $("eval-overview-meta").replaceChildren(...(report ? [
      el("span", {class: "muted"}, date ? `报告日期 ${date}` : "未记录报告日期"),
      badge(`目录版本 ${show(report.catalog_revision)}`, "blue"),
      report.scope !== "all" ? badge("历史报告", "neutral") : null
    ].filter(Boolean) : [badge("暂无公开报告", "neutral")]));
  }

  async function loadReports() {
    const current = ++reportsRequest;
    try {
      const result = await api("/api/v3/eval-reports");
      if (current !== reportsRequest) return;
      const select = $("reports-select");
      const saved = select.value;
      reports = result.reports;
      // 接口按更新时间倒序返回。先找全量报告，再兼容历史报告。
      const json = reports.filter(report => report.format === "json");
      const latest = json.find(report => report.phase !== 0 && report.scope === "all")
        || json.find(report => report.phase !== 0) || json[0];
      overviewReport(latest);
      select.replaceChildren(...reports.map(item => el("option", {value: item.id}, reportLabel(item))));
      if (!reports.length) select.append(el("option", {value: ""}, "暂无公开报告"));
      select.disabled = !reports.length;
      select.value = reports.some(item => item.id === saved) ? saved : latest?.id || reports[0]?.id || "";
      renderReport();
    } catch (error) {
      if (current !== reportsRequest) return;
      $("eval-overview-meta").replaceChildren(el("p", {class: "feedback error", role: "status"}, error.message));
      if (!reports.length) $("reports-detail").replaceChildren(empty("公开报告读取失败，请刷新重试。"));
    }
  }

  overviewReport();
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

  function blindSummary(state) {
    const summary = state.summary;
    const extra = [["题目总数", summary.total_questions], ["已评测次数", summary.total_attempts]];
    if (state.benchmark_mode === "multi_turn") {
      extra.push(["通过组数", `${summary.groups_passed} / ${summary.total_groups}`],
        ["组通过率", percent(summary.group_pass_rate)],
        ["通过轮次", `${summary.turns_passed} / ${summary.total_turns}`],
        ["轮次通过率", percent(summary.turn_accuracy)]);
    }
    const errors = [["全量", summary], ...Object.entries(summary.by_category || {})]
      .flatMap(([category, metrics]) => Object.entries(metrics.error_distribution || {})
        .map(([code, count]) => [categoryNames[category] || category, state.error_labels?.[code] || "其他错误", count]));
    return [metricTiles(summary, summary, extra), el("section", {class: "stack"},
      el("h4", {}, "脱敏错因分布"),
      errors.length ? table(["分类", "错因", "次数"], errors) : empty("暂无错因记录"))];
  }

  function displayBlind(state) {
    clearTimeout(blindTimer);
    if (blindState.job_id !== state.job_id) {
      $("blind-detail-list").replaceChildren();
      const dialog = $("workbench-dialog");
      if (dialog.dataset.blindJobId) dialog.close();
    }
    blindState = state;
    const active = ["running", "cancelling"].includes(state.status);
    const count = state.completed_attempts || 0;
    const total = state.total_attempts || 0;
    const multi = state.benchmark_mode === "multi_turn";
    const mode = state.job_id ? (multi ? "多轮 · " : "单轮 · ") : "";
    $("blind-state").replaceChildren(mode + (state.status_label || "暂无任务"));
    $("blind-state").className = `badge ${active ? "blue" : state.status === "failed" ? "bad" : "neutral"}`;
    $("blind-progress").max = Math.max(1, total);
    $("blind-progress").value = count;
    $("blind-count").textContent = multi ?
      `${count} / ${total} 轮${active ? ` · ${state.completed_groups} / ${state.total_groups} 组` : ""}` :
      `${count} / ${total}`;
    $("blind-form").querySelector("button").disabled = active;
    $("blind-cancel").disabled = state.status !== "running";
    $("blind-clear").disabled = active || !state.job_id;
    $("blind-details").textContent = multi ? "查看逐轮明细" : "查看逐题明细";
    $("blind-details").disabled = count === 0 || state.status === "imported";
    $("blind-export").hidden = $("blind-export-json").hidden = !state.summary;
    $("blind-summary").replaceChildren(...(state.summary ? blindSummary(state) : []));
    if (state.error) feedback($("blind-message"), state.error, "error");
    if (active) blindTimer = setTimeout(pollBlind, 900);
  }

  async function pollBlind() {
    const request = ++blindRequest;
    try {
      const state = await api("/api/v3/blind-eval/status");
      if (request === blindRequest) {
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
        await blindAction("start", {benchmark, scope: "all",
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
  }).finally(() => {
    $("blind-details").disabled = !(blindState.completed_attempts > 0) || blindState.status === "imported";
  }));

  $("distractor-form").addEventListener("submit", event => {
    event.preventDefault();
    busy(event.submitter || $("distractor-form").querySelector('button[type="submit"]'), async () => {
      const target = $("distractor-result");
      target.replaceChildren(empty("正在比较干扰前后的选表召回率…"));
      try {
        const catalog = await upload("distractor-file");
        const data = await api("/api/v3/distractor-eval", {tables: catalog?.tables, relations: catalog?.relations,
          metrics: catalog?.metrics, scope: "all"});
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
    const rerun_baseline = $("distractor-rerun-baseline").checked;
    distractorAction("start", async () => {
      const catalog = await upload("distractor-file");
      return {tables: catalog?.tables, relations: catalog?.relations, metrics: catalog?.metrics, scope: "all", rerun_baseline};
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
      row.messages ? fold("完整提示词", codeBlock(row.messages), true) :
        empty("该记录仅包含调用摘要，提示词与回复详情不可用。"),
      row.reply != null ? fold("模型回复", codeBlock(row.reply), true) : null,
      responses.length ? fold("提示词中的工具响应", codeBlock(responses)) : null,
      row.tool_arguments?.length ? fold("工具调用与参数", codeBlock(row.tool_arguments)) :
        row.tool_calls?.length ? fold("工具调用摘要", codeBlock(row.tool_calls)) : null));
  }

  async function openExecutionFlow(traceId, answer = null, blindJobId = null) {
    const outlet = el("div", {class: "stack"}, empty("正在读取历史执行链路…"));
    const dialog = showDialog("执行链路图", outlet, [], "flow-dialog");
    if (blindJobId) dialog.dataset.blindJobId = blindJobId;
    try {
      const record = answer || await api(`/api/v3/flow-traces/${encodeURIComponent(traceId)}`);
      if (!dialog.open || !outlet.isConnected) return;
      if (!Array.isArray(record.flow_trace?.steps)) throw new Error("该历史记录没有执行步骤");
      window.ExecutionFlow.mount(outlet, api, {...record, trace_id: traceId ?? record.trace_id, legacy: record});
    } catch (error) {
      if (dialog.open && outlet.isConnected) outlet.replaceChildren(el("p", {class: "notice bad"}, error.message));
    }
  }

  const reviewLabels = {approved: "已通过", needs_recheck: "待复核", rejected: "不通过"};
  const reviewTones = {approved: "good", needs_recheck: "warn", rejected: "bad"};
  const reviewing = new Set();
  let flowHistoryRequest = 0;
  let reviewChanges = 0;
  let reviewHistory = [];
  let flowHistory = [];
  let flowVotes = new Map();

  function renderVerifiedQA() {
    const status = $("verified-qa-status").value;
    const rows = status ? reviewHistory.filter(row => row.review_status === status) : reviewHistory;
    $("verified-qa-list").replaceChildren(rows.length ? table(["问句", "审核状态", "目录版本", "引用表", "操作"],
      rows.map(row => [row.question, badge(reviewLabels[row.review_status] || "未记录", reviewTones[row.review_status]),
        row.catalog_revision, row.used_tables.join("、") || "—",
        el("button", {type: "button", class: "danger", onclick: () => removeVerifiedQA(row)}, "移除")]), "audit-qa-table") :
      empty("没有符合条件的问答"));
  }

  function removeVerifiedQA(row) {
    const message = el("p", {class: "feedback", role: "status"});
    const confirm = el("button", {type: "button", class: "danger", onclick: () => busy(confirm, async () => {
      try {
        await api(`/api/v3/verified-qa/${encodeURIComponent(row.qa_id)}`, undefined, "DELETE");
        reviewChanges++;
        reviewHistory = reviewHistory.filter(item => item.qa_id !== row.qa_id);
        renderVerifiedQA();
        renderAuditFlows();
        dialog.close();
        feedback($("verified-qa-message"), "已移除该条问答", "success");
      } catch (error) {
        feedback(message, error.message, "error");
      }
    })}, "确认移除");
    const dialog = showDialog("移除已验证问答",
      el("div", {class: "stack"}, el("p", {}, row.question), message), [confirm]);
  }

  function renderAuditFlows() {
    const filter = $("audit-vote").value;
    const rows = filter ? flowHistory.filter(row => flowVotes.get(row.trace_id)?.vote === filter) : flowHistory;
    const reviews = new Map(reviewHistory.map(item => [item.trace_id, item]));
    const timeFormat = new Intl.DateTimeFormat("zh-CN", {dateStyle: "short", timeStyle: "short"});
    const list = el("div", {class: "audit-review-list", role: "list", "aria-label": "日常问数记录", tabindex: 0});
    for (const row of rows) {
      const id = row.trace_id;
      const vote = flowVotes.get(id);
      const review = reviews.get(id);
      const canApprove = row.verification_badge === "已核实" && row.status === "answered";
      const time = new Date(row.created_at);
      const status = el("p", {class: "feedback", role: "status"});
      const approve = reviewButton("approved", "通过入库");
      const reject = reviewButton("rejected", "不通过");
      function reviewButton(reviewStatus, label) {
        return el("button", {type: "button",
          disabled: reviewing.has(id) || (reviewStatus === "approved" && !canApprove),
          "aria-pressed": String(review?.review_status === reviewStatus),
          onclick: async () => {
            if (reviewing.has(id)) return;
            reviewing.add(id);
            approve.disabled = reject.disabled = true;
            feedback(status, "正在保存审核结果…");
            try {
              const saved = await api(`/api/v3/audit/${encodeURIComponent(id)}/review`, {review_status: reviewStatus});
              reviewChanges++;
              reviewHistory = [saved, ...reviewHistory.filter(item => item.trace_id !== id)];
              renderVerifiedQA();
              feedback(status, saved.review_status === "approved" ? "已通过并加入问答库" : "已标记为不通过", "success");
            } catch (error) {
              feedback(status, error.message, "error");
            } finally {
              reviewing.delete(id);
              approve.disabled = !canApprove;
              reject.disabled = false;
              const current = reviewHistory.find(item => item.trace_id === id);
              approve.setAttribute("aria-pressed", current?.review_status === "approved");
              reject.setAttribute("aria-pressed", current?.review_status === "rejected");
              reviewBadge.replaceChildren();
              if (current) reviewBadge.append(badge(reviewLabels[current.review_status], reviewTones[current.review_status]));
              if (!status.isConnected) renderAuditFlows();
            }
          }}, label);
      }
      const reviewBadge = el("span", {}, review ? badge(reviewLabels[review.review_status], reviewTones[review.review_status]) : null);
      list.append(el("article", {class: "audit-review-row", role: "listitem"},
        el("div", {class: "audit-review-question"},
          el("h4", {}, row.question || "问句未记录"),
          el("div", {class: "actions"}, trace.outcome(row),
            vote ? badge(voteLabels[vote.vote], vote.vote === "up" ? "good" : "warn") : badge("暂无反馈"),
            reviewBadge,
            row.created_at && Number.isFinite(time.getTime()) ? el("time", {class: "muted", datetime: row.created_at},
              timeFormat.format(time)) : null),
          vote?.comment ? el("p", {class: "muted"}, vote.comment) : null),
        el("div", {class: "audit-review-actions"},
          el("div", {class: "actions"},
            el("button", {type: "button", onclick: () => openExecutionFlow(id)}, "查看链路图"), approve, reject),
          !canApprove ? el("p", {class: "muted"}, "仅已核实且正常回答的记录可入库。") : null,
          status)));
    }
    $("audit-flows").replaceChildren(rows.length ? list : empty("没有符合条件的问数记录"));
  }

  async function loadAuditFlows() {
    const current = ++flowHistoryRequest;
    const reviewVersion = reviewChanges;
    if (!flowHistory.length) $("audit-flows").replaceChildren(empty("正在读取审核记录…"));
    const results = await Promise.allSettled([
      api("/api/v3/flow-traces?limit=200"), api("/api/v3/feedback"), api("/api/v3/verified-qa")
    ]);
    if (current !== flowHistoryRequest) return;
    const [history, events, verified] = results;
    if (reviewVersion === reviewChanges) {
      if (verified.status === "fulfilled") {
        reviewHistory = verified.value.verified_qa;
        renderVerifiedQA();
        feedback($("verified-qa-message"));
      } else {
        $("verified-qa-list").replaceChildren();
        feedback($("verified-qa-message"), verified.reason.message, "error");
      }
    }
    if (history.status === "fulfilled" && events.status === "fulfilled") {
      flowHistory = history.value.traces;
      flowVotes = latestVotes(events.value.feedback);
      renderAuditFlows();
    } else {
      $("audit-flows").replaceChildren(empty((history.reason || events.reason).message));
    }
  }

  $("audit-vote").addEventListener("change", renderAuditFlows);
  $("audit-refresh").addEventListener("click", event => busy(event.currentTarget, loadAuditFlows));
  $("verified-qa-status").addEventListener("change", renderVerifiedQA);

  async function loadAudit() {
    const current = ++auditRequest;
    loadAuditFlows();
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
        row.tool_calls?.length || 0, el("div", {class: "actions"},
          el("button", {type: "button", onclick: () => auditDetail(row)}, "查看调用"),
          row.trace_id ? el("button", {type: "button", onclick: () => openExecutionFlow(row.trace_id)}, "查看链路图") : null)
      ])));
    } catch (error) {
      if (current === auditRequest) $("audit-logs").replaceChildren(empty(error.message));
    }
  }

  $("audit-form").addEventListener("submit", event => { event.preventDefault(); loadAudit(); });
  const governance = window.MetadataEditor.mount($("metadata-root"), {api, busy, showDialog});

  function bindTabs(tablist, entries = []) {
    const tabs = Array.from(tablist.querySelectorAll("[role=tab]"));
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
        const last = tabs.length - 1;
        const target = {ArrowLeft: (index + last) % tabs.length,
          ArrowRight: (index + 1) % tabs.length, Home: 0, End: last}[event.key];
        if (target === undefined) return;
        event.preventDefault();
        selectTab(target, true);
      });
    });
  }

  bindTabs(document.querySelector(".masthead .tabs"),
    [null, () => { loadReports(); pollBlind(); pollDistractor(); }, () => governance.open(), loadAudit]);
  bindTabs($("eval-tabs"));
  modelTask($("model-status"), "", async () => displayModel(await api("/api/model-status")))
    .finally(() => {
      if (!modelStatus.profiles?.length) {
        modelQuickSelect.replaceChildren(el("option", {value: ""}, "模型方案读取失败"));
      }
    });
  loadExamples();
  const overview = el("div");
  $("query-flow").append(fold("查看执行链路总览", overview));
  window.ExecutionFlow.mount(overview, api);
  sessionAction(async () => {
    const data = await api("/api/v3/sessions?summary=1");
    sessions = data.sessions;
    if (sessions.length) await restoreSession(sessions[0].session_id);
  }, "正在读取最近会话…", $("session-message"));
})();
