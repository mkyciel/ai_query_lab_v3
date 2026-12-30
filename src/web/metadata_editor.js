"use strict";

window.MetadataEditor = (() => {
  const {el, show, badge, empty, table, fold, pairs} = window.WorkbenchUI;
  const prefix = "/api/v3/metadata";
  const menuGroups = [
    ["数据与指标资产", [["models", "数据模型"], ["metrics", "指标管理"], ["enum_dicts", "枚举字典"]]],
    ["AI 问数配置", [["knowledge", "业务知识库"], ["security", "安全与拒答"]]],
    ["系统与版本", [["settings", "基础设置"], ["revisions", "版本与回滚"]]]
  ];
  const menus = menuGroups.flatMap(([, items]) => items);
  const array = value => Array.isArray(value) ? value : [];
  const normalize = value => String(value ?? "").normalize("NFKC").trim().toLocaleLowerCase("zh-CN");
  const roles = {measure: "度量", dimension: "维度", time: "时间", history_attr: "历史属性", primary_key: "主键"};
  const fieldStatuses = {active: "正常", sensitive: "敏感禁查", deprecated: "已废弃", hidden: "内部隐藏"};
  const relationKinds = {foreign_key_1n: "外键关联", temporal_scd2: "拉链关联", dws_aggregation: "汇总血缘"};
  const grainOptions = {"": "未设置", date: "日期（YYYY-MM-DD）",
    timestamp: "时间戳（YYYY-MM-DD HH:MM:SS）", month: "月份（YYYY-MM）"};
  const cleaningModes = {enum_case_map: "标准码映射", expression: "自定义 SQL 表达式"};
  const isBusinessTime = field => (field.semantic_role === "time" || field.time_grain) && !field.is_technical_time;
  const validitySchema = [
    ["valid_from", "生效字段", "nullable"], ["valid_to", "失效字段", "nullable"],
    ["from_inclusive", "生效日当天计入", "boolean"], ["to_inclusive", "失效日当天计入", "boolean"],
    ["open_end_null", "失效字段为空表示长期有效", "boolean"]
  ];
  const metricSchema = [
    ["metric_id", "指标编号", "required"], ["name", "指标名称", "required"],
    ["aliases", "常用别名", "list"], ["domain", "指标分类"], ["unit", "单位"],
    ["business_definition", "业务定义", "long"], ["calculation_notes", "计算备注", "long"],
    ["default_time_field", "默认时间字段", "nullable"],
    ["as_of_mode", "观测日方式", {current_only: "当前口径", point_in_time: "历史时点"}],
    ["metric_type", "指标类型", {atomic: "原子指标", composite: "复合指标"}],
    ["source_table", "取数源表", "nullable"],
    ["aggregation", "聚合方式", {SUM: "求和（SUM）", COUNT: "计数（COUNT）",
      COUNT_DISTINCT: "去重计数（COUNT_DISTINCT）", AVG: "平均（AVG）",
      MIN: "最小值（MIN）", MAX: "最大值（MAX）"}],
    ["measure_expr", "度量字段或 SQL 表达式", "nullable"],
    ["base_where", "固定过滤条件（每行一条 SQL 布尔表达式）", "lines"],
    ["compose_mode", "复合方式", {ratio: "分子除以分母", formula: "多指标公式", custom_sql: "自定义只读 SQL"}],
    ["numerator_id", "分子指标", "nullable"], ["denominator_id", "分母指标", "nullable"],
    ["formula", "多指标公式", "long"], ["custom_sql", "自定义只读 SQL", "sql"],
    ["depends_on", "依赖指标", "list"]
  ];
  const fieldKey = (tableName, column) => `${tableName}.${column}`;

  function action(label, onclick, className = "") {
    return el("button", {type: "button", onclick, class: className}, label);
  }

  function select(values, current, emptyLabel) {
    const input = el("select", {});
    if (emptyLabel) input.append(el("option", {value: ""}, emptyLabel));
    for (const [value, label] of Object.entries(values)) input.append(el("option", {value}, label || value));
    if (current != null && current !== "" && !Array.from(input.options).some(option => option.value === String(current))) {
      input.append(el("option", {value: current}, current));
    }
    if (current != null && (current !== "" || Array.from(input.options).some(option => option.value === ""))) input.value = current;
    return input;
  }

  function control(spec, value, disabled = false, options = null) {
    const [key, label, type] = spec;
    const required = type === "required" || type === "required_sql" || type === "required_long";
    const attrs = {"aria-label": label, disabled, required};
    let input;
    if (options || type && typeof type === "object") {
      input = select(options || type, value ?? "", options ? "请选择" : null);
      input.disabled = disabled;
      input.required = attrs.required;
      input.setAttribute("aria-label", label);
    } else if (type === "boolean") {
      input = el("input", {...attrs, type: "checkbox"});
      input.checked = value === true;
    } else if (["json", "long", "sql", "list", "lines", "required_sql", "required_long"].includes(type)) {
      input = el("textarea", {...attrs, rows: ["list", "long", "required_long"].includes(type) ? 2 : 4,
        placeholder: type === "list" ? "每行一项" : null});
      input.value = value == null ? "" : type === "json" ? JSON.stringify(value, null, 2) :
        ["list", "lines"].includes(type) && Array.isArray(value) ? value.join("\n") : value;
    } else {
      input = el("input", {...attrs, type: type === "date" ? "date" : "text"});
      input.value = Array.isArray(value) ? value.join("、") : value ?? "";
    }
    const initial = input.value;

    function read() {
      const text = input.value.trim();
      if (type === "boolean") return input.checked;
      if (type === "list" && Array.isArray(value) && input.value === initial) return [...value];
      if (type === "list" || type === "lines") return text.split("\n").map(item => item.trim()).filter(Boolean);
      if (type === "json") {
        if (!text) return null;
        try { return JSON.parse(text); }
        catch { throw new Error(`${label}须为有效的 JSON`); }
      }
      if (required && !text) throw new Error(`请填写${label}`);
      if (type === "optional") return text || undefined;
      if (type === "nullable" || type === "sql" || type && typeof type === "object") return text || null;
      return text;
    }

    return {key, label, input, read};
  }

  function controls(schema, data, locked = [], choices = {}) {
    const items = schema.map(spec => control(spec, data[spec[0]], locked.includes(spec[0]), choices[spec[0]]));
    const grid = el("div", {class: "form-grid"}, items.map(({label, input}) =>
      el("label", {class: input.tagName === "TEXTAREA" ? "wide" : null}, label, input)));
    const before = items.map(item => item.input.type === "checkbox" ? item.input.checked : item.input.value);
    return {grid, items, read(changesOnly = false) {
      const entries = items.flatMap((item, index) => {
        if (item.input.disabled) return [];
        const current = item.input.type === "checkbox" ? item.input.checked : item.input.value;
        if (changesOnly && current === before[index]) return [];
        return [[item.key, item.read()]];
      });
      return Object.fromEntries(entries);
    }};
  }

  function mount(root, {api, busy, showDialog}) {
    const kpis = document.getElementById("metadata-kpis");
    const tools = document.getElementById("metadata-tools");
    const navigation = el("nav", {class: "card metadata-nav", "aria-label": "元数据分类"});
    const pane = el("section", {class: "card stack metadata-editor-pane", "aria-label": "目录管理"});
    root.append(navigation, pane);
    let snapshot;
    let menu = "models";
    let modelView = "list";
    let knowledgeTab = "handbook";
    let reviewing = false;
    let tableName = "";
    let enumId = "";
    let loadSequence = 0;
    let metricSearch = "";
    let metricDomainFilter = "";
    let metricTypeFilter = "";
    let tableSearch = "";
    let tableDomain = "";
    let tableFieldSearch = "";
    let tableFieldRole = "";
    let enumSearch = "";
    let relationSearch = "";
    let relationKind = "";
    let graphDomain = "";
    let graphSelection = "";
    let graphZoom = 1;
    const fieldDrafts = new Map();
    const notices = el("p", {class: "feedback", role: "status"});

    function message(text, tone = "") {
      notices.textContent = text;
      notices.className = `feedback ${tone}`;
    }

    async function load() {
      const sequence = ++loadSequence;
      try {
        const result = await api(`${prefix}/snapshot?scope=all`);
        if (sequence !== loadSequence) return;
        snapshot = result;
        renderOverview();
        render();
      } catch (error) {
        if (sequence === loadSequence) message(error.message, "error");
      }
    }

    function renderOverview() {
      const stats = snapshot?.catalog_stats;
      const items = [
        ["数据表", stats?.tables], ["字段总数", stats?.fields], ["枚举字典", stats?.enum_dicts],
        ["关联与血缘", stats?.relations], ["指标数", stats?.metrics], ["待审字段", stats?.pending_review_fields]
      ];
      kpis.replaceChildren(...items.map(([label, value], index) => {
        const content = [el("span", {}, label), el("strong", {}, show(value))];
        return index === items.length - 1 ? el("button", {type: "button", class: "overview-tile overview-link",
          disabled: !snapshot, onclick: () => {
            modelView = "list";
            reviewing = true;
            goTo("models");
            pane.firstElementChild.focus({preventScroll: true});
            pane.scrollIntoView({block: "start"});
          }}, content) : el("div", {class: "overview-tile"}, content);
      }));
    }

    function task(button, fn, outlet = message) {
      return busy(button, async () => {
        outlet("处理中…");
        try { await fn(); }
        catch (error) { outlet(error.message, "error"); }
      });
    }

    async function save(path, payload, onSaved = null) {
      const result = await api(`${prefix}/${path}`, payload);
      if (result.ok === false) throw new Error(result.error || "保存未完成");
      onSaved?.(result);
      await load();
      message(`${result.summary || "目录已更新"} · 版本 ${result.revision_id || snapshot?.revision_id || "已更新"}`, "success");
      return result;
    }

    function impactType(type, id) {
      if (!id) throw new Error("请先选择要分析的对象");
      return api(`${prefix}/impact`, {target_type: type, target_id: id});
    }

    function goTo(key) {
      menu = key;
      message("");
      render();
    }

    function openModelTable(target, field = "") {
      tableName = target;
      tableDomain = "";
      tableSearch = tableFieldRole = "";
      tableFieldSearch = field;
      modelView = "list";
      reviewing = false;
      goTo("models");
    }

    function jumpFromImpact(event, type, row) {
      afterDialog(event, () => {
        if (type === "field" || type === "table") {
          const [tableId, column] = (row.field || row.reference || row.target_id || "").split(".");
          const target = row.table || tableId;
          const entry = snapshot.tables[target];
          if (!entry) return message("当前目录中找不到引用对象", "error");
          openModelTable(target);
          if (!row.table && column && entry.fields[column]) fieldEditor(target, {...entry.fields[column], column});
          else openTableEditorDrawer(target);
          return;
        }
        const options = {
          metric: ["metrics", snapshot.metrics.metrics, "metric_id", metricEditor],
          relation: ["graph", snapshot.relations.relations, "relation_id", relationEditor],
          cleaning: ["cleaning", snapshot.enums_and_cleaning.cleaning_rules, "rule_id", cleaningEditor]
        };
        const [view, entries, key, edit] = options[type];
        if (type !== "metric") {
          modelView = view;
          reviewing = false;
        }
        goTo(type === "metric" ? view : "models");
        const target = entries.find(item => item[key] === row[key]);
        if (target) edit(target);
        else message("当前目录中找不到引用对象", "error");
      });
    }

    function afterDialog(event, next) {
      const dialog = event.currentTarget.closest("dialog");
      if (!dialog?.open) return next();
      dialog.addEventListener("close", next, {once: true});
      dialog.close();
    }

    function impactBody(impact) {
      const list = [
        ["相关指标", "metric", impact.metrics, row => row.name || row.metric_id],
        ["表引用", "table", impact.tables, row => row.name || row.table],
        ["关联关系", "relation", impact.relations, row => row.label || row.relation_id],
        ["清洗规则", "cleaning", impact.cleaning_rules, row => row.rule_id],
        ["字段引用", "field", impact.field_references, row => row.field || row.reference || row.table]
      ];
      return el("div", {class: "stack"},
        el("p", {class: "notice blue"}, `${impact.target_id} · ${impact.summary}`),
        list.filter(([, , rows]) => rows?.length).map(([label, type, rows, labelFor]) =>
          fold(label, table(["对象", "引用依据", "操作"], rows.map(row => [
            labelFor(row), row.reason || (type === "table" ? "表所属主题域" : ""),
            action("跳转编辑", event => jumpFromImpact(event, type, row))
          ])), true)));
    }

    function impactButton(type, id, outlet = message, label) {
      const button = action("影响范围", event => task(event.currentTarget, async () => {
        const target = typeof id === "function" ? id() : id;
        const impact = await impactType(type, target);
        outlet("");
        showDialog("影响范围", impactBody(impact));
      }, outlet));
      if (label) {
        button.textContent = label;
        button.setAttribute("aria-label", label);
      } else button.setAttribute("aria-label", "查看影响范围");
      return button;
    }

    function confirmChange(title, body, label) {
      return new Promise(resolve => {
        let accepted = false;
        const dialog = showDialog(title, body, [
          action("取消", () => dialog.close()),
          action(label, () => { accepted = true; dialog.close(); }, "primary")
        ]);
        dialog.addEventListener("close", () => resolve(accepted), {once: true});
      });
    }

    function confirmDelete(type, id, path, key) {
      return action("删除", event => task(event.currentTarget, async () => {
        const impact = await impactType(type, id);
        message("");
        if (await confirmChange("确认删除", impactBody(impact), "确认删除并保存")) {
          await save(path, {[key]: id});
        }
      }), "danger");
    }

    function tableLabel(id) {
      return snapshot.tables[id]?.name || id;
    }

    function domainOptions() {
      return Object.fromEntries(snapshot.domains_and_period.domains.map(item => [item.domain_id ?? item.id, item.name]));
    }

    function tableOptions() {
      return Object.fromEntries(Object.keys(snapshot.tables).map(id => [id, `${tableLabel(id)} · ${id}`]));
    }

    function fieldOptions(tableId, filter = () => true) {
      return Object.fromEntries(Object.entries(snapshot.tables[tableId]?.fields || {})
        .filter(([, field]) => filter(field)).map(([id, field]) => [id, `${field.business_name || id} · ${id}`]));
    }

    function labelled(item, className = "") {
      return el("label", {class: className}, el("span", {}, item.label), item.input);
    }

    function check(label, checked, disabled = false) {
      const input = el("input", {type: "checkbox", checked, disabled});
      return {input, view: el("label", {class: "meta-check"}, input, label)};
    }

    function feedback() {
      const view = el("p", {class: "feedback", role: "status"});
      return {view, say(text, tone = "") {
        view.textContent = text;
        view.className = `feedback ${tone}`;
      }};
    }

    function tabs(choices, current, choose, label) {
      return el("div", {class: "meta-tabs", role: "group", "aria-label": label},
        choices.map(([key, name]) => el("button", {
          type: "button", "aria-pressed": String(current === key), onclick: () => choose(key)
        }, name)));
    }

    function editDialog(title, content, path, read, {label = "保存", extra, nested = false, onSaved} = {}) {
      const status = feedback();
      let dialog;
      const submit = action(label, event => task(event.currentTarget, async () => {
        const payload = read();
        if (!payload) return status.say("没有待保存的修改");
        await save(path, payload);
        if (dialog.open && body.isConnected) dialog.close();
        onSaved?.();
      }, status.say), "primary");
      const body = el("div", {class: "stack"}, content, status.view,
        el("div", {class: "actions end meta-drawer-footer"}, extra?.(status.say), submit));
      if (!nested) {
        dialog = showDialog(title, body, [], "meta-drawer");
        return dialog;
      }
      // 独立的子弹窗保留上层字段表单和未保存输入。
      const heading = el("h2", {id: "metadata-child-title"}, title);
      dialog = el("dialog", {class: "meta-drawer", "aria-labelledby": heading.id},
        el("div", {class: "section-head"}, heading, action("关闭", () => dialog.close())), body);
      document.body.append(dialog);
      dialog.addEventListener("close", () => dialog.remove(), {once: true});
      dialog.showModal();
      return dialog;
    }

    function openTableEditorDrawer(tableId) {
      const data = snapshot.tables[tableId];
      const base = controls([
        ["name", "表中文名", "required"], ["domain_id", "所属主题域", "required"],
        ["default_time_field", "默认时间字段", "nullable"], ["aliases", "常用别名", "list"],
        ["description", "表说明", "required_long"]
      ], data, [], {
        domain_id: domainOptions(),
        default_time_field: fieldOptions(tableId, field => isBusinessTime(field) && (field.status ?? "active") === "active")
      });
      const scope = control(["usage_scope", "使用范围", {default: "默认可用", explicit_only: "仅明确指定时使用"}],
        data.usage_scope ?? "default");
      const enabled = check("是否为拉链/有效期表", Boolean(data.validity_interval));
      const fields = fieldOptions(tableId);
      const interval = controls(validitySchema, data.validity_interval ?? {from_inclusive: true},
        [], {valid_from: fields, valid_to: fields});
      interval.grid.hidden = !enabled.input.checked;
      enabled.input.addEventListener("change", () => { interval.grid.hidden = !enabled.input.checked; });
      const notes = collection("查数注意事项", "新增注意事项", array(data.notes), entry => {
        const note = control(["text", "说明", "required_long"], entry?.text);
        const columns = select(fields);
        columns.multiple = true;
        columns.size = Math.min(7, Math.max(3, Object.keys(fields).length));
        for (const option of columns.options) option.selected = array(entry?.fields).includes(option.value);
        return {grid: el("div", {class: "stack"}, labelled(note), el("label", {}, "涉及字段（可选，可多选）", columns)),
          read: () => ({text: note.read(), fields: Array.from(columns.selectedOptions, option => option.value)})};
      });
      editDialog(`编辑表信息 · ${tableLabel(tableId)}`, [
        el("section", {class: "meta-section"}, el("h4", {}, "数仓基础信息"),
          pairs([["物理表名", tableId], ["主键", array(data.primary_key).join("、") || "无"]]), base.grid),
        fold("AI 问数策略", el("div", {class: "stack"}, labelled(scope), enabled.view, interval.grid, notes.view))
      ], "tables/update", () => {
        const values = base.read();
        const patch = base.read(true);
        if (values.name === "" || values.description === "") throw new Error("请填写表中文名和表说明");
        if (scope.read() !== (data.usage_scope ?? "default")) patch.usage_scope = scope.read();
        if (notes.changed()) patch.notes = notes.read();
        if (enabled.input.checked && (!data.validity_interval || Object.keys(interval.read(true)).length)) {
          patch.validity_interval = interval.read();
        } else if (!enabled.input.checked && data.validity_interval) patch.validity_interval = null;
        return Object.keys(patch).length ? {table: tableId, patch} : null;
      }, {label: "保存表信息", extra: out => impactButton("table", tableId, out)});
    }

    function fieldEditor(tableId, field) {
      const {column} = field;
      const core = controls([
        ["business_name", "中文业务名", "required"], ["semantic_role", "语义角色", roles],
        ["aliases", "常用别名", "list"], ["description", "口径补充说明（选填）", "long"]
      ], field);
      const role = core.items.find(item => item.key === "semantic_role").input;
      const editablePk = snapshot.tables[tableId].primary_key_editable === true;
      const pk = check("补标为主键", Boolean(field.primary_key));
      const status = el("fieldset", {class: "meta-statuses"}, el("legend", {}, "字段状态"));
      for (const [value, label] of Object.entries(fieldStatuses)) {
        const radio = el("input", {type: "radio", name: "metadata-field-status", value,
          checked: value === (field.status ?? "active"), disabled: field.is_core_sensitive});
        status.append(el("label", {class: "meta-check"}, radio, label));
      }
      if (field.is_core_sensitive) status.append(badge("核心敏感列，状态已锁定", "bad"));
      const unit = control(["unit", "单位"], field.unit);
      const enumChoices = Object.fromEntries(Object.entries(snapshot.enums_and_cleaning.enum_dicts).map(([id, entry]) =>
        [id, `${entry.name}（${id}）`]));
      const dictionary = select(enumChoices, field.enum_dict_id, "不关联字典");
      const viewDict = action("查看字典", event => afterDialog(event, () => {
        enumId = dictionary.value;
        enumSearch = "";
        goTo("enum_dicts");
      }));
      const enumArea = el("div", {class: "stack"}, el("label", {}, "关联枚举字典", dictionary),
        el("div", {class: "actions"}, viewDict));
      const technical = check("系统/技术时间", Boolean(field.is_technical_time));
      const clarify = check("参与时间歧义反问", !field.is_technical_time && (field.clarify_on_ambiguity ?? true));
      const grain = control(["time_grain", "时间粒度", grainOptions], field.time_grain);
      const inference = feedback();
      const sample = action("抽样识别", event => task(event.currentTarget, async () => {
        const result = await api(`${prefix}/infer-time-grain`, {table: tableId, column});
        grain.input.value = result.time_grain ?? "";
        inference.say(result.time_grain ? `已识别为${grainOptions[result.time_grain]}` : "样本不足以识别，请手动选择", "success");
      }, inference.say));
      sample.disabled = field.is_core_sensitive || ["sensitive", "hidden"].includes(field.status);
      const timeArea = el("div", {class: "stack"}, technical.view,
        el("div", {class: "meta-inline"}, labelled(grain), sample), inference.view, clarify.view);
      const unitArea = labelled(unit);
      const wasTime = field.semantic_role === "time" || (field.semantic_role === "primary_key" && Boolean(field.time_grain));
      let timeConfigured = wasTime;
      function update() {
        unitArea.hidden = role.value !== "measure";
        enumArea.hidden = !["dimension", "history_attr", "primary_key"].includes(role.value);
        timeArea.hidden = !(role.value === "time" || (role.value === "primary_key" && Boolean(field.time_grain)));
        if (!timeArea.hidden && !timeConfigured) {
          clarify.input.checked = !technical.input.checked;
          timeConfigured = true;
        }
        viewDict.disabled = !dictionary.value;
        clarify.input.disabled = technical.input.checked;
        if (technical.input.checked) clarify.input.checked = false;
      }
      [role, dictionary, technical.input].forEach(input => input.addEventListener("change", update));
      update();

      editDialog(`编辑字段 · ${field.business_name || column}`, [
        el("div", {class: "notice meta-physical"}, pairs([["所属表", tableId], ["物理字段", column],
          ["物理类型", field.type], ["允许空值", field.nullable], ["主键", Boolean(field.primary_key)]]),
        editablePk ? pk.view : null),
        el("section", {class: "meta-section"}, el("h4", {}, "核心业务信息"), core.grid, status, unitArea, enumArea, timeArea),
        fieldCleaning(tableId, column)
      ], "fields/update", () => {
        const patch = core.read(true);
        for (const [key, value] of Object.entries(patch)) {
          if (JSON.stringify(value) === JSON.stringify(field[key] ?? (key === "aliases" ? [] : ""))) delete patch[key];
        }
        const changedRole = Object.hasOwn(patch, "semantic_role");
        function setChanged(key, value, previous) {
          if (value !== previous) patch[key] = value;
        }
        const selectedStatus = status.querySelector("input:checked")?.value;
        if (!field.is_core_sensitive) setChanged("status", selectedStatus, field.status ?? "active");
        if (editablePk) setChanged("primary_key", pk.input.checked, Boolean(field.primary_key));
        if (!unitArea.hidden) setChanged("unit", unit.read(), field.unit ?? "");
        if (!enumArea.hidden || changedRole) {
          setChanged("enum_dict_id", enumArea.hidden ? null : dictionary.value || null, field.enum_dict_id ?? null);
        }
        if (!timeArea.hidden) {
          setChanged("time_grain", grain.read(), field.time_grain ?? null);
          setChanged("is_technical_time", technical.input.checked, Boolean(field.is_technical_time));
          setChanged("clarify_on_ambiguity", clarify.input.checked,
            !field.is_technical_time && (field.clarify_on_ambiguity ?? wasTime));
        } else if (changedRole) {
          if (field.time_grain) patch.time_grain = null;
          if (field.is_technical_time) patch.is_technical_time = false;
          if (field.clarify_on_ambiguity) patch.clarify_on_ambiguity = false;
        }
        return Object.keys(patch).length ? {table: tableId, column, patch} : null;
      }, {label: "保存字段", extra: out => impactButton("field", fieldKey(tableId, column), out)});
    }

    function fieldCleaning(tableId, column) {
      const panel = el("section", {class: "meta-section"});
      const list = el("div", {class: "meta-rule-checks"});
      const status = feedback();
      const target = {table: tableId, field: column};
      const counts = el("span", {class: "muted"});
      function draw() {
        const rules = snapshot.enums_and_cleaning.cleaning_rules;
        counts.textContent = `已挂接 ${rules.filter(rule => rule.targets.some(matches)).length} 条`;
        list.replaceChildren(...rules.map(rule => {
          const checked = rule.targets.some(matches);
          const box = check(cleaningLabel(rule), checked);
          box.input.addEventListener("change", () => {
            const attach = box.input.checked;
            if (!attach && rule.targets.length === 1 && !window.confirm("这是该规则唯一挂接的字段。确认解绑并删除规则？")) {
              box.input.checked = true;
              return;
            }
            list.querySelectorAll("input").forEach(input => { if (input !== box.input) input.disabled = true; });
            void task(box.input, async () => {
              if (attach) await save("cleaning/upsert", {rule: {...cleaningPayload(rule), targets: [...rule.targets, target]}});
              else if (rule.targets.length > 1) {
                await save("cleaning/upsert", {rule: {...cleaningPayload(rule), targets: rule.targets.filter(item => !matches(item))}});
              } else await save("cleaning/delete", {rule_id: rule.rule_id});
              status.say(attach ? "已挂接规则" : "已解绑规则", "success");
            }, status.say).finally(draw);
          });
          return box.view;
        }));
        if (!rules.length) list.append(empty("暂无可挂接的清洗规则"));
      }
      function matches(item) { return item.table === tableId && item.field === column; }
      panel.append(el("div", {class: "section-head"}, el("h4", {}, "脏值清洗规则"), counts),
        el("p", {class: "meta-hint"}, "勾选或取消勾选后立即保存挂接。"), list, status.view,
        el("div", {class: "actions"}, action("新建并挂接", () => cleaningEditor(null, target, draw))));
      draw();
      return panel;
    }


    function searchControl(label, value, onSearch) {
      const input = el("input", {type: "search", value, placeholder: label, "aria-label": label});
      const clear = action("清空", () => {
        input.value = "";
        input.focus();
        update();
      });
      clear.setAttribute("aria-label", `清空${label}`);
      function update() {
        clear.hidden = !input.value;
        onSearch(input.value);
      }
      clear.hidden = !input.value;
      input.addEventListener("input", update);
      return el("div", {class: "asset-search"}, input, clear);
    }

    function assetPicker({title, label, rows, query, onSearch, current, choose, facets, pageSize}) {
      const list = el("ul", {class: "asset-list catalog-list", tabindex: "0", "aria-label": title});
      const count = el("p", {class: "asset-count muted", role: "status"});
      const holder = el("div", {class: "asset-list-shell"}, list);
      let matches = [];
      let shown = 0;
      const more = action("加载更多", () => {
        const first = shown;
        addPage();
        list.children[first]?.firstElementChild.focus();
      });

      function addPage(minimum = 0) {
        const limit = pageSize ? Math.min(Math.max(shown + pageSize, minimum), matches.length) : matches.length;
        for (const row of matches.slice(shown, limit)) {
          list.append(el("li", {}, el("button", {
            class: "asset-option", type: "button", "aria-current": row.id === current ? "true" : null,
            onclick: event => {
              list.querySelector('[aria-current="true"]')?.removeAttribute("aria-current");
              event.currentTarget.setAttribute("aria-current", "true");
              if (current === row.id) return;
              current = row.id;
              choose(row.id);
            }
          },
          el("span", {class: "asset-label"}, el("strong", {}, row.name),
            el("code", {title: row.id}, row.id), row.subtitle ? el("span", {class: "muted"}, row.subtitle) : null),
          el("span", {class: "asset-badges"},
            badge(row.count, "neutral"), row.pending ? badge(`待审 ${row.pending}`, "warn") : null))));
        }
        shown = limit;
        more.hidden = shown >= matches.length;
        count.textContent = shown < matches.length ? `显示 ${shown} / ${matches.length} 项` : `共 ${matches.length} 项`;
      }

      function draw(revealCurrent = false) {
        const keyword = normalize(query);
        matches = rows.filter(row => row.search.includes(keyword) && (!facets || facets.matches(row)));
        shown = 0;
        list.replaceChildren(...(matches.length ? [] : [el("li", {}, empty("没有匹配的目录资产"))]));
        list.scrollTop = 0;
        addPage(revealCurrent ? matches.findIndex(row => row.id === current) + 1 : 0);
      }

      const search = searchControl(label, query, value => {
        query = value;
        onSearch(value);
        draw();
      });
      draw(true);
      facets?.group.addEventListener("change", () => draw());
      return el("aside", {class: "catalog-sidebar", "aria-label": title},
        el("h4", {}, title), search, facets?.group, count, holder, more);
    }

    function modelsView() {
      const choices = [["list", "列表视图"], ["graph", "关系图谱视图"], ["cleaning", "脏值清洗管理"]];
      const pending = snapshot.pending_review_fields.length;
      const review = action(`待审核（${pending}）`, () => {
        reviewing = modelView !== "list" || !reviewing;
        modelView = "list";
        render();
      }, pending ? "meta-pending" : "meta-quiet");
      review.setAttribute("aria-pressed", String(reviewing && modelView === "list"));
      const viewTabs = tabs(choices, reviewing ? "" : modelView, key => {
        modelView = key;
        reviewing = false;
        render();
      }, "数据模型视图");
      const list = () => tablesView(() => {
        review.setAttribute("aria-pressed", "false");
        viewTabs.firstElementChild.setAttribute("aria-pressed", "true");
      });
      return el("div", {class: "stack"},
        el("div", {class: "meta-toolbar"}, viewTabs,
          el("div", {class: "actions"}, review, action("库表巡检", qualityDialog))),
        {list, graph: relationsView, cleaning: cleaningView}[modelView]());
    }

    function pendingFields() {
      const pending = snapshot.pending_review_fields;
      if (!pending.length) return empty("全库字段均已审核，暂无待处理字段");
      const rows = pending.map(field => {
        const id = fieldKey(field.table, field.column);
        const draft = fieldDrafts.get(id);
        const name = control(["business_name", "中文业务名", "required"], draft?.name ?? field.business_name);
        const aliases = control(["aliases", "常用别名", "list"], draft?.aliases ?? field.aliases);
        function remember() {
          fieldDrafts.set(id, {name: name.input.value, aliases: aliases.input.value});
        }
        [name.input, aliases.input].forEach(input => input.addEventListener("input", remember));
        const update = () => ({table: field.table, column: field.column, mark_reviewed: true,
          patch: {business_name: name.read(), aliases: aliases.read()}});
        return {update, cells: [
          el("div", {class: "asset-label"}, el("strong", {}, tableLabel(field.table)), el("code", {}, id)),
          name.input, aliases.input, action("确认通过", event => task(event.currentTarget, async () => {
            await save("fields/update", update(), () => fieldDrafts.delete(id));
          }), "primary")
        ]};
      });
      return el("section", {class: "stack"},
        el("div", {class: "section-head"}, el("h4", {}, `跨表待审核 · ${rows.length} 个字段`),
          action("全部确认通过", event => task(event.currentTarget, async () => {
            const updates = rows.map(row => row.update());
            if (await confirmChange("确认批量审核", el("p", {}, `将保存修改并确认通过 ${updates.length} 个字段。`), "确认通过")) {
              await save("fields/batch", {updates}, () => fieldDrafts.clear());
            } else message("");
          }))),
        table(["所属表与字段", "中文业务名", "常用别名", "操作"], rows.map(row => row.cells), "metadata-table"));
    }

    function tablesView(onChoose) {
      const domains = domainOptions();
      const rows = Object.entries(snapshot.tables).map(([id, entry]) => {
        const name = tableLabel(id);
        const domain = entry.domain_id || "";
        const subtitle = domains[domain] || "未划分主题域";
        return {id, name, domain, subtitle, count: `${Object.keys(entry.fields).length} 个字段`,
          search: normalize([name, id, subtitle, ...array(entry.aliases)].join(" "))};
      });
      if (!snapshot.tables[tableName]) tableName = rows[0]?.id;
      const domain = select(domains, tableDomain, "全部主题域");
      domain.setAttribute("aria-label", "按主题域筛选");
      domain.addEventListener("change", () => { tableDomain = domain.value; });
      const detail = el("div", {class: "catalog-detail stack"});
      function drawDetail() {
        const data = snapshot.tables[tableName];
        detail.replaceChildren(reviewing ? pendingFields() : data ? tableDetail(tableName, data) : empty("当前目录暂无表"));
      }
      const picker = assetPicker({
        title: "表目录", label: "搜索表名、物理表名或别名", rows, pageSize: 40,
        query: tableSearch, onSearch: value => { tableSearch = value; }, current: reviewing ? "" : tableName,
        facets: {group: domain, matches: row => !tableDomain || tableDomain === row.domain},
        choose: id => {
          reviewing = false;
          tableName = id;
          tableFieldSearch = tableFieldRole = "";
          onChoose();
          drawDetail();
        }
      });
      drawDetail();
      return el("div", {class: "catalog-workspace"}, picker, detail);
    }

    function tableDetail(tableId, data) {
      const indexed = Object.entries(data.fields).map(([column, field]) => ({
        field: {...field, column}, search: normalize([column, field.business_name, ...array(field.aliases), field.description].join(" "))
      }));
      const related = new Map();
      for (const relation of snapshot.relations.relations) {
        const columns = new Set();
        for (const pair of relation.join_columns) {
          if (relation.from_table === tableId) columns.add(pair.from_column);
          if (relation.to_table === tableId) columns.add(pair.to_column);
        }
        if (relation.from_table === tableId && relation.time_field) columns.add(relation.time_field);
        for (const column of columns) {
          if (!related.has(column)) related.set(column, []);
          related.get(column).push(relation);
        }
      }
      const role = select(roles, tableFieldRole, "全部语义角色");
      role.setAttribute("aria-label", "字段语义角色");
      const count = el("span", {class: "meta-count", role: "status"});
      const list = el("div", {class: "stack"});
      function drawFields() {
        const keyword = normalize(tableFieldSearch);
        const matches = indexed.filter(({field, search}) => search.includes(keyword) && (!tableFieldRole || field.semantic_role === tableFieldRole));
        count.textContent = `${matches.length} / ${indexed.length} 个字段`;
        list.replaceChildren(matches.length ? table(["字段与中文名", "语义角色与类型", "状态与标签", "操作"],
          matches.map(({field}) => {
            const state = field.status ?? "active";
            const links = related.get(field.column);
            const relationButton = links ? action("关联", () => fieldRelations(tableId, field.column, links), "meta-relation-tag") : null;
            if (relationButton) relationButton.title = links.map(row => {
              const other = row.from_table === tableId ? row.to_table : row.from_table;
              return `${tableLabel(other)} · ${relationCaption(row)} · ${row.note || "暂无说明"}`;
            }).join("\n");
            return [
              el("div", {class: "asset-label"}, el("strong", {}, field.business_name || field.column), el("code", {}, field.column),
                field.aliases?.length ? el("span", {class: "meta-hint"}, field.aliases.join("、")) : null),
              el("div", {}, badge(roles[field.semantic_role] || "未标注", "blue"), el("div", {class: "meta-hint"}, field.type)),
              el("div", {class: "actions"}, badge(fieldStatuses[state], {sensitive: "bad", deprecated: "warn", active: "good"}[state]),
                field.is_core_sensitive ? badge("核心敏感列", "bad") : null, relationButton),
              action("编辑", () => fieldEditor(tableId, field))
            ];
          }), "catalog-field-table") : empty("没有匹配筛选条件的字段"));
      }
      const search = searchControl("搜索字段名、物理列名或别名", tableFieldSearch, value => {
        tableFieldSearch = value;
        drawFields();
      });
      role.addEventListener("change", () => { tableFieldRole = role.value; drawFields(); });
      drawFields();
      return el("div", {class: "stack"},
        el("section", {class: "catalog-detail-head stack"},
          el("div", {class: "section-head"},
            el("div", {class: "asset-label"}, el("h4", {}, data.name || tableId), el("code", {}, tableId)),
            action("编辑表信息", () => openTableEditorDrawer(tableId), "primary")),
          pairs([["所属主题域", domainOptions()[data.domain_id]], ["默认时间字段", data.default_time_field || "未登记"],
            ["主键", array(data.primary_key).join("、") || "无"]]),
          el("p", {class: "muted"}, data.description)),
        el("div", {class: "meta-filter-bar catalog-filters"}, search, role, count), list);
    }

    function enumsView() {
      const entries = snapshot.enums_and_cleaning.enum_dicts;
      const rows = Object.entries(entries).map(([id, entry]) => ({
        id, name: entry.name, count: `引用 ${entry.used_by.length} 字段`,
        search: normalize([id, entry.name, ...Object.entries(entry.values).flatMap(([code, value]) =>
          [code, value.label, ...array(value.aliases)])].join(" "))
      }));
      if (enumId !== null && !Object.hasOwn(entries, enumId)) enumId = rows[0]?.id ?? null;
      const detail = el("div", {class: "catalog-detail stack"}, enumDetail(entries[enumId]));
      const picker = assetPicker({
        title: "字典目录", label: "搜索字典名称、编号或码值", rows, pageSize: 40,
        query: enumSearch, onSearch: value => { enumSearch = value; }, current: enumId,
        choose: id => { enumId = id; detail.replaceChildren(enumDetail(entries[id])); }
      });
      picker.prepend(action("+ 新建字典", () => {
        enumId = null;
        render();
        pane.querySelector('input[aria-label="字典名称"]')?.focus();
      }, "primary"));
      return el("div", {class: "catalog-workspace"}, picker, detail);
    }

    function enumDetail(entry) {
      const id = control(["dict_id", entry ? "字典编号" : "字典编号（选填，留空自动生成）"], entry?.dict_id, Boolean(entry));
      const name = control(["name", "字典名称", "required"], entry?.name);
      const schema = [["code", "标准码", "required"], ["label", "中文展示名", "required"], ["aliases", "用户口语别名", "list"]];
      const codes = editableRows(["标准码", "中文展示名", "用户口语别名"],
        Object.entries(entry?.values ?? {}).map(([code, value]) => ({code, ...value})), "新增码值", row => {
          const fields = schema.map(spec => control(spec, row[spec[0]]));
          return {cells: fields.map(item => item.input), read: () => Object.fromEntries(fields.map(item => [item.key, item.read()]))};
        });
      codes.view.classList.add("meta-enum-codes");
      const refs = array(entry?.used_by);
      const remove = entry ? confirmDelete("enum_dict", entry.dict_id, "enum-dicts/delete", "dict_id") : null;
      if (remove) remove.disabled = refs.length > 0;
      return el("section", {class: "stack"},
        el("h4", {}, entry ? "编辑字典" : "新建字典"),
        el("p", {class: "meta-hint"}, "仅维护标准码与用户口语别名，库内脏数据请到数据模型→脏值清洗管理。"),
        el("div", {class: "form-grid"}, labelled(name), labelled(id)), codes.view,
        el("div", {class: "actions"}, saveButton("enum-dicts/upsert", () => {
          const rows = codes.read();
          if (new Set(rows.map(row => row.code)).size !== rows.length) throw new Error("标准码不能重复");
          const dictId = entry?.dict_id || id.read() || `dict_${Array.from(crypto.getRandomValues(new Uint32Array(2)),
            value => value.toString(16).padStart(8, "0")).join("")}`;
          if (!entry && Object.hasOwn(snapshot.enums_and_cleaning.enum_dicts, dictId)) throw new Error("该字典编号已存在");
          const dict_payload = {dict_id: dictId, name: name.read(),
            values: Object.fromEntries(rows.map(({code, label, aliases}) => [code, {label, aliases}]))};
          return {dict_payload};
        }, "保存字典", result => { enumId = result.target_id; }), remove,
        refs.length ? el("span", {class: "meta-hint"}, "该字典仍被字段引用，无法删除") : null),
        el("h4", {}, "当前引用该字典的表与字段"),
        refs.length ? el("div", {class: "meta-tag-list"}, refs.map(ref => action(
          `${tableLabel(ref.table)} · ${ref.column || ref.field}`, () => {
            openModelTable(ref.table, ref.field);
            pane.querySelector('.catalog-sidebar .asset-option[aria-current="true"]')?.scrollIntoView({block: "nearest"});
          }, "meta-chip"))) : empty("暂无字段引用"));
    }

    function editableRows(headers, entries, addLabel, build) {
      const body = el("tbody");
      const add = (entry, focus = false) => {
        const {cells, read} = build(entry);
        const row = el("tr", {}, cells.map(cell => el("td", {}, cell)), el("td", {},
          action("移除", () => row.remove(), "danger")));
        row.read = read;
        body.append(row);
        if (focus) row.querySelector("input, select")?.focus();
      };
      entries.forEach(row => add(row));
      return {
        view: el("div", {class: "stack"}, el("div", {class: "table-scroll meta-edit-rows"}, el("table", {},
          el("thead", {}, el("tr", {}, [...headers, "操作"].map(label => el("th", {scope: "col"}, label)))), body)),
          el("div", {class: "actions"}, action(addLabel, () => add({}, true)))),
        read: () => Array.from(body.rows, row => row.read())
      };
    }

    function linkedSelect(options, value, label) {
      const input = select(options, value, "请选择");
      input.setAttribute("aria-label", label);
      return input;
    }

    function refreshSelect(input, options, selected = "") {
      input.replaceChildren(...Array.from(select(options, selected, "请选择").options));
      input.value = selected;
    }

    function tableFieldRows(targets, preferred) {
      const tables = tableOptions();
      return editableRows(["适用表", "适用字段"], targets, "增加挂载字段", entry => {
        const locked = preferred && preferred.table === entry.table && preferred.field === entry.field;
        const tableInput = linkedSelect(tables, entry.table, "适用表");
        const field = linkedSelect(fieldOptions(entry.table), entry.field, "适用字段");
        tableInput.disabled = field.disabled = Boolean(locked);
        tableInput.addEventListener("change", () => refreshSelect(field, fieldOptions(tableInput.value)));
        return {cells: [tableInput, field], read: () => {
          if (!tableInput.value || !field.value) throw new Error("请选择挂接的表和字段");
          return {table: tableInput.value, field: field.value};
        }};
      });
    }

    function cleaningLabel(rule) {
      return rule.note || `${cleaningModes[rule.mode]} · ${rule.rule_id}`;
    }

    function cleaningPayload(rule) {
      const {rule_id, targets, mode, value_map, expression, fallback, note} = rule;
      return {rule_id, targets, mode, value_map, expression, fallback, note};
    }

    function cleaningEditor(rule, preferred, onSaved) {
      const targets = tableFieldRows(rule?.targets ?? (preferred ? [preferred] : [{}]), preferred);
      const mode = control(["mode", "清洗模式", cleaningModes], rule?.mode ?? "enum_case_map");
      const map = editableRows(["库内脏值", "标准码"], Object.entries(rule?.value_map || {})
        .map(([dirty, code]) => ({dirty, code})), "增加映射行", entry => {
          const dirty = control(["dirty", "库内脏值"], entry.dirty);
          const code = control(["code", "标准码", "required"], entry.code);
          return {cells: [dirty.input, code.input], read: () => ({dirty: dirty.input.value, code: code.read()})};
        });
      const expr = control(["expression", "SQL 表达式（可用 col 指代当前字段）", "required_sql"], rule?.expression);
      const expression = labelled(expr);
      const fallback = control(["fallback", "兜底值（选填，留空时保持原值）", "nullable"], rule?.fallback);
      const note = control(["note", "业务说明（选填）", "long"], rule?.note);
      function draw() {
        map.view.hidden = mode.input.value !== "enum_case_map";
        expression.hidden = !map.view.hidden;
      }
      mode.input.addEventListener("change", draw);
      draw();
      function read() {
        const fields = targets.read();
        if (preferred && !fields.some(item => item.table === preferred.table && item.field === preferred.field)) {
          throw new Error("请保留当前字段的挂接");
        }
        if (!fields.length) throw new Error("请至少挂接一个字段");
        let fallbackValue = fallback.read();
        if (mode.read() === "expression" && rule?.mode === "expression" && rule.fallback != null
            && fallback.input.value === String(rule.fallback)) fallbackValue = rule.fallback;
        return {rule: {rule_id: rule?.rule_id, targets: fields, mode: mode.read(), note: note.read(),
          fallback: fallbackValue, ...(mode.read() === "enum_case_map" ? {value_map: map.read()} : {expression: expr.read()})}};
      }
      editDialog(rule ? "编辑脏值清洗规则" : "新建脏值清洗规则",
        [targets.view, labelled(mode), map.view, expression, labelled(fallback), labelled(note)],
        "cleaning/upsert", read, {label: "保存规则", nested: Boolean(preferred), onSaved,
          extra: out => action("试跑校验", event => task(event.currentTarget, async () => {
            const response = await api(`${prefix}/cleaning/preview`, read());
            out(response.message || "试跑校验通过", "success");
          }, out))});
    }

    function cleaningView() {
      const rules = snapshot.enums_and_cleaning.cleaning_rules;
      return el("div", {class: "stack"},
        el("div", {class: "section-head"}, el("h4", {}, `全部清洗规则（${rules.length}）`),
          action("+ 新建清洗规则", () => cleaningEditor(), "primary")),
        rules.length ? table(["业务说明与规则", "清洗模式", "挂载字段", "操作"], rules.map(rule => [
          el("div", {class: "asset-label"}, el("strong", {}, cleaningLabel(rule)), el("code", {}, rule.rule_id)),
          cleaningModes[rule.mode],
          el("div", {class: "meta-tag-list"}, rule.targets.map(target => badge(fieldKey(target.table, target.field), "neutral"))),
          el("div", {class: "actions"}, action("编辑", () => cleaningEditor(rule)),
            action("试跑校验", event => task(event.currentTarget, async () => {
              const result = await api(`${prefix}/cleaning/preview`, {rule: cleaningPayload(rule)});
              message(result.message || "试跑校验通过", "success");
            })), confirmDelete("cleaning_rule", rule.rule_id, "cleaning/delete", "rule_id"))
        ]), "meta-wrap-table") : empty("暂无清洗规则"));
    }


    function allTimeFieldOptions() {
      return Object.fromEntries(Object.entries(snapshot.tables).flatMap(([tableId, entry]) =>
        Object.entries(entry.fields).filter(([, field]) => isBusinessTime(field)
          && !field.is_core_sensitive && (field.status ?? "active") === "active")
          .map(([column, field]) => [fieldKey(tableId, column),
            `${entry.name || tableId} · ${field.business_name || column}（${tableId}.${column}）` +
            (field.aliases?.length ? ` · ${field.aliases.join("、")}` : "")])));
    }

    function sharedAliasPeers(targetId, aliases) {
      const targetSet = new Set(array(aliases).map(normalize).filter(Boolean));
      if (!targetSet.size) return [];
      const hits = [];
      for (const other of snapshot.metrics.metrics) {
        if (other.metric_id === targetId) continue;
        const overlap = array(other.aliases).filter(a => targetSet.has(normalize(a)));
        if (overlap.length) hits.push({metric_id: other.metric_id, name: other.name, aliases: [...new Set(overlap)]});
      }
      return hits;
    }

    function searchableMetricSelect(label, currentId, excludeId = "") {
      const allMetrics = snapshot.metrics.metrics.filter(m => m.metric_id !== excludeId);
      const search = el("input", {type: "search", class: "metric-picker-search", placeholder: `搜索${label}（输入中文名或指标编号）…`});
      const picker = el("select", {"aria-label": label});
      let chosen = currentId || "";
      function rebuild(query = "") {
        const q = normalize(query);
        const filtered = allMetrics.filter(m =>
          !q || normalize(`${m.name} ${m.metric_id} ${array(m.aliases).join(" ")}`).includes(q)
        );
        picker.replaceChildren(el("option", {value: ""}, `请选择${label}`));
        if (chosen && !filtered.some(m => m.metric_id === chosen)) {
          const cur = allMetrics.find(m => m.metric_id === chosen);
          if (cur) picker.append(el("option", {value: cur.metric_id}, `${cur.name}（${cur.metric_id}）`));
          else picker.append(el("option", {value: chosen}, chosen));
        }
        for (const m of filtered) {
          picker.append(el("option", {value: m.metric_id}, `${m.name}（${m.metric_id}）`));
        }
        picker.value = chosen;
      }
      search.addEventListener("input", () => rebuild(search.value));
      picker.addEventListener("change", () => { chosen = picker.value; });
      rebuild("");
      return {
        view: el("div", {class: "metric-picker"}, el("label", {}, label, search, picker)),
        input: picker,
        value: () => picker.value.trim() || null
      };
    }

    function extractFormulaDeps(text) {
      const seen = new Set();
      const out = [];
      for (const match of String(text || "").matchAll(/\{([A-Za-z0-9_]+)\}/g)) {
        if (!seen.has(match[1])) { seen.add(match[1]); out.push(match[1]); }
      }
      return out;
    }

    function validateMetricDependsOn(metricId, deps) {
      const byId = new Map(snapshot.metrics.metrics.map(m => [m.metric_id, m]));
      const missing = deps.filter(id => id !== metricId && !byId.has(id));
      if (missing.length) throw new Error(`依赖指标不存在：${missing.join("、")}`);
      if (deps.includes(metricId)) throw new Error("指标不能依赖自身");
      const graph = new Map([...byId.entries()].map(([id, m]) => [id, array(m.depends_on)]));
      graph.set(metricId, deps);
      const visiting = new Set(), visited = new Set();
      function dfs(node) {
        if (visiting.has(node)) throw new Error(`依赖指标存在循环引用：${node}`);
        if (visited.has(node)) return;
        visiting.add(node);
        for (const next of graph.get(node) || []) if (graph.has(next)) dfs(next);
        visiting.delete(node);
        visited.add(node);
      }
      dfs(metricId);
    }

    function metricEditor(row) {
      const source = row || {
        metric_type: "atomic", as_of_mode: "current_only", aggregation: "SUM",
        compose_mode: "ratio", aliases: [], base_where: [], depends_on: []
      };
      const isEdit = Boolean(row);
      const byId = new Map(snapshot.metrics.metrics.map(m => [m.metric_id, m]));
      const domains = [...new Set([
        ...array(snapshot.domains_and_period?.metric_domains),
        ...snapshot.metrics.metrics.map(m => m.domain).filter(Boolean)
      ])];
      const domainChoices = Object.fromEntries(domains.map(d => [d, d]));

      // 1. 通用业务基础（7 个核心字段）
      const idCtrl = control(["metric_id", "指标编号", "required"], source.metric_id, isEdit);
      const nameCtrl = control(["name", "指标名称", "required"], source.name);
      const domainCtrl = control(["domain", "指标分类"], source.domain, false, domainChoices);
      const unitCtrl = control(["unit", "单位"], source.unit);
      const aliasesCtrl = control(["aliases", "常用别名（每行一项）", "list"], source.aliases);
      const defCtrl = control(["business_definition", "业务定义", "long"], source.business_definition);
      const notesCtrl = control(["calculation_notes", "计算备注", "long"], source.calculation_notes);
      const aliasPeersBox = el("div", {class: "meta-alias-peers"});

      // 2. 时间与时态配置（2 个字段）
      const timeCtrl = control(["default_time_field", "默认时间字段", "nullable"], source.default_time_field, false, allTimeFieldOptions());
      const asOfCtrl = control(["as_of_mode", "观测日方式", {current_only: "当前口径", point_in_time: "历史时点"}],
        source.as_of_mode || "current_only");

      // 3. 计算逻辑（严格按 metric_type & compose_mode 动态显隐）
      let metricType = source.metric_type === "composite" ? "composite" : "atomic";
      const atomicBtn = action("原子指标", () => setMetricType("atomic"));
      const compositeBtn = action("复合指标", () => setMetricType("composite"));

      const sourceTableCtrl = control(["source_table", "取数源表", "nullable"], source.source_table, false, tableOptions());
      const aggCtrl = control(["aggregation", "聚合方式", {
        SUM: "求和（SUM）", COUNT: "计数（COUNT）", COUNT_DISTINCT: "去重计数（COUNT_DISTINCT）",
        AVG: "平均（AVG）", MIN: "最小值（MIN）", MAX: "最大值（MAX）"
      }], source.aggregation || "SUM");
      const measureCtrl = control(["measure_expr", "度量字段或 SQL 表达式", "nullable"], source.measure_expr);
      const whereCtrl = control(["base_where", "固定过滤条件（每行一条 SQL 布尔表达式）", "lines"], source.base_where);
      const atomicPanel = el("div", {class: "form-grid"},
        el("label", {}, sourceTableCtrl.label, sourceTableCtrl.input),
        el("label", {}, aggCtrl.label, aggCtrl.input),
        el("label", {class: "wide"}, measureCtrl.label, measureCtrl.input),
        el("label", {class: "wide"}, whereCtrl.label, whereCtrl.input));

      const composeCtrl = control(["compose_mode", "复合方式", {
        ratio: "分子除以分母（ratio）", formula: "多指标公式（formula）", custom_sql: "自定义只读 SQL（custom_sql）"
      }], source.compose_mode || (source.custom_sql ? "custom_sql" : source.formula ? "formula" : "ratio"));
      const numPicker = searchableMetricSelect("分子指标", source.numerator_id, source.metric_id || "");
      const denPicker = searchableMetricSelect("分母指标", source.denominator_id, source.metric_id || "");
      const ratioPanel = el("div", {class: "form-grid"}, numPicker.view, denPicker.view);
      const formulaCtrl = control(["formula", "多指标公式", "long"], source.formula);
      const formulaPanel = el("div", {class: "stack"},
        el("label", {}, formulaCtrl.label, formulaCtrl.input),
        el("p", {class: "meta-hint"}, "使用 {metric_id} 引用基础指标，系统将实时自动解析依赖关系。"));
      const sqlCtrl = control(["custom_sql", "自定义只读 SQL", "sql"], source.custom_sql);
      const customSqlPanel = el("div", {class: "stack"},
        el("label", {}, sqlCtrl.label, sqlCtrl.input),
        el("p", {class: "meta-hint"}, "仅允许只读 SELECT / WITH；支持 :as_of 参数实现同一套 SQL 兼顾当前与历史时点。"));
      const compositePanel = el("div", {class: "stack"},
        el("label", {}, composeCtrl.label, composeCtrl.input),
        ratioPanel, formulaPanel, customSqlPanel);

      // 4. 血缘与系统自动推导区
      let customDeps = [...array(source.depends_on)];
      const depsTagsBox = el("div", {class: "meta-tag-list"});
      const customDepPicker = searchableMetricSelect("添加依赖指标", "", source.metric_id || "");
      const addDepBtn = action("添加依赖", () => {
        const picked = customDepPicker.value();
        if (picked && !customDeps.includes(picked)) {
          customDeps.push(picked);
          syncDerived();
        }
      });
      const customDepRow = el("div", {class: "actions"}, customDepPicker.view, addDepBtn);
      const depsSection = el("div", {class: "stack"},
        el("div", {class: "meta-section-head"}, el("h4", {}, "依赖指标（depends_on）"),
          el("span", {class: "muted", id: "metric-deps-mode-hint"})),
        depsTagsBox, customDepRow);
      const tablesTagsBox = el("div", {class: "meta-tag-list"});
      let lastPreviewTables = array(source.sql_tables || source.primary_tables);

      // 5. 只读试算预览区
      const previewOutput = el("div", {class: "stack", "aria-live": "polite"});
      const status = el("p", {class: "feedback", role: "status"});
      const note = (text, tone = "") => { status.textContent = text; status.className = `feedback ${tone}`; };

      function renderPreviewBlock(sqlText, previewVal, sqlTables) {
        previewOutput.replaceChildren(...[
          previewVal != null ? el("div", {class: "result-value"},
            el("span", {class: "muted"}, "当前只读试算值"),
            el("div", {class: "big-value"}, show(previewVal))) : null,
          sqlTables?.length ? el("div", {class: "meta-tag-list"},
            el("span", {class: "muted"}, "SQL 命中表："),
            sqlTables.map(t => badge(t, "blue"))) : null,
          sqlText ? el("pre", {}, sqlText) : empty("点击下方“只读试算 SQL”生成并核验编译后的 SQL。")
        ].filter(Boolean));
      }
      renderPreviewBlock(source.compiled_sql, source.last_preview_value, source.sql_tables);

      function currentDeps() {
        if (metricType !== "composite") return [];
        const mode = composeCtrl.input.value;
        if (mode === "ratio") return [numPicker.value(), denPicker.value()].filter(Boolean);
        if (mode === "formula") return extractFormulaDeps(formulaCtrl.input.value);
        return [...customDeps];
      }

      function derivedTables(deps) {
        if (metricType === "atomic") {
          const st = sourceTableCtrl.input.value;
          return st ? [st] : [];
        }
        const tables = [];
        for (const depId of deps) {
          const card = byId.get(depId);
          for (const t of array(card?.primary_tables || (card?.source_table ? [card.source_table] : []))) {
            if (t && !tables.includes(t)) tables.push(t);
          }
        }
        return tables.length ? tables : lastPreviewTables;
      }

      function refreshAliasPeers() {
        const curId = idCtrl.input.value.trim();
        const peers = sharedAliasPeers(curId, aliasesCtrl.read());
        if (!peers.length) {
          aliasPeersBox.replaceChildren(el("span", {class: "meta-hint"}, "当前别名未与其他指标重叠（提问时不会触发口径反问）。"));
        } else {
          aliasPeersBox.replaceChildren(
            badge("自动澄清组", "warn"),
            ...peers.map(p => badge(`${p.name}（共享：${p.aliases.join("、")}）`, "neutral")));
        }
      }

      function syncDerived() {
        const isComposite = metricType === "composite";
        const mode = composeCtrl.input.value;
        atomicBtn.setAttribute("aria-pressed", String(!isComposite));
        compositeBtn.setAttribute("aria-pressed", String(isComposite));
        atomicPanel.hidden = isComposite;
        compositePanel.hidden = !isComposite;
        ratioPanel.hidden = !isComposite || mode !== "ratio";
        formulaPanel.hidden = !isComposite || mode !== "formula";
        customSqlPanel.hidden = !isComposite || mode !== "custom_sql";
        depsSection.hidden = !isComposite;
        customDepRow.hidden = !isComposite || mode !== "custom_sql";

        const deps = currentDeps();
        const hintEl = depsSection.querySelector(".muted");
        if (hintEl) {
          hintEl.textContent = mode === "ratio" ? "由分子、分母自动填充" :
            mode === "formula" ? "从公式 {metric_id} 实时解析" : "可手动搜索挂接，用于归因拆解血缘";
        }
        depsTagsBox.replaceChildren(...(deps.length ? deps.map(depId => {
          const card = byId.get(depId);
          const labelText = card ? `${card.name}（${depId}）` : `${depId}（未登记）`;
          if (mode === "custom_sql") {
            return el("span", {class: "meta-chip"}, labelText,
              el("button", {type: "button", "aria-label": `移除 ${depId}`, onclick: () => {
                customDeps = customDeps.filter(item => item !== depId);
                syncDerived();
              }}, "×"));
          }
          return badge(labelText, card ? "blue" : "bad");
        }) : [el("span", {class: "meta-hint"}, "暂无依赖指标")]));

        const tables = derivedTables(deps);
        tablesTagsBox.replaceChildren(...(tables.length ? tables.map(t => {
          const tname = snapshot.tables[t]?.name;
          return badge(tname ? `${tname}（${t}）` : t, "neutral");
        }) : [el("span", {class: "meta-hint"}, "保存或试算后由程序自动推导")]));
      }

      function setMetricType(nextType) {
        metricType = nextType;
        syncDerived();
      }

      function buildPayload() {
        const metricId = isEdit ? source.metric_id : idCtrl.read();
        const name = nameCtrl.read();
        const aliases = aliasesCtrl.read();
        const payload = {
          metric_id: metricId,
          name,
          aliases,
          domain: domainCtrl.read() || "",
          unit: unitCtrl.read() || "",
          business_definition: defCtrl.read() || "",
          calculation_notes: notesCtrl.read() || "",
          default_time_field: timeCtrl.read(),
          as_of_mode: asOfCtrl.read() || "current_only",
          metric_type: metricType
        };
        if (metricType === "atomic") {
          const sourceTable = sourceTableCtrl.read();
          if (!sourceTable) throw new Error("原子指标请选择取数源表");
          payload.source_table = sourceTable;
          payload.aggregation = aggCtrl.read() || "SUM";
          payload.measure_expr = measureCtrl.read();
          payload.base_where = whereCtrl.read();
        } else {
          const mode = composeCtrl.read() || "ratio";
          payload.compose_mode = mode;
          if (mode === "ratio") {
            const num = numPicker.value();
            const den = denPicker.value();
            if (!num || !den) throw new Error("比率型复合指标请选择分子指标和分母指标");
            payload.numerator_id = num;
            payload.denominator_id = den;
            payload.depends_on = [num, den];
          } else if (mode === "formula") {
            const expr = formulaCtrl.read();
            if (!expr) throw new Error("请填写多指标公式");
            payload.formula = expr;
            payload.depends_on = extractFormulaDeps(expr);
          } else {
            const sqlText = sqlCtrl.read();
            if (!sqlText) throw new Error("请填写自定义只读 SQL");
            payload.custom_sql = sqlText;
            payload.depends_on = [...customDeps];
          }
          validateMetricDependsOn(metricId, payload.depends_on || []);
        }
        return {metric_payload: payload};
      }

      aliasesCtrl.input.addEventListener("input", refreshAliasPeers);
      idCtrl.input.addEventListener("input", refreshAliasPeers);
      sourceTableCtrl.input.addEventListener("change", syncDerived);
      composeCtrl.input.addEventListener("change", syncDerived);
      numPicker.input.addEventListener("change", syncDerived);
      denPicker.input.addEventListener("change", syncDerived);
      formulaCtrl.input.addEventListener("input", syncDerived);

      const content = el("div", {class: "stack"},
        el("section", {class: "meta-section"},
          el("div", {class: "meta-section-head"}, el("h4", {}, "1. 通用业务基础"), el("span", {class: "muted"}, "所有指标必填 / 常填")),
          el("div", {class: "form-grid"},
            el("label", {}, idCtrl.label, idCtrl.input),
            el("label", {}, nameCtrl.label, nameCtrl.input),
            el("label", {}, domainCtrl.label, domainCtrl.input),
            el("label", {}, unitCtrl.label, unitCtrl.input),
            el("div", {class: "wide stack"},
              el("label", {}, aliasesCtrl.label, aliasesCtrl.input),
              el("p", {class: "meta-hint"}, "提示：多个指标填写相同别名时，提问未指定具体口径将自动触发歧义反问澄清。"),
              aliasPeersBox),
            el("label", {class: "wide"}, defCtrl.label, defCtrl.input),
            el("label", {class: "wide"}, notesCtrl.label, notesCtrl.input))),
        el("section", {class: "meta-section"},
          el("div", {class: "meta-section-head"}, el("h4", {}, "2. 时间与时态配置")),
          el("div", {class: "form-grid"},
            el("label", {}, timeCtrl.label, timeCtrl.input),
            el("label", {}, asOfCtrl.label, asOfCtrl.input))),
        el("section", {class: "meta-section"},
          el("div", {class: "meta-section-head"},
            el("h4", {}, "3. 计算逻辑"),
            el("div", {class: "metric-type-switch", role: "group", "aria-label": "指标类型"}, atomicBtn, compositeBtn)),
          atomicPanel, compositePanel),
        el("section", {class: "meta-section"},
          el("div", {class: "meta-section-head"}, el("h4", {}, "4. 血缘与系统推导"), el("span", {class: "muted"}, "减少人工手填")),
          depsSection,
          el("div", {class: "stack"},
            el("span", {class: "muted"}, "涉及主表（系统自动推导，只读）"),
            tablesTagsBox)),
        el("section", {class: "meta-section"},
          el("div", {class: "meta-section-head"}, el("h4", {}, "5. 只读试算预览")),
          previewOutput),
        status,
        el("div", {class: "actions end meta-drawer-footer"},
          isEdit ? impactButton("metric", source.metric_id, note) :
            impactButton("table", () => sourceTableCtrl.read() || derivedTables(currentDeps())[0], note),
          action("只读试算 SQL", event => task(event.currentTarget, async () => {
            const data = buildPayload();
            const result = await api(`${prefix}/metrics/preview`, data);
            if (Array.isArray(result.sql_tables) && result.sql_tables.length) {
              lastPreviewTables = result.sql_tables;
              syncDerived();
            }
            renderPreviewBlock(result.sql, result.value, result.sql_tables);
            note(result.message || "只读试算通过", "success");
          }, note)),
          action("校验并保存", event => task(event.currentTarget, async () => {
            await save("metrics/upsert", buildPayload());
            dialog.close();
          }, note), "primary")));

      refreshAliasPeers();
      syncDerived();
      const dialog = showDialog(isEdit ? `编辑指标 · ${source.name}` : "新增指标", content, [], "meta-drawer");
    }

    function metricsView() {
      const rows = snapshot.metrics.metrics;
      const domains = [...new Set(rows.map(r => r.domain).filter(Boolean))];
      const searchBox = el("input", {type: "search", value: metricSearch, placeholder: "搜索指标中文名、编号或别名…"});
      const domainPicker = select(Object.fromEntries(domains.map(d => [d, d])), metricDomainFilter, "全部指标分类");
      const typePicker = select({atomic: "原子指标", composite: "复合指标"}, metricTypeFilter, "全部类型");
      const count = el("span", {class: "meta-count"});
      const holder = el("div", {class: "stack"});

      function draw() {
        const q = normalize(metricSearch);
        const filtered = rows.filter(row => {
          if (metricDomainFilter && row.domain !== metricDomainFilter) return false;
          if (metricTypeFilter && row.metric_type !== metricTypeFilter) return false;
          if (q && !normalize([row.name, row.metric_id, ...array(row.aliases), row.domain].join(" ")).includes(q)) return false;
          return true;
        });
        count.textContent = `共 ${filtered.length} / ${rows.length} 个指标`;
        holder.replaceChildren(filtered.length ? table(["指标名称与编号", "分类与单位", "别名与自动澄清组", "操作"], filtered.map(row => {
          const peers = sharedAliasPeers(row.metric_id, row.aliases);
          const isComp = row.metric_type === "composite";
          return [
            el("div", {},
              el("div", {class: "actions"}, el("strong", {}, row.name),
                badge(isComp ? `复合·${row.compose_mode || "sql"}` : "原子", isComp ? "blue" : "neutral")),
              el("code", {}, row.metric_id)),
            el("div", {}, row.domain || "—", el("div", {class: "meta-hint"}, `单位：${row.unit || "—"}`)),
            el("div", {class: "stack"},
              array(row.aliases).length ? el("div", {class: "meta-hint"}, array(row.aliases).join("、")) : el("span", {class: "meta-hint"}, "无别名"),
              peers.length ? badge(`共享别名 · 自动澄清（${peers.length} 个同组指标）`, "warn") : null),
            el("div", {class: "actions"},
              action("编辑 / 试算", () => metricEditor(row)),
              impactButton("metric", row.metric_id),
              confirmDelete("metric", row.metric_id, "metrics/delete", "metric_id"))
          ];
        })) : empty("没有匹配筛选条件的指标"));
      }
      searchBox.addEventListener("input", () => { metricSearch = searchBox.value; draw(); });
      domainPicker.addEventListener("change", () => { metricDomainFilter = domainPicker.value; draw(); });
      typePicker.addEventListener("change", () => { metricTypeFilter = typePicker.value; draw(); });
      draw();
      return el("div", {class: "stack"},
        el("div", {class: "meta-filter-bar"}, searchBox, domainPicker, typePicker, count,
          action("新增指标", () => metricEditor(null), "primary")),
        holder);
    }

    function relationCaption(row) {
      const kind = relationKinds[row.relation_kind] || "关联";
      return row.relation_kind === "dws_aggregation" ? kind : `${kind} · ${row.cardinality || "未设置基数"}`;
    }

    function validityDetails(interval) {
      return interval ? pairs([["生效字段", interval.valid_from], ["失效字段", interval.valid_to],
        ["计入生效日", Boolean(interval.from_inclusive)], ["计入失效日", Boolean(interval.to_inclusive)],
        ["失效字段为空时视为长期有效", Boolean(interval.open_end_null)]]) : empty("目标表尚未配置有效期");
    }

    function fieldRelations(tableId, column, relations) {
      const rows = relations.map(row => el("section", {class: "meta-section"},
        el("strong", {}, `${tableLabel(row.from_table)} → ${tableLabel(row.to_table)}`),
        pairs([["物理表", `${row.from_table} → ${row.to_table}`], ["关系", relationCaption(row)],
          ["关联列", row.join_columns.map(pair => `${pair.from_column} → ${pair.to_column}`).join("、")],
          ["源表时点字段", row.time_field], ["说明", row.note]]),
        row.relation_kind === "temporal_scd2" ? fold("目标表有效期", validityDetails(row.target_validity_interval)) : null,
        el("div", {class: "actions"}, action("编辑关联", () => relationEditor(row)))));
      showDialog(`字段关联 · ${fieldKey(tableId, column)}`, el("div", {class: "stack"}, rows),
        [action("转到关系图谱", event => afterDialog(event, () => {
          graphDomain = "";
          graphSelection = tableId;
          modelView = "graph";
          goTo("models");
        }), "primary")]);
    }

    function relationEditor(row) {
      const physical = row?.source === "physical_fk";
      const tables = tableOptions();
      const kind = control(["relation_kind", "关系类型", relationKinds], row?.relation_kind ?? "foreign_key_1n", physical);
      const source = linkedSelect(tables, row?.from_table, "源表");
      const target = linkedSelect(tables, row?.to_table, "目标表");
      source.disabled = target.disabled = physical;
      const cardinality = linkedSelect({}, "", "基数");
      cardinality.disabled = physical;
      const time = linkedSelect({}, "", "源表业务时间字段");
      const timeLabel = el("label", {}, "源表业务时间字段", time);
      const validity = el("section", {class: "meta-section"});
      const note = control(["note", "关联说明（选填）", "long"], row?.note);
      const fromLabel = el("span", {}, "源表");
      const toLabel = el("span", {}, "目标表");
      const noteLabel = el("span", {}, note.label);
      const cardinalityArea = el("label", {}, "基数", cardinality);
      const join = editableRows(["源表关联列", "目标表关联列"], row?.join_columns.length ? row.join_columns : [{}],
        "增加关联列对", entry => {
          const left = linkedSelect(fieldOptions(source.value), entry.from_column, "源表关联列");
          const right = linkedSelect(fieldOptions(target.value), entry.to_column, "目标表关联列");
          left.dataset.joinSide = "source";
          right.dataset.joinSide = "target";
          left.disabled = right.disabled = physical;
          return {cells: [left, right], read: () => {
            if (!left.value || !right.value) throw new Error("请选择完整的关联列对");
            return {from_column: left.value, to_column: right.value};
          }};
        });
      function draw() {
        const lineage = kind.input.value === "dws_aggregation";
        const temporal = kind.input.value === "temporal_scd2";
        const value = cardinality.value || row?.cardinality;
        const options = temporal ? {"N:1": "N:1（多对一）", "1:1": "1:1（一对一）", "1:N": "1:N（一对多）", "N:N": "N:N（多对多）"}
          : {"1:N": "1:N（一对多）", "N:1": "N:1（多对一）"};
        refreshSelect(cardinality, options, Object.hasOwn(options, value) ? value : temporal ? "N:1" : "1:N");
        fromLabel.textContent = lineage ? "源明细表" : "源表";
        toLabel.textContent = lineage ? "目标汇总表" : "目标表";
        noteLabel.textContent = lineage ? "防重说明（选填）" : note.label;
        cardinalityArea.hidden = join.view.hidden = lineage;
        timeLabel.hidden = validity.hidden = !temporal;
        validity.replaceChildren(el("h4", {}, "目标表有效期（只读）"),
          validityDetails(snapshot.tables[target.value]?.validity_interval));
      }
      function refreshTime(current) {
        refreshSelect(time, fieldOptions(source.value, isBusinessTime), current);
      }
      refreshTime(row?.time_field || "");
      source.addEventListener("change", () => {
        join.view.querySelectorAll('[data-join-side="source"]').forEach(input => refreshSelect(input, fieldOptions(source.value)));
        refreshTime("");
      });
      target.addEventListener("change", () => {
        join.view.querySelectorAll('[data-join-side="target"]').forEach(input => refreshSelect(input, fieldOptions(target.value)));
        draw();
      });
      kind.input.addEventListener("change", draw);
      if (physical) {
        join.view.querySelectorAll("button").forEach(button => { button.hidden = true; });
        join.view.classList.add("meta-locked-rows");
      }
      draw();
      editDialog(row ? "编辑关联关系" : "新增关联关系",
        [physical ? el("p", {class: "notice blue"}, "此关系来自数据库物理外键，可以补充说明。") : null,
          labelled(kind), el("div", {class: "form-grid"}, el("label", {}, fromLabel, source), el("label", {}, toLabel, target),
            cardinalityArea, timeLabel), validity, join.view, el("label", {}, noteLabel, note.input)],
        "relations/upsert", () => {
          const relation_payload = {relation_id: row?.relation_id, note: note.read()};
          if (!physical) {
            if (!source.value || !target.value) throw new Error("请选择源表和目标表");
            const relationKind = kind.read();
            if (relationKind === "temporal_scd2" && !time.value) throw new Error("请选择源表业务时间字段");
            Object.assign(relation_payload, {from_table: source.value, to_table: target.value,
              relation_kind: relationKind, time_field: relationKind === "temporal_scd2" ? time.value : null});
            if (relationKind !== "dws_aggregation") {
              relation_payload.cardinality = cardinality.value;
              relation_payload.join_columns = join.read();
              if (!relation_payload.join_columns.length) throw new Error("请填写至少一组关联列");
            }
          }
          return {relation_payload};
        }, {label: "保存关联"});
    }

    function svgElement(tag, attrs, ...content) {
      const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
      node.append(...content);
      return node;
    }

    function graphButton(node, label, run) {
      node.setAttribute("tabindex", "0");
      node.setAttribute("role", "button");
      node.setAttribute("aria-label", label);
      node.addEventListener("click", run);
      node.addEventListener("keydown", event => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        run();
      });
      return node;
    }

    function graphLayout(visible) {
      const domains = domainOptions();
      const buckets = new Map();
      for (const [id, entry] of visible) {
        const domain = entry.domain_id || "";
        if (!buckets.has(domain)) buckets.set(domain, []);
        buckets.get(domain).push(id);
      }
      const tiles = new Map();
      const groups = [];
      const width = 224;
      const columns = 4;
      let band = 14;
      let tallest = 0;
      Array.from(buckets).forEach(([domain, items], index) => {
        const col = index % columns;
        if (!col && index) {
          band += tallest + 32;
          tallest = 0;
        }
        const x = 14 + col * (width + 32);
        const height = 36 + items.length * 61;
        tallest = Math.max(height, tallest);
        groups.push({x, y: band, width, height, name: domains[domain] || "未划分主题域"});
        items.forEach((id, n) => tiles.set(id, {x: x + 10, y: band + 30 + n * 61, width: width - 20, height: 45}));
      });
      return {tiles, groups, width: 28 + Math.min(columns, buckets.size) * width + 32 * (Math.min(columns, buckets.size) - 1),
        height: band + tallest + 46};
    }

    function relationGraph() {
      const domains = domainOptions();
      const domain = select(domains, graphDomain, "全部主题域");
      domain.setAttribute("aria-label", "图谱主题域");
      const viewport = el("div", {class: "meta-graph-viewport", tabindex: "0", "aria-label": "关系图谱画布"});
      const zoomLabel = el("span", {class: "muted", "aria-live": "polite"});
      const minus = action("−", () => zoom(-0.15));
      minus.setAttribute("aria-label", "缩小图谱");
      const plus = action("+", () => zoom(0.15));
      plus.setAttribute("aria-label", "放大图谱");
      function zoom(delta) {
        graphZoom = delta ? Math.max(0.55, Math.min(1.9, graphZoom + delta)) : 1;
        updateZoom();
      }
      function updateZoom() {
        const svg = viewport.querySelector("svg");
        if (svg) {
          const {width, height} = svg.viewBox.baseVal;
          svg.setAttribute("width", width * graphZoom);
          svg.setAttribute("height", height * graphZoom);
          svg.classList.toggle("fits-viewport", graphZoom <= 1);
        }
        zoomLabel.textContent = `${Math.round(graphZoom * 100)}%`;
        minus.disabled = graphZoom <= 0.55;
        plus.disabled = graphZoom >= 1.9;
      }
      function draw(focusId = "") {
        const edges = snapshot.relations.relations;
        const neighbors = new Set();
        if (graphDomain) {
          for (const row of edges) {
            if (snapshot.tables[row.from_table]?.domain_id === graphDomain) neighbors.add(row.to_table);
            if (snapshot.tables[row.to_table]?.domain_id === graphDomain) neighbors.add(row.from_table);
          }
        }
        const visible = Object.entries(snapshot.tables).filter(([id, entry]) =>
          !graphDomain || entry.domain_id === graphDomain || neighbors.has(id));
        if (!visible.length) return viewport.replaceChildren(empty("当前主题域暂无表"));
        const layout = graphLayout(visible);
        const {tiles} = layout;
        const connected = new Set([graphSelection]);
        for (const row of edges) {
          if (row.from_table === graphSelection) connected.add(row.to_table);
          if (row.to_table === graphSelection) connected.add(row.from_table);
        }
        const svg = svgElement("svg", {viewBox: `0 0 ${layout.width} ${layout.height}`, "aria-label": "按主题域分组的表关系"});
        const nodeLayer = svgElement("g", {});
        const edgeLayer = svgElement("g", {});
        const routes = new Map();
        const groupLayer = svgElement("g", {});
        const textLabels = svgElement("g", {class: "meta-graph-labels"});
        for (const group of layout.groups) {
          groupLayer.append(svgElement("rect", {x: group.x, y: group.y, width: group.width, height: group.height, rx: 9}),
            svgElement("text", {x: group.x + 10, y: group.y + 19}, truncate(group.name, 16)));
        }
        for (const row of edges) {
          const from = tiles.get(row.from_table);
          const to = tiles.get(row.to_table);
          if (!from || !to) continue;
          if (graphDomain && ![row.from_table, row.to_table].some(id => snapshot.tables[id].domain_id === graphDomain)) continue;
          const key = [row.from_table, row.to_table].sort().join("|");
          const lane = routes.get(key) || 0;
          routes.set(key, lane + 1);
          const y1 = from.y + from.height / 2;
          const y2 = to.y + to.height / 2;
          const differentColumn = from.x !== to.x;
          const leftToRight = from.x < to.x;
          const x1 = from.x + (!differentColumn || leftToRight ? from.width : 0);
          const x2 = to.x + (!differentColumn || !leftToRight ? to.width : 0);
          const bend = lane ? (lane % 2 ? 1 : -1) * Math.ceil(lane / 2) * 9 : 0;
          const xMid = differentColumn ? (x1 + x2) / 2 + bend : x1 + 16 + lane * 6;
          const loop = from === to ? 17 + lane * 5 : bend;
          const d = `M ${x1} ${y1} C ${xMid} ${y1 - loop}, ${xMid} ${y2 + loop}, ${x2} ${y2}`;
          const active = row.from_table === graphSelection || row.to_table === graphSelection;
          const caption = relationCaption(row);
          const title = `${tableLabel(row.from_table)} → ${tableLabel(row.to_table)} · ${caption}`;
          const edge = graphButton(svgElement("g", {class:
            `meta-graph-edge ${row.relation_kind}${active ? " is-active" : graphSelection ? " is-muted" : ""}`},
          svgElement("title", {}, title), svgElement("path", {d, class: "meta-graph-stroke"}),
          svgElement("path", {d, class: "meta-graph-hit"})), title, () => relationEditor(row));
          const label = svgElement("text", {x: xMid, y: (y1 + y2) / 2 + (lane % 2 ? 12 : -6),
            "text-anchor": "middle", class: "meta-edge-caption", visibility: active ? "visible" : "hidden"},
          row.relation_kind === "dws_aggregation" ? "汇总" :
            `${row.relation_kind === "temporal_scd2" ? "拉链 " : ""}${row.cardinality}`);
          for (const event of ["mouseenter", "focus"]) edge.addEventListener(event, () => label.setAttribute("visibility", "visible"));
          for (const event of ["mouseleave", "blur"]) edge.addEventListener(event, () => label.setAttribute("visibility", active ? "visible" : "hidden"));
          edgeLayer.append(edge);
          textLabels.append(label);
        }
        let focusNode;
        for (const [id, tile] of tiles) {
          const selected = id === graphSelection;
          const node = graphButton(svgElement("g", {class: `meta-graph-node${selected ? " is-selected" :
            graphSelection ? connected.has(id) ? " is-linked" : " is-muted" : ""}`, "aria-pressed": selected},
          svgElement("title", {}, `${tableLabel(id)} · ${id}`), svgElement("rect", {...tile, rx: 6}),
          svgElement("text", {x: tile.x + 9, y: tile.y + 17}, truncate(tableLabel(id), 15)),
          svgElement("text", {x: tile.x + 9, y: tile.y + 34, class: "meta-graph-physical"}, truncate(id, 28))),
          `${tableLabel(id)} · ${id}`, () => { graphSelection = selected ? "" : id; draw(id); });
          if (id === focusId) focusNode = node;
          nodeLayer.append(node);
        }
        const markerId = "metadata-relation-arrow";
        const marker = svgElement("marker", {id: markerId, viewBox: "0 0 8 8",
          refX: 8, refY: 4, markerWidth: 5, markerHeight: 5, orient: "auto"},
        svgElement("path", {d: "M 0 0 L 8 4 L 0 8 Z", fill: "#6883af"}));
        edgeLayer.querySelectorAll(".meta-graph-stroke").forEach(path => path.setAttribute("marker-end", `url(#${markerId})`));
        svg.append(groupLayer, svgElement("defs", {}, marker), edgeLayer, nodeLayer, textLabels);
        viewport.replaceChildren(svg);
        updateZoom();
        focusNode?.focus({preventScroll: true});
      }
      domain.addEventListener("change", () => { graphDomain = domain.value; graphSelection = ""; draw(); });
      draw();
      return el("section", {class: "stack"},
        el("div", {class: "meta-toolbar"}, domain, el("div", {class: "actions"}, minus, plus,
          action("重置缩放", () => zoom(0)), zoomLabel)),
        el("div", {class: "meta-graph-key"}, el("span", {}, "外键关联"), el("span", {class: "temporal_scd2"}, "拉链关联"),
          el("span", {class: "dws_aggregation"}, "汇总血缘"), el("span", {class: "meta-hint"}, "点选表查看相邻关系，点选连线编辑")),
        viewport);
    }

    function truncate(text, length) {
      return text.length > length ? `${text.slice(0, length - 1)}…` : text;
    }

    function relationsView() {
      const rows = snapshot.relations.relations;
      const holder = el("div", {class: "stack"});
      const kind = select(relationKinds, relationKind, "全部关系类型");
      kind.setAttribute("aria-label", "筛选关系类型");
      const count = el("span", {class: "meta-count", role: "status"});
      function draw() {
        const query = normalize(relationSearch);
        const matches = rows.filter(row => (!relationKind || row.relation_kind === relationKind)
          && normalize([row.from_table, row.to_table, tableLabel(row.from_table), tableLabel(row.to_table),
            relationCaption(row), row.note, row.time_field, ...row.join_columns.flatMap(pair => [pair.from_column, pair.to_column])]
            .join(" ")).includes(query));
        count.textContent = `${matches.length} / ${rows.length} 条`;
        const list = table(["源表 → 目标表", "类型与基数", "说明", "操作"], matches.map(row => [
          el("div", {class: "asset-label"}, el("strong", {}, `${tableLabel(row.from_table)} → ${tableLabel(row.to_table)}`),
            el("code", {}, `${row.from_table} → ${row.to_table}`)), relationCaption(row), row.note,
          el("div", {class: "actions"}, action("编辑", () => relationEditor(row)),
            row.source === "physical_fk" ? null : confirmDelete("relation", row.relation_id, "relations/delete", "relation_id"))
        ]), "meta-wrap-table meta-relation-list");
        list.querySelectorAll("tbody tr").forEach((item, index) => item.addEventListener("click", event => {
          if (!event.target.closest("button")) relationEditor(matches[index]);
        }));
        holder.replaceChildren(matches.length ? list : empty("没有匹配的关联关系"));
      }
      const search = searchControl("搜索源表、目标表、关联字段或说明", relationSearch, value => {
        relationSearch = value;
        draw();
      });
      kind.addEventListener("change", () => { relationKind = kind.value; draw(); });
      draw();
      return el("div", {class: "stack"}, relationGraph(),
        el("div", {class: "section-head"}, el("h4", {}, "关系列表"),
          action("+ 新增关联关系", () => relationEditor(), "primary")),
        el("div", {class: "meta-filter-bar catalog-filters"}, search, kind, count), holder);
    }


    function revisionValue(value) {
      return value && typeof value === "object" ?
        JSON.stringify(value, (_, entry) => entry === null ? "—" : entry, 2) : show(value);
    }

    function versionDiff(row) {
      const block = el("details", {class: "trace-block"}, el("summary", {}, "改前与改后"));
      block.addEventListener("toggle", () => {
        if (!block.open || block.childElementCount > 1) return;
        block.append(el("div", {class: "form-grid"}, el("div", {}, el("h4", {}, "改前"), el("pre", {}, revisionValue(row.before))),
          el("div", {}, el("h4", {}, "改后"), el("pre", {}, revisionValue(row.after)))));
      });
      return block;
    }

    function revisionActions(row) {
      const restore = action("恢复到此版本", event => task(event.currentTarget, async () => {
        const body = el("div", {class: "stack"}, el("p", {class: "notice warn"},
          `恢复后，整个目录将采用 ${row.revision_id} 的快照。本次恢复也会生成一个新版本。`),
        pairs([["当前版本", snapshot.revision_id], ["目标版本", row.revision_id]]));
        if (await confirmChange("确认恢复目录版本", body, "确认恢复")) {
          await save("revisions/rollback", {revision_id: row.revision_id}, () => fieldDrafts.clear());
        } else message("");
      }), "danger");
      restore.disabled = row.restorable === false;
      return el("div", {class: "actions"}, restore, restore.disabled ? el("span", {class: "muted"}, "本地无快照") : null);
    }

    function revisionsView() {
      const list = el("div", {class: "stack"}, empty("正在读取版本历史"));
      api(`${prefix}/revisions`).then(rows => {
        if (!list.isConnected) return;
        list.replaceChildren(table(["版本与时间", "改动对象", "变更摘要", "操作"], rows.map(row => [
          el("div", {}, el("code", {}, row.revision_id),
            el("p", {class: "muted"}, row.timestamp ? new Date(row.timestamp).toLocaleString("zh-CN") : "出厂基线")),
          Array.isArray(row.target_id) ? `${row.target_id.length} 个字段` : row.target_id,
          el("div", {}, el("p", {}, row.summary), versionDiff(row)),
          revisionActions(row)
        ])));
      }).catch(error => list.replaceChildren(empty(error.message)));
      return list;
    }

    function collection(title, addLabel, entries, editor) {
      const rows = el("div", {class: "governance-list"});
      let touched = false;
      const add = (entry, fresh = false) => {
        const form = editor(entry);
        const row = el("section", {class: "governance-entry stack"},
          el("div", {class: "actions end"}, action("移除", () => { row.remove(); changed(); }, "danger")),
          form.grid);
        row.read = () => form.read();
        rows.append(row);
        if (fresh) {
          changed();
          row.querySelector("input, textarea, select")?.focus();
        }
      };
      const changed = () => {
        touched = true;
        rows.dispatchEvent(new Event("collection-change", {bubbles: true}));
      };
      rows.addEventListener("input", changed);
      entries.forEach(entry => add(entry));
      const view = el("div", {class: "stack"},
        el("div", {class: "section-head"}, el("h4", {}, title), action(addLabel, () => add(undefined, true))),
        rows);
      return {view, read: () => Array.from(rows.children, row => row.read()), changed: () => touched};
    }

    function saveButton(path, read, title = "校验并保存", onSaved) {
      return action(title, event => task(event.currentTarget, async () => {
        const payload = await read();
        if (payload) await save(path, payload, onSaved);
        else message("");
      }), "primary");
    }

    function knowledgeView() {
      return el("div", {class: "stack"}, tabs([["handbook", "制度与口径手册"], ["synonyms", "业务同义词"]],
        knowledgeTab, key => { knowledgeTab = key; render(); }, "业务知识库视图"),
      knowledgeTab === "handbook" ? handbookView() : synonymsView());
    }

    function handbookView() {
      const sections = snapshot.handbook_sections;
      const cards = el("div", {class: "stack"});
      function draw(query) {
        const rows = sections.filter(section => normalize([section.doc_id, section.title, section.content].join(" ")).includes(normalize(query)));
        cards.replaceChildren(...rows.map(section => el("article", {class: "meta-section"},
          el("div", {class: "section-head"}, el("div", {class: "asset-label"},
            el("h4", {}, section.title), el("code", {}, section.doc_id)),
          el("div", {class: "actions"}, action("编辑", () => handbookEditor(section)),
            action("删除", event => task(event.currentTarget, async () => {
              if (await confirmChange("确认删除章节", el("p", {}, `将从手册删除《${section.title}》。`), "确认删除")) {
                await save("handbook", {sections: snapshot.handbook_sections.filter(item => item.doc_id !== section.doc_id)});
              } else message("");
            }), "danger"))),
          fold("阅读正文", el("div", {class: "meta-handbook-content"}, section.content)))));
        if (!rows.length) cards.append(empty("没有匹配的手册章节"));
      }
      const search = searchControl("搜索章节标题、编号或正文", "", draw);
      draw("");
      return el("div", {class: "stack"},
        el("div", {class: "meta-toolbar meta-knowledge-tools"}, search, action("+ 新增章节", () => handbookEditor(), "primary")), cards);
    }

    function handbookEditor(section) {
      const form = controls([["doc_id", "章节编号（DOC- 开头）", "required"], ["title", "章节标题", "required"],
        ["content", "正文", "required_long"]], section ?? {}, section ? ["doc_id"] : []);
      form.items.find(item => item.key === "content").input.rows = 14;
      editDialog(section ? "编辑手册章节" : "新增手册章节", form.grid, "handbook", () => {
        const row = {...section, ...form.read()};
        const sections = snapshot.handbook_sections;
        const updated = section ? sections.map(item => item.doc_id === section.doc_id ? row : item) : [...sections, row];
        return {sections: updated};
      }, {label: "保存章节"});
    }

    function synonymsView() {
      const synonyms = collection("同义词组", "新增词组", snapshot.synonyms, entry => {
        const terms = control(["terms", "同一组词语（用逗号或换行分隔）", "lines"], entry);
        return {grid: labelled(terms), read: () => splitList(terms.input.value)};
      });
      const overlap = el("p", {class: "notice warn", hidden: true, role: "status"});
      function checkOverlap() {
        const counts = new Map();
        for (const group of synonyms.read()) {
          for (const term of new Set(group.map(normalize))) counts.set(term, (counts.get(term) || 0) + 1);
        }
        const repeats = Array.from(counts).filter(([, count]) => count > 1).map(([term]) => term);
        overlap.hidden = !repeats.length;
        overlap.textContent = repeats.length ? `以下词语同时出现在多个词组 · ${repeats.join("、")}` : "";
      }
      synonyms.view.addEventListener("collection-change", checkOverlap);
      checkOverlap();
      return el("div", {class: "stack"},
        el("p", {class: "notice blue"}, "供程序检索初筛与匹配核对使用的全局业务黑话同义词库（不占用大模型提示词）。"),
        overlap, synonyms.view, el("div", {class: "actions"},
          saveButton("synonyms", () => ({synonym_groups: synonyms.read()}), "保存同义词")));
    }

    function securityView() {
      const data = snapshot.security_rules;
      const aliases = control(["sensitive_column_aliases", "敏感字段别名", "list"], data.sensitive_column_aliases);
      const matching = action("编辑业务域内匹配规则", () => {
        const terms = control(["in_domain_patterns", "业务域内匹配规则（每行一条）", "lines"], data.in_domain_patterns);
        editDialog("业务域内匹配规则", labelled(terms), "security-rules", () => ({in_domain_patterns: terms.read()}));
      });
      return el("div", {class: "stack"},
        el("section", {class: "meta-section"}, el("h4", {}, "查询安全与限流"),
          pairs([["只读保护", data.readonly_enforced ? "已锁定" : "未启用"], ["单次超时（秒）", data.sql_timeout_seconds],
            ["最大返回行数", data.max_fetch_rows]]),
          el("p", {class: "meta-hint"}, "系统级只读保护底线，由底层配置锁定不可在页面取消；运行时将与「数据模型」中标记为敏感的字段及敏感字段别名合并拦截。"),
          el("h4", {}, "核心敏感列"), el("div", {class: "meta-tag-list"}, data.core_sensitive_columns
            .map(item => badge(item.column, "bad")))),
        el("section", {class: "meta-section"}, labelled(aliases),
          el("div", {class: "actions"}, saveButton("security-rules", () => ({sensitive_column_aliases: aliases.read()}), "保存敏感字段别名"))),
        el("div", {class: "section-head"}, el("h4", {}, "拒答规则"), matching),
        data.rules.map(rule => el("article", {class: "meta-section"},
          el("div", {class: "section-head"}, el("div", {class: "actions"}, el("h4", {}, rule.name || rule.id),
            rule.locked ? badge("底线已锁定", "bad") : badge("可维护")), action("编辑", () => securityEditor(rule))),
          pairs([["拦截范围", rule.block_scope], ["允许范围", rule.allow_scope], ["拒答话术", rule.answer_text]]))));
    }

    function securityEditor(rule) {
      const summary = controls([["name", "规则名称", "required"], ["block_scope", "拦截范围", "long"],
        ["allow_scope", "允许范围", "long"], ["answer_text", "拒答话术", "required_long"]], rule);
      const patterns = controls([["patterns", "匹配规则（每行一条）", "lines"],
        ["external_domain_patterns", "业务域外匹配规则（每行一条）", "lines"],
        ["hard_patterns", "锁定的匹配规则（只读）", "lines"]], rule, ["hard_patterns"]);
      editDialog(`编辑拒答规则 · ${rule.name}`, [summary.grid, fold("匹配规则表达式", patterns.grid)],
        "security-rules", () => {
          const patch = {...summary.read(), ...patterns.read(true)};
          return {rules: snapshot.security_rules.rules.map(item => item.id === rule.id ? {...item, ...patch} : item)};
        }, {label: "保存规则"});
    }

    function qualityDialog() {
      if (!snapshot) return showDialog("库表巡检", empty("目录正在加载，请稍后重试"));
      const labels = {physical_schema_drift: "物理结构一致性", primary_key_uniqueness: "主键唯一性",
        foreign_key_integrity: "外键完整性"};
      const settings = snapshot.quality_rules;
      const system = Object.entries(labels).map(([id, label]) => [id, check(label, settings.system_rules[id] === true)]);
      const custom = collection("自定义 SQL 规则", "新增规则", settings.custom_rules, entry => {
        const form = controls([["rule_id", "规则编号", "required"], ["name", "规则名称", "required"],
          ["severity", "严重级别", {warn: "告警", error: "错误"}], ["enabled", "启用规则", "boolean"],
          ["sql", "只读 SQL", "required_sql"], ["description", "规则说明", "required_long"]],
        entry ?? {enabled: true, severity: "warn"});
        return {grid: form.grid, read: () => form.read()};
      });
      const result = el("div", {class: "stack", "aria-live": "polite"}, empty("点击运行，查看系统体检与自定义 SQL 规则的执行结果"));
      const configStatus = feedback();
      const runStatus = feedback();
      const run = action("一键运行巡检", event => task(event.currentTarget, async () => {
        result.replaceChildren();
        const response = await api(`${prefix}/quality-rules/run`, {});
        runStatus.say(response.results.length ? (response.passed ? "全部巡检项目通过" : "巡检发现异常") : "当前没有启用的巡检规则",
          response.passed ? "success" : "error");
        result.replaceChildren(...response.results.map(row => el("article", {class: "meta-section"},
          el("div", {class: "section-head"}, el("h4", {}, row.name), badge(row.passed ? "通过" : "发现异常", row.passed ? "good" : "warn")),
          pairs([["类别", Object.hasOwn(labels, row.rule_id) ? "系统体检" : "自定义 SQL 体检"],
            ["异常行数", row.anomaly_count], ["说明", row.message]]),
          row.sample_rows.length ? fold("查看样例行", qualitySamples(row.sample_rows)) : null)));
      }, runStatus.say), "primary");
      const persist = action("保存巡检配置", event => task(event.currentTarget, async () => {
        run.disabled = true;
        try {
          await save("quality-rules", {system_rules: Object.fromEntries(system.map(([id, box]) => [id, box.input.checked])),
            custom_rules: custom.read()});
          configStatus.say("巡检配置已保存，可重新运行巡检", "success");
        } finally {
          run.disabled = false;
        }
      }, configStatus.say));
      showDialog("库表巡检", el("div", {class: "stack"},
        el("div", {class: "actions"}, run), runStatus.view, result,
        fold("编辑巡检配置", el("div", {class: "stack"}, el("h4", {}, "系统体检"),
          el("div", {class: "actions"}, system.map(([, box]) => box.view)), custom.view,
          el("div", {class: "actions"}, persist), configStatus.view))), [], "meta-quality-dialog");
    }

    function qualitySamples(rows) {
      const columns = Math.max(...rows.map(row => row.length));
      return table(Array.from({length: columns}, (_, index) => `第 ${index + 1} 列`),
        rows.map(row => Array.from({length: columns}, (_, index) => row[index])), "meta-wrap-table");
    }

    function settingsView() {
      const data = snapshot.domains_and_period;
      const domains = collection("表主题域", "新增主题域", data.domains, entry => {
        const key = entry && Object.hasOwn(entry, "id") ? "id" : "domain_id";
        const form = controls([[key, "主题域编号", "required"], ["name", "主题域名称", "required"]], entry ?? {});
        return {grid: el("div", {class: "stack"}, form.grid, entry ? el("div", {class: "actions"},
          impactButton("domain", entry[key], message, "查看引用")) : null), read: () => form.read()};
      });
      const metricDomains = control(["metric_domains", "分类名称（每行一项）", "lines"], data.metric_domains);
      metricDomains.input.setAttribute("rows", "9");
      const period = controls([["start_date", "数据起始日", "date"], ["end_date", "数据结束日", "date"],
        ["default_as_of", "默认观测日", "date"]],
      {...data.business_period, default_as_of: data.default_as_of});
      const activeTerms = control(["validity_active_terms", "全局拉链有效状态词表", "list"], data.validity_active_terms);
      const effective = data.effective_period || snapshot.effective_period;
      const confirmPeriodChange = () => confirmChange("确认修改数据周期或观测日", el("p", {class: "notice warn"},
        "固定周期与默认观测日会影响相对时间换算及评测基准。"), "确认保存");
      const savePeriod = saveButton("domains-and-period", async () => {
        const {start_date, end_date, default_as_of} = period.read();
        if (Boolean(start_date) !== Boolean(end_date)) throw new Error("请同时填写或清空数据起始日和结束日");
        if (start_date && start_date > end_date) throw new Error("数据结束日不能早于起始日");
        const business_period = start_date ? {start_date, end_date} : null;
        const changed = default_as_of !== (data.default_as_of ?? "") ||
          start_date !== (data.business_period?.start_date ?? "") || end_date !== (data.business_period?.end_date ?? "");
        if (changed && !await confirmPeriodChange()) return null;
        return {business_period, default_as_of: default_as_of || null, confirmed_period_change: changed,
          validity_active_terms: activeTerms.read()};
      }, "保存周期与观测日");
      return el("div", {class: "stack"},
        el("section", {class: "meta-section"}, el("h4", {}, "工作空间 / 业务线"),
          el("div", {class: "actions"}, badge("默认业务空间", "blue"),
            el("span", {class: "meta-hint"}, "预留阶段 4 多业务线切换"))),
        el("section", {class: "meta-section"}, el("p", {class: "meta-hint"}, "用于数据模型中的表分类。被引用的主题域须先解除引用。"),
          domains.view, el("div", {class: "actions"},
            saveButton("domains-and-period", () => ({domains: domains.read()}), "保存表主题域"))),
        el("section", {class: "meta-section"}, el("h4", {}, "指标分类"),
          el("p", {class: "meta-hint"}, "用于指标管理中的指标分类。被引用的分类须先解除引用。"), labelled(metricDomains),
          el("div", {class: "actions"},
            saveButton("domains-and-period", () => ({metric_domains: metricDomains.read()}), "保存指标分类"))),
        el("section", {class: "meta-section"}, el("h4", {}, "数据周期与观测日"),
          el("p", {class: "meta-hint"}, "数据周期选填。留空后，系统将按库内最新日期动态计算周期。"),
          data.business_period ? null : pairs([["当前自动生效区间", [effective?.start_date, effective?.end_date].filter(Boolean).join(" 至 ") || "暂无可用日期"]]),
          period.grid, labelled(activeTerms), el("div", {class: "actions"}, savePeriod,
            action("清空周期并启用自动计算", event => task(event.currentTarget, async () => {
              if (await confirmPeriodChange()) {
                await save("domains-and-period", {business_period: null, confirmed_period_change: true});
              }
            })))));
    }


    function workbookDialog() {
      const file = el("input", {type: "file",
        accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"});
      const download = el("a", {class: "button", download: "",
        href: `${prefix}/export.xlsx?scope=all`}, "下载 Excel 备份");
      const outlet = el("div", {class: "stack", "aria-live": "polite"});
      const labels = {add: "新增", added: "新增", insert: "新增", create: "新增",
        update: "修改", modify: "修改", modified: "修改", skip: "跳过", skipped: "跳过", error: "校验失败"};
      let preview;
      let readSequence = 0;
      const apply = action("确认原子入库", async () => {
        if (!preview || apply.disabled) return;
        apply.disabled = true;
        file.disabled = true;
        try {
          await save("import/apply", preview.payload);
          if (dialog.open && file.isConnected) dialog.close();
        } catch (error) {
          if (file.isConnected) {
            outlet.prepend(el("p", {class: "notice bad", role: "alert"}, error.message));
            if (error.status === 400) {
              preview = null;
              file.value = "";
            } else apply.disabled = false;
          }
        } finally {
          file.disabled = false;
        }
      }, "primary");
      apply.disabled = true;

      function previewView(data, upload) {
        const result = data.preview ?? data;
        const changes = array(result.diffs ?? result.changes ?? result.rows ?? result.diff);
        const validation = result.errors ?? result.validation_errors ?? data.errors;
        const errors = Array.isArray(validation) ? validation :
          validation && typeof validation === "object" ? Object.values(validation).flat() : validation ? [validation] : [];
        const totals = result.counts ?? result.summary ?? result;
        const counts = [["新增", totals.added ?? totals.add ?? totals.inserted ?? totals.created],
          ["修改", totals.modified ?? totals.updated ?? totals.update],
          ["跳过", totals.skipped ?? totals.skip]];
        const expectedRevision = result.expected_revision ?? data.expected_revision;
        const workbookDigest = result.workbook_sha256 ?? data.workbook_sha256;
        preview = {payload: {...upload, expected_revision: expectedRevision, workbook_sha256: workbookDigest}};
        apply.disabled = data.ok === false || result.ok === false || result.valid === false ||
          data.can_apply === false || result.can_apply === false || errors.length > 0 ||
          !expectedRevision || !workbookDigest ||
          changes.some(row => row.action === "error" || row.error) || Number(result.error_count ?? data.error_count) > 0;
        outlet.replaceChildren(el("div", {class: "stack"},
          el("div", {class: "metric-grid"}, counts.map(([label, count]) =>
            el("div", {class: "metric-tile"}, el("span", {class: "muted"}, label),
              el("strong", {}, show(count ?? changes.filter(row => (labels[row.action] ?? row.action) === label).length))))),
          errors.length ? el("div", {class: "notice bad", role: "alert"}, el("h4", {}, "校验错误"),
            el("ul", {class: "import-errors"}, errors.map(error => el("li", {},
              typeof error === "string" ? error : [error.sheet, error.row != null ? `第 ${error.row} 行` : null,
                error.message ?? error.error ?? error.reason ?? show(error)].filter(Boolean).join(" · "))))) : null,
          apply.disabled && !errors.length && data.error ? el("p", {class: "notice bad"}, data.error) : null,
          el("h4", {}, "逐行差异"),
          table(["工作表", "行号", "对象", "操作", "修改前", "修改后"], changes.map(row => [
            row.sheet, row.row, row.target, badge(labels[row.action] ?? row.action ?? "未记录",
              row.error || row.action === "error" ? "bad" : row.action === "skip" ? "neutral" : "blue"),
            row.before == null ? null : el("pre", {}, revisionValue(row.before)),
            row.after == null ? null : el("pre", {}, revisionValue(row.after))
          ]), "import-diff")));
      }

      file.addEventListener("change", async () => {
        const request = ++readSequence;
        preview = null;
        apply.disabled = true;
        const selected = file.files[0];
        if (!selected) { outlet.replaceChildren(); return; }
        if (!/\.xlsx$/i.test(selected.name)) {
          outlet.replaceChildren(el("p", {class: "notice bad"}, "请选择 .xlsx 格式的文件"));
          return;
        }
        outlet.replaceChildren(empty("正在读取文件并校验差异…"));
        const current = () => request === readSequence && file.isConnected && dialog.open;
        try {
          const content = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
            reader.onerror = reader.onabort = () => reject(new Error("无法读取所选 Excel 文件"));
            reader.readAsDataURL(selected);
          });
          if (!current()) return;
          const upload = {filename: selected.name, content_base64: content};
          const response = await api(`${prefix}/import/preview`, upload).catch(error => {
            if (Array.isArray(error.payload?.errors)) return {...error.payload, ok: false};
            throw error;
          });
          if (current()) previewView(response, upload);
        } catch (error) {
          if (current()) outlet.replaceChildren(el("p", {class: "notice bad"}, error.message));
        }
      });
      const dialog = showDialog("备份与导入校验", el("div", {class: "stack"},
        el("div", {class: "actions"}, download, badge("全量目录", "blue")),
        el("label", {}, "选择要导入的 Excel 文件", file), outlet), [apply]);
    }

    function regressionDialog() {
      const modes = {sample12: "12 题核心代表集（约 20～40 秒）", full48: "全量 48 题（1 轮）"};
      const picker = select(modes, "sample12");
      const status = el("p", {class: "feedback", role: "status"});
      const results = el("div", {class: "stack"});
      const progress = el("progress", {"aria-label": "回归进度", hidden: true});
      let epoch = 0;
      let timer;
      let active = false;
      const start = action("启动快速回归", () => mutate("start", {
        mode: picker.value, scope: "all", concurrency: 4
      }), "primary");
      const cancel = action("取消运行", () => mutate("cancel", {}), "danger");
      start.disabled = cancel.disabled = true;
      const content = el("div", {class: "stack"}, el("div", {class: "toolbar"},
        el("label", {}, "公开开发集范围", picker), start, cancel), status, progress, results);
      const dialog = showDialog("开发集快速回归", content);
      const open = () => dialog.open && content.isConnected;

      function buttons(loading = false) {
        start.disabled = active || loading;
        cancel.disabled = !active || loading;
        picker.disabled = active || loading;
      }

      function accuracy(value) {
        return Number.isFinite(value) ?
          (value <= 1 ? value * 100 : value).toLocaleString("zh-CN", {maximumFractionDigits: 2}) + "%" : show(value);
      }

      function renderRegression(response) {
        const state = response.state && typeof response.state === "object" ? response.state :
          response.job && typeof response.job === "object" ? response.job : response;
        const phase = String(state.status ?? state.phase ?? state.state ?? "");
        const phaseLabels = {queued: "等待运行", pending: "等待运行", starting: "正在启动", running: "正在运行",
          cancelling: "正在取消", canceling: "正在取消", cancelled: "已取消", canceled: "已取消",
          finished: "已完成", completed: "运行完成", complete: "运行完成", done: "运行完成", success: "运行完成",
          failed: "运行失败", error: "运行失败", idle: "等待启动"};
        active = state.running === true || state.active === true ||
          /^(queued|pending|starting|running|cancelling|canceling)$/.test(phase);
        buttons();
        const finished = state.completed_attempts ?? state.completed_questions ?? state.completed ?? state.processed ??
          state.progress?.completed;
        const total = state.total_attempts ?? state.total_questions ?? state.total ?? state.progress?.total;
        const determinate = Number.isFinite(finished) && total > 0;
        status.className = `feedback${state.error ? " error" : ""}`;
        status.textContent = state.error || [state.status_label ?? phaseLabels[phase] ?? state.message ?? "等待启动",
          determinate ? `${finished} / ${total} 题` : null].filter(Boolean).join(" · ");
        progress.hidden = !active;
        if (determinate) { progress.max = total; progress.value = finished; }
        else progress.removeAttribute("value");

        const report = state.summary ?? state.result ?? state.report ?? response.result ?? state;
        const current = report.current_accuracy ?? report.current_correct_rate ?? report.numeric_accuracy ??
          report.accuracy ?? report.current?.accuracy ?? report.current?.numeric_accuracy;
        const baseline = report.baseline_accuracy ?? report.baseline_correct_rate ??
          report.baseline?.accuracy ?? report.baseline?.numeric_accuracy;
        const delta = report.delta_pp;
        if (current != null || baseline != null || delta != null || Array.isArray(report.changed_questions)) {
          const deltaLabel = Number.isFinite(delta) ? `${delta > 0 ? "+" : ""}${delta.toLocaleString("zh-CN", {
            maximumFractionDigits: 2})} 个百分点` : show(delta);
          const states = {passed: "通过", pass: "通过", correct: "正确", failed: "未通过", fail: "未通过",
            incorrect: "错误", error: "出错", skipped: "跳过", clarified: "已澄清", rejected: "已拒答"};
          const changed = array(report.changed_questions);
          results.replaceChildren(el("div", {class: "metric-grid"}, [
            ["当前全题集正确率", accuracy(current)], ["当前交集正确率", accuracy(report.matched_current_accuracy)],
            ["基线交集正确率", accuracy(baseline)], ["交集百分点变化", deltaLabel]
          ].map(([label, value]) => el("div", {class: "metric-tile"}, el("span", {class: "muted"}, label),
            el("strong", {}, value)))),
          report.matched_count != null ? el("p", {class: "muted"},
            `交集题数 ${report.matched_count} / 当前已评 ${report.total_count} 题`) : null,
          el("h4", {}, "状态发生变化的题目"), changed.length ? table(["题号", "题目", "基线状态", "当前状态", "说明"],
            changed.map(row => {
              const before = row.baseline_passed ?? row.baseline_status ?? row.before_status ?? row.before;
              const after = row.current_passed ?? row.current_status ?? row.after_status ?? row.after;
              return [row.question_id ?? row.id, row.question ?? row.title,
                typeof before === "boolean" ? (before ? "通过" : "未通过") : states[before] ?? before,
                typeof after === "boolean" ? (after ? "通过" : "未通过") : states[after] ?? after,
                row.verification_badge ?? row.message ?? row.reason ?? states[row.status] ?? row.status];
            })) : empty("没有题目状态发生变化"));
        }
      }

      async function poll() {
        const request = ++epoch;
        try {
          const data = await api(`${prefix}/quick-regression/status`);
          if (!open() || request !== epoch) return;
          renderRegression(data);
          if (active) timer = setTimeout(poll, 1000);
        } catch (error) {
          if (!open() || request !== epoch) return;
          status.className = "feedback error";
          status.textContent = error.message;
          buttons();
          if (active) timer = setTimeout(poll, 2000);
        }
      }

      async function mutate(path, payload) {
        clearTimeout(timer);
        ++epoch;
        const previousActive = active;
        buttons(true);
        status.className = "feedback";
        status.textContent = path === "start" ? "正在启动快速回归…" : "正在请求取消…";
        try {
          const data = await api(`${prefix}/quick-regression/${path}`, payload);
          if (!open()) return;
          if (data.ok === false) throw new Error(data.error || "回归任务状态未更新");
          if (path === "start") {
            active = true;
            results.replaceChildren();
          }
          await poll();
        } catch (error) {
          if (!open()) return;
          active = previousActive;
          status.className = "feedback error";
          status.textContent = error.message;
          buttons();
          if (active) timer = setTimeout(poll, 2000);
        }
      }

      dialog.addEventListener("close", () => { clearTimeout(timer); ++epoch; }, {once: true});
      poll();
    }

    function render() {
      navigation.replaceChildren(...menuGroups.map(([group, entries]) => el("section", {class: "metadata-nav-group"},
        el("h3", {}, group), entries.map(([key, label]) => el("button", {
          type: "button", "aria-current": key === menu ? "true" : null,
          onclick: () => goTo(key)
        }, label)))));
      const heading = menus.find(([key]) => key === menu)[1];
      const views = {models: modelsView, metrics: metricsView, enum_dicts: enumsView, knowledge: knowledgeView,
        security: securityView, settings: settingsView, revisions: revisionsView};
      pane.replaceChildren(el("h3", {tabindex: "-1"}, heading), notices, snapshot ? views[menu]() : empty("正在读取元数据目录"));
    }

    tools.replaceChildren(el("a", {class: "button", download: "", href: `${prefix}/export.xlsx?scope=all`}, "导出 Excel"),
      action("备份与导入校验", workbookDialog),
      action("开发集快速回归", regressionDialog), action("库表巡检", qualityDialog));
    renderOverview();
    return {open() { if (!snapshot) render(); load(); }};
  }

  return {mount};
})();
