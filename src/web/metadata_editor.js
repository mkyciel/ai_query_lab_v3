"use strict";

window.MetadataEditor = (() => {
  const {el, show, badge, empty, table, fold, pairs} = window.WorkbenchUI;
  const prefix = "/api/v3/metadata";
  const menuGroups = [
    ["核心数据资产", [["pending", "待审字段"], ["tables", "表与字段"], ["enums", "取值与别名"],
      ["cleaning", "脏值清洗"], ["relations", "表关联关系"]]],
    ["指标与口径", [["metrics", "指标管理"], ["synonyms", "同义词组"]]],
    ["策略与知识", [["handbook", "知识库手册"], ["security", "安全与拒答"],
      ["intents", "意图与归因指导"], ["quality", "数据质量规则"], ["domains", "业务域与数据周期"]]],
    ["版本与审计", [["revisions", "版本历史与回滚"]]]
  ];
  const menus = menuGroups.flatMap(([, items]) => items);
  const array = value => Array.isArray(value) ? value : [];
  const normalize = value => String(value ?? "").normalize("NFKC").trim().toLocaleLowerCase("zh-CN");
  const sourceNames = {auto_extracted: "自动提取", manual: "人工修改", auto_direct: "直接采用"};
  const roles = {measure: "度量", dimension: "维度", time: "时间", history_attr: "历史属性", primary_key: "主键"};
  const fieldStatuses = {active: "正常", sensitive: "敏感", deprecated: "废弃"};
  const relationKinds = {foreign_key_1n: "关联键", temporal_scd2: "拉链关系", dws_aggregation: "聚合关系"};
  const fieldSchema = [
    ["business_name", "中文业务名", "required"], ["short_aliases", "短别名", "list"],
    ["semantic_role", "语义角色", roles], ["rollup_parent", "上卷父字段", "nullable"],
    ["status", "使用状态", fieldStatuses], ["sensitive", "敏感保护", "boolean"], ["exposed", "对外开放", "boolean"],
    ["replaced_by", "替代字段", "nullable"],
    ["time_role", "时间角色", {"": "无", business: "业务事件", technical: "技术时间",
      expiry: "失效时间", effective: "生效时间", snapshot: "快照时间"}],
    ["time_grain", "时间粒度", {"": "无", date: "日期", timestamp: "时间戳", month: "月份"}],
    ["time_aliases", "时间别名", "list"], ["clarify_candidate", "可触发澄清", "boolean"],
    ["clarify_note", "澄清说明", "long"], ["description", "字段说明", "long"],
    ["unit_or_enum", "单位或枚举说明"]
  ];
  const tableSchema = [
    ["name", "表中文名", "required"], ["description", "表说明", "long"],
    ["domain_id", "业务域", "nullable"], ["default_time_field", "默认时间字段", "nullable"],
    ["usage_scope", "使用范围", {default: "默认可用", explicit_only: "仅明确指定时使用"}],
    ["source_aliases", "数据源别名", "list"], ["search_aliases", "检索别名", "list"],
    ["notes", "备注", "long"]
  ];
  const validitySchema = [
    ["valid_from", "生效字段", "nullable"], ["valid_to", "失效字段", "nullable"],
    ["from_inclusive", "生效日当天计入", "boolean"], ["to_inclusive", "失效日当天计入", "boolean"],
    ["open_end_null", "失效字段为空表示长期有效", "boolean"], ["active_terms", "表示有效状态的说法", "list"]
  ];
  const cleaningSchema = [
    ["rule_id", "规则编号", "required"], ["table", "目标表", "required"], ["field", "目标字段", "required"],
    ["mode", "清洗类型", {expression: "SQL 表达式", enum_case_map: "标准码映射",
      guidance: "清洗指导", like: "模糊匹配", glob: "通配匹配", regex: "正则匹配",
      trim: "去除首尾空格", lower: "转小写", upper: "转大写"}],
    ["rule", "规则表达式或说明", "long"], ["pattern", "匹配模式", "optional"],
    ["fallback", "兜底处理", "nullable"], ["note", "备注", "long"], ["dirty_examples", "脏值示例", "list"],
    ["query_only_aliases", "问句专用别名", "list"]
  ];
  const metricSchema = [
    ["metric_id", "指标编号", "required"], ["name", "指标名称", "required"],
    ["aliases", "常用别名", "list"], ["domain", "业务域"], ["unit", "单位"],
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
  const relationSchema = [
    ["relation_id", "关系编号", "required"], ["label", "业务说明", "required"],
    ["from_table", "源表", "required"], ["to_table", "目标表", "required"],
    ["cardinality", "基数", {"1:1": "一对一", "1:N": "一对多", "N:1": "多对一", "N:N": "多对多"}],
    ["relation_kind", "关系类型", relationKinds], ["fanout_risk", "扇出风险", "boolean"],
    ["fanout_note", "扇出提示", "long"], ["time_field", "源表时点字段", "nullable"],
    ["join_grain", "关联粒度", "nullable"], ["nullable", "允许空值", "boolean"]
  ];
  const splitList = value => value.split(/[、，,\n]/).map(item => item.trim()).filter(Boolean);
  const fieldKey = (tableName, column) => `${tableName}.${column}`;

  function action(label, onclick, className = "") {
    return el("button", {type: "button", onclick, class: className}, label);
  }

  function select(values, current, emptyLabel) {
    const input = el("select", {});
    if (emptyLabel) input.append(el("option", {value: ""}, emptyLabel));
    for (const [value, label] of Object.entries(values)) input.append(el("option", {value}, label || value));
    if (current != null && !Array.from(input.options).some(option => option.value === String(current))) {
      input.append(el("option", {value: current}, current));
    }
    if (current != null) input.value = current;
    return input;
  }

  function control(spec, value, disabled = false, options = null) {
    const [key, label, type] = spec;
    const required = type === "required" || type === "required_sql";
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
    } else if (["json", "long", "sql", "lines", "required_sql"].includes(type)) {
      input = el("textarea", {...attrs, rows: type === "long" ? 2 : 4});
      input.value = value == null ? "" : type === "json" ? JSON.stringify(value, null, 2) :
        type === "lines" && Array.isArray(value) ? value.join("\n") : value;
    } else {
      input = el("input", {...attrs, type: type === "date" ? "date" : "text"});
      input.value = Array.isArray(value) ? value.join("、") : value ?? "";
    }

    function read() {
      const text = input.value.trim();
      if (type === "boolean") return input.checked;
      if (type === "list") return splitList(text);
      if (type === "lines") return text.split("\n").map(item => item.trim()).filter(Boolean);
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
    let menu = "tables";
    let tableName = "";
    let enumField = "";
    let loadSequence = 0;
    let metricSearch = "";
    let metricDomainFilter = "";
    let metricTypeFilter = "";
    let tableSearch = "";
    let tableDomain = null;
    let tableFieldSearch = "";
    let tableFieldRole = "";
    let tableFieldStatus = "";
    let enumSearch = "";
    let relationSearch = "";
    let cleaningSearch = "";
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
      const activeMetrics = snapshot?.metrics.metrics.filter(metric => !["deprecated", "hidden"].includes(metric.status)).length;
      const items = [
        ["数据表总数", stats?.tables], ["字段总数", stats?.fields],
        ["待审字段数", stats?.pending_review_fields], ["已生效指标数", activeMetrics],
        ["表关联关系数", stats?.relations], ["当前目录版本", snapshot?.revision_id]
      ];
      kpis.replaceChildren(...items.map(([label, value], index) => {
        const pending = index === 2;
        const content = [el("span", {}, label, pending ? el("span", {"aria-hidden": "true"}, " ↗") : null),
          el("strong", {class: index === items.length - 1 ? "overview-version" : null}, show(value))];
        return pending ? el("button", {type: "button", class: "overview-tile overview-link",
          disabled: !snapshot, onclick: () => {
            goTo("pending");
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
      onSaved?.();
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

    function jumpFromImpact(event, type, row) {
      const jump = () => {
        if (type === "field") {
          const key = row.field || row.reference || row.target_id || "";
          const [tableId, column] = key.split(".");
          const target = row.table || tableId;
          if (!snapshot.tables[target]) {
            message("当前目录中找不到引用对象", "error");
            return;
          }
          tableName = target;
          if (row.attribute === "enums") {
            enumField = key;
            enumSearch = "";
            goTo("enums");
          } else {
            tableDomain = null;
            tableSearch = tableFieldSearch = tableFieldRole = tableFieldStatus = "";
            goTo("tables");
            if (row.table) openTableEditorDrawer(target);
            else if (snapshot.tables[target].fields[column]) fieldEditor(target, snapshot.tables[target].fields[column]);
            else message("未找到引用字段，已打开所属表", "error");
          }
          return;
        }
        const options = {
          metric: ["metrics", () => snapshot.metrics.metrics, "metric_id", metricEditor],
          relation: ["relations", () => snapshot.relations.relations, "relation_id", relationEditor],
          cleaning: ["cleaning", () => snapshot.enums_and_cleaning.cleaning_rules, "rule_id", cleaningEditor]
        };
        const [view, entries, key, edit] = options[type];
        const find = () => entries().find(item => item[key] === row[key]);
        goTo(view);
        const target = find();
        if (target) edit(target);
        else message("当前目录中找不到引用对象", "error");
      };
      const dialog = event.currentTarget.closest("dialog");
      if (dialog?.open) {
        dialog.addEventListener("close", jump, {once: true});
        dialog.close();
      } else jump();
    }

    function impactBody(impact) {
      const list = [
        ["相关指标", "metric", impact.metrics, row => row.name || row.metric_id],
        ["关联关系", "relation", impact.relations, row => row.label || row.relation_id],
        ["清洗规则", "cleaning", impact.cleaning_rules, row => row.rule_id],
        ["字段引用", "field", impact.field_references, row => row.field || row.reference || row.table]
      ];
      return el("div", {class: "stack"},
        el("p", {class: "notice blue"}, `${impact.target_id} · ${impact.summary}`),
        list.filter(([, , rows]) => rows?.length).map(([label, type, rows, labelFor]) =>
          fold(label, table(["对象", "引用依据", "操作"], rows.map(row => [
            labelFor(row), row.reason, action("跳转编辑", event => jumpFromImpact(event, type, row))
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

    function fieldRow(tableId, field, review) {
      const column = field.column;
      const id = fieldKey(tableId, column);
      const protectedField = field.is_core_sensitive;
      const stored = fieldDrafts.get(id) || {};
      const fields = fieldSchema.map(spec => {
        const name = spec[0];
        const locked = protectedField && ["status", "sensitive", "exposed"].includes(name);
        const item = control(spec, stored[name] ?? field[name], locked);
        if (Object.hasOwn(stored, name) && stored[name] === null) item.input.value = "";
        const original = locked ? null : control(spec, field[name]).input;
        item.input.addEventListener("input", () => {
          try {
            item.input.setCustomValidity("");
            const patch = {...fieldDrafts.get(id)};
            const changed = item.input.type === "checkbox" ? item.input.checked !== original.checked :
              item.input.value !== original.value;
            if (changed) patch[name] = item.read();
            else delete patch[name];
            if (Object.keys(patch).length) fieldDrafts.set(id, patch);
            else fieldDrafts.delete(id);
          } catch (error) {
            item.input.setCustomValidity(error.message);
            fieldDrafts.set(id, {...fieldDrafts.get(id), [name]: item.input.value});
          }
        });
        return item;
      });

      function fieldPatch() {
        for (const item of fields) if (!item.input.reportValidity()) throw new Error(`请校验字段 ${id} 的${item.label}`);
        return normalizeFieldPatch({...fieldDrafts.get(id)}, field);
      }

      function rowSave(mark) {
        return event => task(event.currentTarget, async () => {
          const patch = fieldPatch();
          if (!mark && !Object.keys(patch).length) { message("该字段没有待保存的修改"); return; }
          const submitted = fieldDrafts.get(id);
          await save("fields/update", {table: tableId, column, patch, mark_reviewed: mark},
            () => { if (fieldDrafts.get(id) === submitted) fieldDrafts.delete(id); });
        });
      }

      const cells = fields.slice(0, 4).map(item => item.input);
      const otherFields = fold("更多属性", el("div", {class: "stack"},
        pairs([["物理类型", field.type], ["允许空值", field.nullable],
          ["默认值", field.default], ["物理主键", field.primary_key]]),
        el("div", {class: "form-grid"}, fields.slice(4).map(item => el("label", {}, item.label, item.input)))));
      return {
        update(mark) { return {table: tableId, column, patch: fieldPatch(), mark_reviewed: mark}; },
        row: el("tr", {class: protectedField ? "is-protected" : null},
          el("td", {}, el("code", {}, review ? id : column), el("div", {class: "actions"},
            badge(sourceNames[field.name_source] || "来源未记载"),
            review ? badge(`不确定度 ${show(field.review_priority)}`, "warn") :
              field.review_status === "pending_review" ? badge("待审", "warn") : null,
            protectedField ? badge("🔒 核心敏感列") : null)),
          ...cells.map(item => el("td", {}, item)),
          el("td", {}, otherFields),
          el("td", {}, el("div", {class: "actions"},
            action(review ? "确认通过" : "保存", rowSave(review), review ? "primary" : ""),
            impactButton("field", id))))
      };
    }

    function fieldGrid(fields, review) {
      const entries = fields.map(field => fieldRow(field.table || tableName, field, review));
      if (!entries.length) return empty(review ? "当前范围内的字段均已审核" : "此表暂无字段");
      const button = action(review ? "批量保存并全部标记已审" : "保存表格改动",
        event => task(event.currentTarget, async () => {
          const updates = entries.map(entry => entry.update(review))
            .filter(update => review || Object.keys(update.patch).length);
          if (!updates.length) { message("表格中没有待保存的修改"); return; }
          const submitted = updates.map(item => {
            const id = fieldKey(item.table, item.column);
            return [id, fieldDrafts.get(id)];
          });
          await save("fields/batch", {updates}, () => {
            for (const [id, draft] of submitted) if (fieldDrafts.get(id) === draft) fieldDrafts.delete(id);
          });
        }), "primary");
      const headings = ["字段与来源", ...fieldSchema.slice(0, 4).map(item => item[1]), "其他属性", "操作"];
      return el("div", {class: "stack"}, el("div", {class: "actions"}, button),
        el("div", {class: "table-scroll metadata-table"}, el("table", {},
          el("thead", {}, el("tr", {}, headings.map(label => el("th", {scope: "col"}, label)))),
          el("tbody", {}, entries.map(item => item.row)))));
    }

    function tableOptions() {
      return Object.fromEntries(Object.entries(snapshot.tables).map(([id, value]) => [id, value.name || id]));
    }

    function fieldOptions(tableId) {
      return Object.fromEntries(Object.entries(snapshot.tables[tableId]?.fields || {}).map(([id, value]) =>
        [id, `${value.business_name || id} · ${id}`]));
    }

    function normalizeFieldPatch(patch, field) {
      if (patch.status === "sensitive" || patch.sensitive === true) {
        return {...patch, status: "sensitive", sensitive: true, exposed: false};
      }
      if (patch.sensitive === false && field.status === "sensitive" && !patch.status) {
        return {...patch, status: "active"};
      }
      return patch;
    }

    function fieldEditor(tableId, field) {
      const column = field.column;
      objectEditor({
        title: `编辑字段 · ${field.business_name || column}`, schema: fieldSchema,
        data: {...field, ...fieldDrafts.get(fieldKey(tableId, column))},
        locked: field.is_core_sensitive ? ["status", "sensitive", "exposed"] : [],
        extra: {prepend: pairs([["所属表", tableId], ["字段", column]])},
        payload: form => ({table: tableId, column,
          patch: normalizeFieldPatch({...fieldDrafts.get(fieldKey(tableId, column)), ...form.read(true)}, field)}),
        impact: note => impactButton("field", fieldKey(tableId, column), note),
        submit: payload => save("fields/update", payload, () => fieldDrafts.delete(fieldKey(tableId, column)))
      });
    }

    function relationshipFields(entry = {}) {
      return controls([["title", "关系标题", "required"], ["fields", "关联字段", "list"],
        ["rule", "说明与判断规则", "long"]], entry);
    }

    function tableConflicts(tableId, sourceAliases, searchAliases, tableLabel) {
      const candidates = new Set([tableId, tableLabel, ...sourceAliases, ...searchAliases].map(normalize).filter(Boolean));
      const conflicts = Object.entries(snapshot.tables).filter(([id]) => id !== tableId).flatMap(([id, other]) => {
        const overlaps = [id, other.name, ...array(other.source_aliases), ...array(other.search_aliases)]
          .filter(name => candidates.has(normalize(name)));
        return overlaps.length ? [`${other.name || id}（${[...new Set(overlaps)].join("、")}）`] : [];
      });
      const byName = new Map(Object.entries(snapshot.tables[tableId]?.fields || {})
        .map(([column, field]) => [normalize(column), normalize(field.business_name)]));
      const fieldConflicts = Object.entries(snapshot.tables).filter(([id]) => id !== tableId).flatMap(([id, other]) =>
        Object.entries(other.fields || {}).filter(([column, field]) => {
          const name = byName.get(normalize(column));
          return name && field.business_name && name !== normalize(field.business_name);
        }).map(([column, field]) => `${column} · ${other.name || id} 称“${field.business_name}”`));
      if (!conflicts.length && !fieldConflicts.length) return null;
      return el("div", {class: "notice warn metadata-conflicts"},
        conflicts.length ? el("p", {}, `跨表名称或别名有重叠 · ${conflicts.join("；")}`) : null,
        fieldConflicts.length ? el("details", {}, el("summary", {}, `跨表同名异称 · ${fieldConflicts.length} 处`),
          el("ul", {class: "trace-items"}, fieldConflicts.map(text => el("li", {}, text)))) : null);
    }

    function openTableEditorDrawer(selected) {
      const data = snapshot.tables[selected];
      if (!data) return;
      const timeChoices = Object.fromEntries(Object.entries(fieldOptions(selected)).filter(([key]) => {
        const field = data.fields[key];
        return !field.sensitive && !field.is_core_sensitive && (!field.status || field.status === "active");
      }));
      const base = controls(tableSchema, data, [], {default_time_field: timeChoices});
      const links = collection("字段关系", "新增字段关系", array(data.field_relationships), relationshipFields);
      const periodFields = {valid_from: fieldOptions(selected), valid_to: fieldOptions(selected)};
      const period = controls(validitySchema, data.validity_interval || {from_inclusive: true}, [], periodFields);
      const read = key => base.items.find(item => item.key === key).read();
      const feedback = el("div", {class: "stack"});
      const status = el("p", {class: "feedback", role: "status"});
      const note = (text, tone = "") => { status.textContent = text; status.className = `feedback ${tone}`; };
      const refreshConflicts = () => {
        const text = base.items.find(item => item.key === "name").input.value;
        const conflict = tableConflicts(selected, read("source_aliases"), read("search_aliases"), text);
        feedback.replaceChildren(...(conflict ? [conflict] : []));
      };
      base.grid.addEventListener("input", refreshConflicts);
      refreshConflicts();
      const content = el("div", {class: "stack"},
        el("section", {class: "meta-section"},
          el("div", {class: "meta-section-head"}, el("h4", {}, "表基础信息"), el("code", {}, selected)),
          base.grid, feedback),
        el("section", {class: "meta-section"},
          el("div", {class: "meta-section-head"}, el("h4", {}, "记录有效期（拉链 / 版本表）")),
          el("p", {class: "meta-hint"}, "适用于按版本或期间生效的表。核对“当前有效”类查询时按这里登记的边界判断。没有有效期的表留空。"),
          period.grid),
        el("details", {class: "meta-section", open: array(data.field_relationships).length > 0},
          el("summary", {}, `字段关系（${array(data.field_relationships).length} 条）`),
          links.view),
        status,
        el("div", {class: "actions end meta-drawer-footer"},
          impactButton("table", selected, note),
          action("保存表信息", event => task(event.currentTarget, async () => {
            const patch = base.read(true);
            if (links.changed()) patch.field_relationships = links.read();
            if (Object.keys(period.read(true)).length) {
              const interval = period.read();
              patch.validity_interval = interval.valid_from || interval.valid_to ? interval : null;
            }
            if (Object.keys(patch).length) {
              await save("tables/update", {table: selected, patch});
              dialog.close();
            } else note("表信息没有待保存的修改");
          }, note), "primary")));
      const dialog = showDialog(`编辑表信息 · ${data.name || selected}`, content, [], "meta-drawer");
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

      function addPage() {
        const limit = pageSize ? Math.min(shown + pageSize, matches.length) : matches.length;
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
            el("code", {}, row.id), row.subtitle ? el("span", {class: "muted"}, row.subtitle) : null),
          el("span", {class: "asset-badges"},
            badge(row.count, "neutral"), row.pending ? badge(`待审 ${row.pending}`, "warn") : null))));
        }
        shown = limit;
        more.hidden = shown >= matches.length;
        count.textContent = shown < matches.length ? `显示 ${shown} / ${matches.length} 项` : `共 ${matches.length} 项`;
      }

      function draw() {
        const keyword = normalize(query);
        matches = rows.filter(row => row.search.includes(keyword) && (!facets || facets.matches(row)));
        shown = 0;
        list.replaceChildren(...(matches.length ? [] : [el("li", {}, empty("没有匹配的目录资产"))]));
        list.scrollTop = 0;
        addPage();
      }

      const search = searchControl(label, query, value => {
        query = value;
        onSearch(value);
        draw();
      });
      draw();
      facets?.group.addEventListener("change", draw);
      return el("aside", {class: "catalog-sidebar", "aria-label": title},
        el("h4", {}, title), search, facets?.group, count, holder, more);
    }

    function tablesView() {
      const domainNames = new Map(array(snapshot.domains_and_period?.domains).map(domain =>
        [domain.domain_id || domain.id, domain.name || domain.domain_id || domain.id]));
      const pendingByTable = new Map();
      for (const field of snapshot.pending_review_fields) {
        pendingByTable.set(field.table, (pendingByTable.get(field.table) || 0) + 1);
      }
      const rows = Object.entries(snapshot.tables).map(([id, entry]) => {
        const name = entry.name || id;
        const domain = entry.domain_id || "";
        const domainName = domainNames.get(domain) || domain || "未划分业务域";
        return {id, name, domain, subtitle: domainName, count: `${Object.keys(entry.fields).length} 个字段`,
          pending: pendingByTable.get(id),
          search: normalize([name, id, domain, domainName, ...array(entry.search_aliases), ...array(entry.source_aliases)].join(" "))};
      });
      if (!snapshot.tables[tableName]) tableName = rows[0]?.id;
      const domains = new Map(rows.map(row => [row.domain, row.subtitle]));
      if (tableDomain !== null && !domains.has(tableDomain)) tableDomain = null;
      const group = el("div", {class: "catalog-facets", role: "group", "aria-label": "按业务域筛选"});
      for (const [id, name] of [[null, "全部业务域"], ...domains]) {
        group.append(el("button", {type: "button", "aria-pressed": String(tableDomain === id),
          onclick: event => {
            tableDomain = id;
            group.querySelector('[aria-pressed="true"]')?.setAttribute("aria-pressed", "false");
            event.currentTarget.setAttribute("aria-pressed", "true");
            group.dispatchEvent(new Event("change"));
          }}, name));
      }
      const detail = el("div", {class: "catalog-detail stack"});
      function drawDetail() {
        const data = snapshot.tables[tableName];
        detail.replaceChildren(data ? tableDetail(tableName, data, domains.get(data.domain_id || "")) : empty("当前目录暂无表"));
      }
      const picker = assetPicker({
        title: "表目录", label: "搜索表名、物理表名、业务域或别名", rows,
        query: tableSearch, onSearch: value => { tableSearch = value; }, current: tableName,
        facets: {group, matches: row => tableDomain === null || tableDomain === row.domain},
        choose: id => {
          tableName = id;
          tableFieldSearch = tableFieldRole = tableFieldStatus = "";
          drawDetail();
        }
      });
      drawDetail();
      return el("div", {class: "catalog-workspace"}, picker, detail);
    }

    function tableDetail(selected, data, domain) {
      const allFields = Object.values(data.fields);
      const indexed = allFields.map(field => ({
        field, search: normalize([field.column, field.business_name, ...array(field.short_aliases),
          ...array(field.time_aliases), field.description].join(" "))
      }));
      const roleOptions = Object.fromEntries([...new Set(allFields.map(field => field.semantic_role).filter(Boolean))]
        .map(role => [role, roles[role] || role]));
      const roleFilter = select(roleOptions, tableFieldRole, "全部语义角色");
      roleFilter.setAttribute("aria-label", "字段语义角色");
      const statusFilter = select({...fieldStatuses, pending_review: "待审字段"}, tableFieldStatus, "全部状态");
      statusFilter.setAttribute("aria-label", "字段使用与审核状态");
      const count = el("span", {class: "meta-count", role: "status"});
      const list = el("div", {class: "stack"});

      function drawFields() {
        const keyword = normalize(tableFieldSearch);
        const visible = indexed.filter(({field, search}) => search.includes(keyword)
          && (!tableFieldRole || field.semantic_role === tableFieldRole)
          && (!tableFieldStatus || (tableFieldStatus === "pending_review" ?
            field.review_status === "pending_review" : (field.status || "active") === tableFieldStatus)));
        count.textContent = `${visible.length} / ${allFields.length} 个字段`;
        list.replaceChildren(visible.length ? table(["字段与中文名", "语义角色与类型", "状态与标签", "操作"],
          visible.map(({field}) => [
            el("div", {class: "asset-label"}, el("strong", {}, field.business_name || field.column),
              el("code", {}, field.column),
              field.short_aliases?.length ? el("span", {class: "meta-hint"}, `别名：${field.short_aliases.join("、")}`) : null),
            el("div", {}, badge(roles[field.semantic_role] || field.semantic_role || "未标注", "blue"),
              el("div", {class: "meta-hint"}, field.type)),
            el("div", {class: "actions"},
              badge(fieldStatuses[field.status] || "正常", field.status === "sensitive" ? "bad" : field.status === "deprecated" ? "warn" : "good"),
              field.review_status === "pending_review" ? badge("待审", "warn") : null,
              field.is_core_sensitive ? badge("核心敏感列", "bad") : null,
              field.clarify_candidate ? badge("可触发澄清", "blue") : null),
            el("div", {class: "actions"}, action("编辑", () => fieldEditor(selected, field)),
              impactButton("field", fieldKey(selected, field.column)))
          ]), "catalog-field-table") : empty("没有匹配筛选条件的字段"));
      }

      const search = searchControl("搜索字段名、物理列名或别名", tableFieldSearch, value => {
        tableFieldSearch = value;
        drawFields();
      });
      roleFilter.addEventListener("change", () => { tableFieldRole = roleFilter.value; drawFields(); });
      statusFilter.addEventListener("change", () => { tableFieldStatus = statusFilter.value; drawFields(); });
      drawFields();
      const validity = data.validity_interval;
      const timeLabel = (current, fallback) => current ? el("code", {}, current) : fallback;
      const period = validity?.valid_from || validity?.valid_to ? el("span", {},
        timeLabel(validity.valid_from, "不限起点"), " 至 ", timeLabel(validity.valid_to, "长期")) : "未登记";
      return el("div", {class: "stack"},
        el("section", {class: "catalog-detail-head stack"},
          el("div", {class: "section-head"},
            el("div", {class: "asset-label"}, el("h4", {}, data.name || selected), el("code", {}, selected)),
            el("div", {class: "actions"},
              action("编辑表信息与有效期", () => openTableEditorDrawer(selected), "primary"),
              impactButton("table", selected, message, "影响分析"))),
          pairs([["业务域", domain], ["默认时间字段", timeLabel(data.default_time_field, "未登记")], ["拉链有效期", period]]),
          data.description ? el("p", {class: "muted"}, data.description) : null),
        el("div", {class: "meta-filter-bar catalog-filters"}, search, roleFilter, statusFilter, count),
        list);
    }

    function enumsView() {
      const maps = snapshot.enums_and_cleaning.enums;
      const rows = Object.entries(snapshot.tables).flatMap(([id, entry]) =>
        Object.entries(entry.fields).filter(([, field]) =>
          !field.is_core_sensitive && !field.sensitive && field.status !== "sensitive")
          .map(([column, field]) => {
            const key = fieldKey(id, column);
            const name = `${entry.name || id} · ${field.business_name || column}`;
            const total = Object.keys(maps[key] || {}).length;
            return {id: key, name, count: `${total} 项取值`, total,
              search: normalize([name, key, ...array(field.short_aliases)].join(" "))};
          })).sort((left, right) => Number(right.total > 0) - Number(left.total > 0));
      const byId = new Map(rows.map(row => [row.id, row]));
      if (!byId.has(enumField)) enumField = rows[0]?.id;
      if (!enumField) return empty("当前目录没有可编辑的字段");
      const detail = el("div", {class: "catalog-detail stack"}, enumDetail(byId.get(enumField)));
      const picker = assetPicker({
        title: "字段目录", label: "搜索表名、字段名、物理名或别名", rows,
        query: enumSearch, onSearch: value => { enumSearch = value; }, current: enumField, pageSize: 80,
        choose: id => {
          enumField = id;
          detail.replaceChildren(enumDetail(byId.get(id)));
        }
      });
      return el("div", {class: "catalog-workspace"}, picker, detail);
    }

    function enumDetail(asset) {
      const [selectedTable, column] = asset.id.split(".");
      const rows = el("tbody", {});
      function addRow(code = "", item = {}) {
        const codeBox = control(["code", "标准码", "required"], code, Boolean(code));
        const label = control(["label", "中文显示名", "required"], item.label);
        const aliases = control(["aliases", "口语别名", "list"], item.aliases);
        const row = el("tr", {}, el("td", {}, codeBox.input), el("td", {}, label.input),
          el("td", {}, aliases.input), el("td", {}, action("移除", () => row.remove(), "danger")));
        row.read = () => [codeBox.read(), {label: label.read(), aliases: aliases.read()}];
        rows.append(row);
        return codeBox.input;
      }
      for (const [code, item] of Object.entries(snapshot.enums_and_cleaning.enums[asset.id] || {})) addRow(code, item);
      return el("div", {class: "stack"},
        el("div", {class: "catalog-detail-head section-head"},
          el("div", {class: "asset-label"}, el("h4", {}, asset.name), el("code", {}, asset.id)),
          badge(asset.count, "blue")),
        el("div", {class: "table-scroll"}, el("table", {},
          el("thead", {}, el("tr", {}, ["标准码", "中文显示名", "口语别名", "操作"]
            .map(text => el("th", {scope: "col"}, text)))), rows)),
        el("div", {class: "actions"}, action("新增取值", () => addRow().focus()),
          action("保存取值与别名", event => task(event.currentTarget, async () => {
            const entries = Array.from(rows.children, row => row.read());
            const map = Object.fromEntries(entries);
            if (Object.keys(map).length !== entries.length) throw new Error("同一字段的标准码不能重复");
            await save("enums/upsert", {table: selectedTable, column, enum_map: map});
          }), "primary"), impactButton("enum", asset.id)));
    }

    function objectEditor({title, schema, data, locked, payload, options, extra, submit,
      preview, impact, previewLabel = "只读试算 SQL"}) {
      const form = controls(schema, data, locked, options);
      const output = el("div", {class: "stack", "aria-live": "polite"});
      const status = el("p", {class: "feedback", role: "status"});
      const note = (text, tone = "") => {
        status.textContent = text;
        status.className = `feedback ${tone}`;
      };
      const content = el("div", {class: "stack"}, extra?.prepend || null, form.grid, extra?.view || null, output, status,
        el("div", {class: "actions end meta-drawer-footer"},
          impact ? impact(note, form) : null,
          preview ? action(previewLabel, event => task(event.currentTarget, async () => {
            const result = await preview(payload(form));
            output.replaceChildren(...[result.sql ? el("pre", {}, result.sql) : null,
              result.value != null ? el("div", {class: "result-value"},
                el("span", {class: "muted"}, "试算结果"), el("div", {class: "big-value"}, show(result.value))) : null].filter(Boolean));
            note(result.message || "只读试算通过", "success");
          }, note)) : null,
          action("校验并保存", event => task(event.currentTarget, async () => {
            await submit(payload(form));
            dialog.close();
          }, note), "primary")));
      content.addEventListener("input", () => { output.replaceChildren(); note(""); });
      const dialog = showDialog(title, content, [], "meta-drawer");
      return form;
    }

    function cleaningEditor(row) {
      const source = row || {mode: "expression"};
      const form = objectEditor({
        title: row ? "编辑清洗规则" : "新增清洗规则",
        schema: cleaningSchema, data: source, locked: row ? ["rule_id"] : [],
        options: {table: tableOptions(), field: fieldOptions(source.table)},
        payload: form => ({rule: {...form.read(true), rule_id: row?.rule_id || form.items[0].read(),
          table: form.items[1].read(), field: form.items[2].read(), mode: form.items[3].read()}}),
        impact: row ? outlet => impactButton("cleaning_rule", row.rule_id, outlet) :
          (outlet, form) => impactButton("field", () => fieldKey(form.items[1].read(), form.items[2].read()), outlet),
        submit: data => save("cleaning/upsert", data),
        preview: data => api(`${prefix}/cleaning/preview`, data), previewLabel: "只读试跑校验"
      });
      const tablePicker = form.items[1].input;
      const fieldPicker = form.items[2].input;
      tablePicker.addEventListener("change", () => {
        fieldPicker.replaceChildren(...select(fieldOptions(tablePicker.value), "", "请选择字段").children);
      });
    }

    function cleaningView() {
      const rules = snapshot.enums_and_cleaning.cleaning_rules;
      const searchBox = el("input", {type: "search", value: cleaningSearch, placeholder: "搜索规则编号、表或字段…"});
      const count = el("span", {class: "meta-count"});
      const holder = el("div", {class: "stack"});
      function draw() {
        const q = normalize(cleaningSearch);
        const rows = q ? rules.filter(row =>
          normalize([row.rule_id, row.table, row.field, row.mode, row.note, row.rule].join(" ")).includes(q)
        ) : rules;
        count.textContent = `共 ${rows.length} / ${rules.length} 条`;
        holder.replaceChildren(rows.length ? table(["规则编号", "目标字段", "类型与说明", "操作"], rows.map(row => [
          el("code", {}, row.rule_id),
          el("code", {}, fieldKey(row.table, row.field)),
          el("div", {}, badge(row.mode || "未标注", "blue"), row.note ? el("div", {class: "meta-hint"}, row.note) : null),
          el("div", {class: "actions"}, action("编辑", () => cleaningEditor(row)),
            impactButton("cleaning_rule", row.rule_id),
            confirmDelete("cleaning_rule", row.rule_id, "cleaning/delete", "rule_id"))
        ])) : empty("没有匹配的清洗规则"));
      }
      searchBox.addEventListener("input", () => { cleaningSearch = searchBox.value; draw(); });
      draw();
      return el("div", {class: "stack"},
        el("div", {class: "meta-filter-bar"}, searchBox, count,
          action("新增清洗规则", () => cleaningEditor(null), "primary")),
        holder);
    }

    function allTimeFieldOptions() {
      const entries = [];
      for (const [tid, tdata] of Object.entries(snapshot.tables)) {
        for (const [col, field] of Object.entries(tdata.fields || {})) {
          if (field.sensitive || field.is_core_sensitive || field.status === "sensitive") continue;
          if (field.semantic_role === "time" || field.time_role || /date|time|month|_at$/i.test(col)) {
            entries.push([`${tid}.${col}`, `${tdata.name || tid} · ${field.business_name || col}（${tid}.${col}）`]);
          }
        }
      }
      return Object.fromEntries(entries);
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
      const domainCtrl = control(["domain", "业务域"], source.domain, false, domainChoices);
      const unitCtrl = control(["unit", "单位"], source.unit);
      const aliasesCtrl = control(["aliases", "常用别名（顿号或逗号分隔）", "list"], source.aliases);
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
      const domainPicker = select(Object.fromEntries(domains.map(d => [d, d])), metricDomainFilter, "全部业务域");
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
        holder.replaceChildren(filtered.length ? table(["指标名称与编号", "业务域与单位", "别名与自动澄清组", "操作"], filtered.map(row => {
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

    function relationEditor(row) {
      const physical = row?.source === "physical_fk";
      const source = row || {cardinality: "N:1", relation_kind: "foreign_key_1n"};
      const interval = source.valid_interval || {};
      let fromTable = source.from_table;
      let toTable = source.to_table;
      const rows = el("div", {class: "stack"});
      function addPair(pair = {}) {
        const from = control(["from_column", "源表关联字段", "required"], pair.from_column,
          physical, fieldOptions(fromTable));
        const to = control(["to_column", "目标表关联字段", "required"], pair.to_column,
          physical, fieldOptions(toTable));
        const line = el("div", {class: "form-grid"}, el("label", {}, from.label, from.input),
          el("label", {}, to.label, to.input), physical ? null :
            el("div", {class: "actions"}, action("移除此列对", () => line.remove(), "danger")));
        line.fields = [from.input, to.input];
        line.read = () => ({from_column: from.read(), to_column: to.read()});
        rows.append(line);
      }
      for (const pair of source.join_columns || [{}]) addPair(pair);
      const extraSchema = [
        ["valid_from", "目标表生效字段", "nullable"], ["valid_to", "目标表失效字段", "nullable"]
      ];
      const targetFields = fieldOptions(toTable);
      const extra = controls(extraSchema, interval, physical ? extraSchema.map(spec => spec[0]) : [],
        {valid_from: targetFields, valid_to: targetFields});
      const form = objectEditor({
        title: physical ? "编辑物理外键说明" : row ? "编辑自建关系" : "新增自建关系",
        schema: relationSchema, data: source, options: {
          from_table: tableOptions(), to_table: tableOptions(), time_field: fieldOptions(fromTable)
        },
        locked: physical ? relationSchema.map(spec => spec[0]).filter(key =>
          !["label", "fanout_note", "fanout_risk"].includes(key)) : row ? ["relation_id"] : [],
        extra: {view: el("div", {class: "stack"}, el("h4", {}, "关联列对"), rows,
          physical ? null : el("div", {class: "actions"}, action("新增列对", () => addPair())),
          el("h4", {}, "拉链生效区间"), extra.grid,
          el("p", {class: "muted"}, "拉链关系需要源表时点字段，以及目标表的生效和失效字段。"))},
        payload: form => {
          const values = {...(row ? form.read(true) : form.read()), relation_id: row?.relation_id || form.items[0].read()};
          if (physical) return {relation_payload: values};
          const {valid_from, valid_to} = extra.read();
          const join_columns = Array.from(rows.children, line => line.read());
          if (!join_columns.length) throw new Error("请填写至少一组关联列");
          return {relation_payload: {...values, join_columns,
            valid_interval: valid_from || valid_to ? {valid_from, valid_to} : null}};
        },
        impact: row ? outlet => impactButton("relation", row.relation_id, outlet) :
          (outlet, form) => impactButton("table", () => form.items[2].read(), outlet),
        submit: data => save("relations/upsert", data)
      });
      function refreshChoices(input, tableId) {
        const values = fieldOptions(tableId);
        const current = input.value;
        input.replaceChildren(...select(values, Object.hasOwn(values, current) ? current : "", "请选择字段").children);
        input.value = Object.hasOwn(values, current) ? current : "";
      }
      form.items[2].input.addEventListener("change", event => {
        fromTable = event.target.value;
        for (const line of rows.children) refreshChoices(line.fields[0], fromTable);
        refreshChoices(form.items.find(item => item.key === "time_field").input, fromTable);
      });
      form.items[3].input.addEventListener("change", event => {
        toTable = event.target.value;
        for (const line of rows.children) refreshChoices(line.fields[1], toTable);
        for (const item of extra.items) refreshChoices(item.input, toTable);
      });
    }

    function relationsView() {
      const all = snapshot.relations.relations;
      const searchBox = el("input", {type: "search", value: relationSearch, placeholder: "搜索关系名、源表或目标表…"});
      const count = el("span", {class: "meta-count"});
      const holder = el("div", {class: "stack"});
      function draw() {
        const q = normalize(relationSearch);
        const rows = q ? all.filter(row =>
          normalize([row.label, row.relation_id, row.from_table, row.to_table, row.relation_kind].join(" ")).includes(q)
        ) : all;
        count.textContent = `共 ${rows.length} / ${all.length} 条关系`;
        holder.replaceChildren(rows.length ? table(["关系", "源表与目标表", "基数", "来源与扇出", "操作"], rows.map(row => {
          const physical = row.source === "physical_fk";
          return [
            el("div", {}, el("strong", {}, row.label), el("div", {}, el("code", {}, row.relation_id))),
            `${row.from_table} → ${row.to_table}`, row.cardinality,
            el("div", {class: "actions"}, badge(physical ? "🔒 物理外键" : "自建关联"),
              row.fanout_risk ? badge("需防扇出", "warn") : null),
            el("div", {class: "actions"}, action("编辑", () => relationEditor(row)),
              impactButton("relation", row.relation_id), physical ? null :
                confirmDelete("relation", row.relation_id, "relations/delete", "relation_id"))
          ];
        })) : empty("没有匹配的关联关系"));
      }
      searchBox.addEventListener("input", () => { relationSearch = searchBox.value; draw(); });
      draw();
      return el("div", {class: "stack"},
        el("div", {class: "meta-filter-bar"}, searchBox, count,
          action("新增关联", () => relationEditor(null), "primary")),
        holder);
    }

    function versionDiff(row) {
      const block = el("details", {class: "trace-block"}, el("summary", {}, "改前与改后"));
      block.addEventListener("toggle", () => {
        if (!block.open || block.childElementCount > 1) return;
        block.append(el("div", {class: "form-grid"}, el("div", {}, el("h4", {}, "改前"), el("pre", {}, show(row.before))),
          el("div", {}, el("h4", {}, "改后"), el("pre", {}, show(row.after)))));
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

    function collectionForm(schema, source, defaults = {}) {
      const form = controls(schema, source || defaults);
      return {grid: form.grid, read: () => ({...source, ...form.read(Boolean(source))})};
    }

    function saveButton(path, read, title = "校验并保存") {
      return action(title, event => task(event.currentTarget, async () => {
        const payload = await read();
        if (payload) await save(path, payload);
        else message("");
      }), "primary");
    }

    function policyView(name, build) {
      const outlet = el("div", {class: "stack"}, empty("正在读取目录设置…"));
      const fallbacks = {
        handbook: snapshot.handbook,
        synonyms: snapshot.policies?.synonym_groups,
        "security-rules": snapshot.policies?.guardrail_rules,
        "intent-examples": snapshot.policies?.intent_examples,
        "attribution-guidance": snapshot.policies?.attribution_guidance,
        "quality-rules": snapshot.policies?.data_quality_rules,
        "domains-and-period": snapshot.domains_and_period
      };
      const retrievable = () => api(`${prefix}/${name}`).catch(error => {
        if (error.status === 404 && fallbacks[name] != null) return fallbacks[name];
        throw error;
      });
      retrievable().then(data => {
        if (outlet.isConnected) outlet.replaceChildren(build(data));
      }).catch(error => {
        if (outlet.isConnected) outlet.replaceChildren(el("p", {class: "notice bad"}, error.message),
          el("div", {class: "actions"}, action("重试", () => outlet.replaceWith(policyView(name, build)))));
      });
      return outlet;
    }

    function handbookView() {
      return policyView("handbook", data => {
        const stored = data.sections ?? data;
        const source = typeof stored === "string" ? Array.from(
          stored.matchAll(/^#{1,6}[ \t]+\[?(DOC-[\w.]+)\]?[ \t]*([^\n]*)\n([\s\S]*?)(?=^#{1,6}[ \t]+\[?DOC-|(?![\s\S]))/gm),
          match => ({doc_id: match[1], title: match[2].trim(), content: match[3].trim()})) : array(stored);
        const filter = el("input", {type: "search", placeholder: "输入章节编号或标题"});
        const sections = collection("手册章节", "新增章节", source, entry => {
          const form = controls([["doc_id", "章节编号（DOC-x.x）", "required"], ["title", "标题", "required"],
            ["content", "正文", "long"]], entry || {});
          const grid = el("div", {class: "stack", "data-handbook-section": ""}, form.grid);
          return {grid, read: () => {
            const values = form.read();
            const docId = values.doc_id.replace(/^\[(.*)\]$/, "$1");
            if (!/^DOC-[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*$/.test(docId)) throw new Error(`章节编号格式有误 · ${docId}`);
            if (!values.content) throw new Error(`请填写 [${docId}] 的正文`);
            return {...entry, ...values, doc_id: docId};
          }};
        });
        filter.addEventListener("input", () => {
          const query = normalize(filter.value);
          for (const node of sections.view.querySelectorAll("[data-handbook-section]")) {
            const [id, title] = node.querySelectorAll("input");
            node.closest(".governance-entry").hidden = !normalize(`${id.value} ${title.value}`).includes(query);
          }
        });
        return el("div", {class: "stack"}, el("label", {}, "查找章节", filter), sections.view,
          el("div", {class: "actions"}, saveButton("handbook", () => {
            const values = sections.read();
            if (new Set(values.map(row => row.doc_id)).size !== values.length) throw new Error("章节编号不能重复");
            return {sections: values};
          }, "保存手册")));
      });
    }

    function synonymsView() {
      return policyView("synonyms", data => {
        const synonyms = collection("词组", "新增词组", array(data.synonym_groups ?? data), entry => {
          const terms = control(["terms", "同一组词语（用逗号或换行分隔）", "lines"], entry?.join("、") ?? "");
          return {grid: el("label", {}, terms.label, terms.input), read: () => splitList(terms.input.value)};
        });
        const alert = el("p", {class: "notice warn", hidden: true, role: "status"});
        function overlap(groups) {
          const counts = new Map();
          for (const group of groups) {
            for (const term of new Set(group.map(normalize))) counts.set(term, (counts.get(term) || 0) + 1);
          }
          return Array.from(counts).filter(([, count]) => count > 1).map(([term]) => term);
        }
        const check = () => {
          const repeats = overlap(synonyms.read());
          alert.hidden = !repeats.length;
          alert.textContent = repeats.length ? `以下词语同时出现在多个词组 · ${repeats.join("、")}` : "";
        };
        synonyms.view.addEventListener("collection-change", check);
        check();
        return el("div", {class: "stack"}, alert, synonyms.view, el("div", {class: "actions"},
          saveButton("synonyms", () => {
            const groups = synonyms.read();
            const keys = groups.map(group => [...new Set(group.map(normalize))].sort());
            if (keys.some(group => group.length < 2)) throw new Error("每组至少填写两个不同的词语");
            if (new Set(keys.map(key => JSON.stringify(key))).size !== keys.length) throw new Error("同义词组不能完全重复");
            return {synonym_groups: groups};
          }, "保存同义词组")));
      });
    }

    function securityView() {
      return policyView("security-rules", data => {
        const guard = data.guardrail_rules ?? data;
        const aliases = control(["sensitive_column_aliases", "敏感字段别名", "list"],
          guard.sensitive_column_aliases ?? guard.sensitive_aliases);
        const extra = control(["blocked_terms", "拦截扩展词", "list"], guard.blocked_terms ?? guard.extra_block_patterns);
        const rules = array(guard.rules ?? guard.security_rules ?? (Array.isArray(guard) ? guard : []));
        const editors = rules.map(rule => {
          const form = controls([["answer_text", "拒答话术", "long"], ["patterns", "拦截扩展词（每行一项）", "lines"]], rule);
          return {form, rule, view: el("section", {class: "governance-entry stack"},
            el("div", {class: "actions"}, el("h4", {}, rule.name || rule.id),
              rule.hard_boundary_summary ? badge("核心规则已锁定", "bad") : null),
            rule.hard_boundary_summary ? el("p", {class: "muted"}, rule.hard_boundary_summary) : null, form.grid)};
        });
        const columns = data.security_baseline?.immutable_sensitive_columns ?? data.immutable_sensitive_columns ??
          data.core_sensitive_columns ?? snapshot.core_sensitive_columns;
        const refusal = control(["refusal_message", "默认拒答话术", "long"],
          guard.refusal_message ?? guard.refusal_text);
        return el("div", {class: "stack"},
          el("div", {class: "notice blue stack"},
            el("div", {class: "actions"}, badge("只读执行已锁定", "blue"), badge("禁止写库已锁定", "bad")),
            el("div", {class: "actions"}, el("strong", {}, "核心敏感列"),
              array(columns).map(column => badge(show(column), "bad")))),
          el("div", {class: "form-grid"},
            el("label", {}, aliases.label, aliases.input),
            !rules.length || Object.hasOwn(guard, "blocked_terms") || Object.hasOwn(guard, "extra_block_patterns") ?
              el("label", {}, extra.label, extra.input) : null,
            !rules.length || Object.hasOwn(guard, "refusal_message") || Object.hasOwn(guard, "refusal_text") ?
              el("label", {class: "wide"}, refusal.label, refusal.input) : null),
          editors.map(entry => entry.view),
          el("div", {class: "actions"}, saveButton("security-rules", () => {
            const patch = {};
            const aliasKey = Object.hasOwn(guard, "sensitive_aliases") ? "sensitive_aliases" : "sensitive_column_aliases";
            patch[aliasKey] = aliases.read();
            if (extra.input.isConnected) {
              patch[Object.hasOwn(guard, "extra_block_patterns") ? "extra_block_patterns" : "blocked_terms"] = extra.read();
            }
            if (refusal.input.isConnected) {
              patch[Object.hasOwn(guard, "refusal_text") ? "refusal_text" : "refusal_message"] = refusal.read();
            }
            patch.rules = editors.map(({form, rule}) => ({...rule, ...form.read(true)}));
            return patch;
          }, "保存安全策略")));
      });
    }

    function intentsView() {
      const names = {data_only: "数据查询", policy_only: "制度问答", hybrid_data_policy: "数据与制度",
        attribution_analysis: "波动归因"};
      const examples = policyView("intent-examples", data => {
        const current = data.intent_examples ?? data;
        const stored = current.examples ?? current;
        const fields = controls(Object.entries(names).map(([id, label]) =>
          [id, `${label}（每行一条例句）`, "lines"]), stored);
        return el("section", {class: "governance-entry stack"}, el("h4", {}, "意图例句"), fields.grid,
          el("div", {class: "actions"}, saveButton("intent-examples", () => {
            const values = fields.read();
            for (const [key, label] of Object.entries(names)) {
              if (!values[key].length) throw new Error(`请填写${label}的例句`);
            }
            return {intent_examples: current.examples ? {...current, examples: {...stored, ...values}} : {...stored, ...values}};
          }, "保存意图例句")));
      });
      const guidance = policyView("attribution-guidance", data => {
        const stored = data.attribution_guidance ?? data.guidance ?? data;
        const field = control(["guidance", "取数指导（每行一项）", Array.isArray(stored) ? "lines" : "long"], stored);
        return el("section", {class: "governance-entry stack"}, el("h4", {}, "归因取数指导"),
          el("label", {}, field.label, field.input),
          el("div", {class: "actions"}, saveButton("attribution-guidance", () => {
            const value = field.read();
            if (!value.length) throw new Error("请填写归因取数指导");
            return {attribution_guidance: value};
          }, "保存归因取数指导")));
      });
      return el("div", {class: "stack"}, examples, guidance);
    }

    function qualityView() {
      return policyView("quality-rules", data => {
        const settings = data.data_quality_rules ?? data.quality_rules ?? data;
        const labels = {physical_schema_drift: "物理结构一致性", primary_key_uniqueness: "主键唯一性",
          foreign_key_integrity: "外键完整性"};
        const systemRules = settings.system_rules || {};
        const system = Object.entries(systemRules).map(([id, rule]) => {
          const box = control([id, rule?.name ?? labels[id] ?? id, "boolean"], rule?.enabled ?? rule);
          return {id, rule, box};
        });
        const custom = collection("自定义质量规则", "新增规则", array(settings.custom_rules), entry =>
          collectionForm([["rule_id", "规则编号", "required"], ["name", "规则名称", "required"],
            ["severity", "严重级别", {warn: "告警", error: "错误"}],
            ["enabled", "启用规则", "boolean"], ["sql", "只读 SQL", "required_sql"], ["description", "规则说明", "long"]],
          entry ? {...entry, severity: entry.severity ?? "warn"} : entry, {enabled: true, severity: "warn"}));
        const result = el("div", {class: "stack", "aria-live": "polite"});
        const run = action("一键运行数据健康体检", event => task(event.currentTarget, async () => {
          result.replaceChildren(empty("正在运行已保存的质量规则…"));
          const response = await api(`${prefix}/quality-rules/run`, {scope: "all"});
          const rows = array(response.results ?? response.checks ?? response);
          result.replaceChildren(table(["规则", "体检结论", "异常行数", "说明"], rows.map(row => [
            row.name ?? row.rule_name ?? row.rule_id,
            row.status_label ?? ((row.passed ?? row.ok) === true ? badge("通过", "good") : (row.passed ?? row.ok) === false ?
              badge("发现异常", "warn") : row.status),
            row.anomaly_count ?? row.invalid_rows ?? row.row_count,
            row.message ?? row.error ?? row.details
          ])));
        }, (text, tone) => {
          if (tone === "error") result.replaceChildren(el("p", {class: "notice bad"}, text));
        }));
        return el("div", {class: "stack"}, el("h4", {}, "系统规则"),
          el("div", {class: "form-grid"}, system.map(({box}) => el("label", {class: "actions"}, box.input, box.label))),
          custom.view,
          el("div", {class: "actions"}, saveButton("quality-rules", () => {
            const rules = custom.read();
            if (new Set(rules.map(rule => rule.rule_id)).size !== rules.length) throw new Error("质量规则编号不能重复");
            return {system_rules: Object.fromEntries(system.map(({id, rule, box}) => [
              id, typeof rule === "object" && rule !== null ? {...rule, enabled: box.read()} : box.read()
            ])), custom_rules: rules};
          }, "保存质量规则"), run), result);
      });
    }

    function domainsView() {
      return policyView("domains-and-period", data => {
        const original = data.business_period || {};
        const startKey = Object.hasOwn(original, "start") ? "start" : "start_date";
        const endKey = Object.hasOwn(original, "end") ? "end" : "end_date";
        const domainKey = Object.hasOwn(data, "business_domains") ? "business_domains" : "domains";
        const domainList = collection("业务域", "新增业务域", array(data[domainKey]), entry => {
          const idKey = Object.hasOwn(entry || {}, "id") && !Object.hasOwn(entry, "domain_id") ? "id" : "domain_id";
          const form = controls([[idKey, "业务域编号", "required"], ["name", "业务域名称", "required"],
            ["color", "标记颜色", "optional"], ["description", "说明", "long"]], entry || {});
          return {grid: el("div", {class: "stack"}, form.grid,
            entry ? el("div", {class: "actions"}, impactButton("domain", entry.domain_id ?? entry.id)) : null),
            read: () => {
              const values = {...entry, ...form.read()};
              if (entry && Object.hasOwn(entry, "id") && Object.hasOwn(entry, "domain_id")) values.id = values.domain_id;
              return values;
            }};
        });
        const metricDomains = control(["metric_domains", "指标业务域（每行一项）", "lines"], data.metric_domains);
        const period = controls([[startKey, "数据起始日", "date"], [endKey, "数据结束日", "date"],
          ["default_as_of", "默认观测日", "date"]],
        {...original, default_as_of: data.default_as_of ?? original.default_as_of});
        return el("div", {class: "stack"}, domainList.view,
          el("label", {}, metricDomains.label, metricDomains.input),
          el("section", {class: "governance-entry stack"}, el("h4", {}, "数据周期与默认观测日"), period.grid),
          el("div", {class: "actions"}, saveButton("domains-and-period", async () => {
            const domains = domainList.read();
            const ids = domains.map(item => item.domain_id ?? item.id);
            if (new Set(ids).size !== ids.length) throw new Error("业务域编号不能重复");
            const values = period.read();
            const changed = Object.keys(period.read(true)).length > 0;
            if (!values[startKey] || !values[endKey] || !values.default_as_of) throw new Error("请填写数据起止日及默认观测日");
            if (values[startKey] > values[endKey]) throw new Error("数据结束日不能早于起始日");
            if (changed && !await confirmChange("确认修改数据周期", el("p", {class: "notice warn"},
              "修改数据周期与观测日将影响相对时间换算及评测基准结果，确认继续保存？"), "确认继续保存")) return null;
            return {[domainKey]: domains, metric_domains: metricDomains.read(),
              business_period: {...original, [startKey]: values[startKey], [endKey]: values[endKey]},
              default_as_of: values.default_as_of, ...(changed ? {confirmed_period_change: true} : {})};
          }, "保存业务域与数据周期")));
      });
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
            row.before == null ? null : el("pre", {}, show(row.before)),
            row.after == null ? null : el("pre", {}, show(row.after))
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
        }, label, key === "pending" && snapshot ? badge(show(snapshot.pending_review_fields.length), "warn") : null)))));
      const heading = menus.find(([key]) => key === menu)[1];
      const views = {pending: () => fieldGrid(snapshot.pending_review_fields, true), tables: tablesView,
        enums: enumsView, cleaning: cleaningView, metrics: metricsView, relations: relationsView,
        handbook: handbookView, synonyms: synonymsView, security: securityView, intents: intentsView,
        quality: qualityView, domains: domainsView, revisions: revisionsView};
      pane.replaceChildren(el("h3", {tabindex: "-1"}, heading), notices, snapshot ? views[menu]() : empty("正在读取元数据目录"));
    }

    tools.replaceChildren(el("a", {class: "button", download: "", href: `${prefix}/export.xlsx?scope=all`}, "导出 Excel"),
      action("备份与导入校验", workbookDialog),
      action("开发集快速回归", regressionDialog));
    renderOverview();
    return {open() { if (!snapshot) render(); load(); }};
  }

  return {mount};
})();
