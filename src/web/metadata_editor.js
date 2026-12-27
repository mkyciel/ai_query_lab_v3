"use strict";

window.MetadataEditor = (() => {
  const {el, show, badge, empty, table, fold, pairs} = window.WorkbenchUI;
  const prefix = "/api/v3/metadata";
  const menus = [
    ["pending", "待 PM 审核字段"], ["tables", "表与字段目录"], ["enums", "字段取值与别名"],
    ["cleaning", "脏数据清洗规则"], ["metrics", "指标管理"], ["relations", "表关联关系"],
    ["revisions", "改动记录与恢复"]
  ];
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
    ["default_time_field", "默认时间字段", "nullable"], ["usage_scope", "使用范围"],
    ["source_aliases", "数据源别名", "list"], ["search_aliases", "检索别名", "list"]
  ];
  const cleaningSchema = [
    ["rule_id", "规则编号", "required"], ["table", "目标表", "required"], ["field", "目标字段", "required"],
    ["mode", "清洗类型", {expression: "SQL 表达式", enum_case_map: "标准码映射",
      guidance: "清洗指导", like: "模糊匹配", glob: "通配匹配", regex: "正则匹配",
      trim: "去除首尾空格", lower: "转小写", upper: "转大写"}],
    ["rule", "规则表达式或说明", "long"], ["pattern", "匹配模式", "optional"],
    ["fallback", "兜底处理", "nullable"], ["note", "备注", "long"], ["dirty_examples", "脏值示例", "list"]
  ];
  const metricSchema = [
    ["metric_id", "指标编号", "required"], ["name", "指标名称", "required"],
    ["aliases", "别名", "list"], ["domain", "业务域"], ["department_owner", "归属部门"],
    ["unit", "单位"], ["answer_type", "答案类型", {scalar_number: "数值", scalar_rate: "比率"}],
    ["metric_type", "指标类型", {atomic: "原子指标", composite: "复合指标"}],
    ["is_default", "默认口径", "boolean"], ["conflict_group", "口径冲突分组", "nullable"],
    ["conflict_group_description", "新冲突分组说明", "optional"], ["business_definition", "业务定义", "long"],
    ["calculation_notes", "计算备注", "long"], ["default_time_field", "默认时间字段", "nullable"],
    ["as_of_mode", "观测日方式", {current_only: "当前口径", point_in_time: "历史时点"}],
    ["primary_tables", "主表列表", "list"], ["source_table", "聚合源表", "nullable"],
    ["compose_mode", "复合方式", {"": "普通聚合", ratio: "分子除以分母",
      formula: "复合公式", custom_sql: "自定义 SQL"}],
    ["aggregation", "聚合方式", {"": "无", COUNT: "计数", COUNT_DISTINCT: "去重计数",
      SUM: "求和", AVG: "平均", MIN: "最小值", MAX: "最大值"}],
    ["measure_expr", "度量表达式", "nullable"], ["base_where", "固定过滤条件（每行一项）", "lines"],
    ["custom_sql", "自定义只读 SQL", "sql"], ["numerator_id", "分子指标", "nullable"],
    ["denominator_id", "分母指标", "nullable"], ["formula", "复合公式", "nullable"],
    ["depends_on", "依赖指标编号", "list"], ["spans_entities", "跨实体计算", "boolean"],
    ["snapshot_config", "快照配置（JSON）", "json"], ["linked_dimensions", "关联维度（JSON）", "json"]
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
    const attrs = {"aria-label": label, disabled, required: type === "required"};
    let input;
    if (options || type && typeof type === "object") {
      input = select(options || type, value ?? "", options ? "请选择" : null);
      input.disabled = disabled;
      input.required = attrs.required;
      input.setAttribute("aria-label", label);
    } else if (type === "boolean") {
      input = el("input", {...attrs, type: "checkbox"});
      input.checked = value === true;
    } else if (["json", "long", "sql", "lines"].includes(type)) {
      input = el("textarea", {...attrs, rows: type === "long" ? 2 : 4});
      input.value = value == null ? "" : type === "json" ? JSON.stringify(value, null, 2) :
        type === "lines" && Array.isArray(value) ? value.join("\n") : value;
    } else {
      input = el("input", {...attrs, type: "text"});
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
      if (type === "required" && !text) throw new Error(`请填写${label}`);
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
    const scope = document.getElementById("metadata-scope");
    const version = document.getElementById("metadata-version");
    const navigation = el("nav", {class: "card metadata-nav", "aria-label": "元数据分类"});
    const pane = el("section", {class: "card stack", "aria-label": "目录管理"});
    root.append(navigation, pane);
    let snapshot;
    let menu = "pending";
    let tableName = "";
    let enumField = "";
    let loadSequence = 0;
    const fieldDrafts = new Map();
    const notices = el("p", {class: "feedback", role: "status"});

    function message(text, tone = "") {
      notices.textContent = text;
      notices.className = `feedback ${tone}`;
    }

    async function load() {
      const sequence = ++loadSequence;
      try {
        const result = await api(`${prefix}/snapshot?scope=${scope.value}`);
        if (sequence !== loadSequence) return;
        snapshot = result;
        version.textContent = `${snapshot.catalog_stats.tables} 张表 · ${snapshot.catalog_stats.fields} 个字段 · 当前版本 ${snapshot.revision_id}`;
        render();
      } catch (error) {
        if (sequence === loadSequence) message(error.message, "error");
      }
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

    function impactBody(impact) {
      const list = [
        ["相关指标", impact.metrics, row => [row.name || row.metric_id, row.reason]],
        ["关联关系", impact.relations, row => [row.label || row.relation_id, row.reason]],
        ["清洗规则", impact.cleaning_rules, row => [row.rule_id, row.reason]],
        ["字段引用", impact.field_references, row => [row.reference, row.reason]]
      ];
      return el("div", {class: "stack"},
        el("p", {class: "notice blue"}, `${impact.target_id} · ${impact.summary}`),
        list.filter(([, rows]) => rows?.length).map(([label, rows, fn]) =>
          fold(label, table(["对象", "引用依据"], rows.map(fn)))));
    }

    function impactButton(type, id, outlet = message) {
      const button = action("影响范围", event => task(event.currentTarget, async () => {
        const target = typeof id === "function" ? id() : id;
        const impact = await impactType(type, target);
        outlet("");
        showDialog("影响范围", impactBody(impact));
      }, outlet));
      button.setAttribute("aria-label", "查看影响范围");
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
        const patch = {...fieldDrafts.get(id)};
        if (patch.status === "sensitive" || patch.sensitive === true) {
          patch.status = "sensitive";
          patch.sensitive = true;
          patch.exposed = false;
        } else if (patch.sensitive === false && field.status === "sensitive" && !patch.status) {
          patch.status = "active";
        }
        return patch;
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

    function tablesView() {
      const available = tableOptions();
      if (!Object.hasOwn(available, tableName)) tableName = Object.keys(available)[0];
      const data = snapshot.tables[tableName];
      if (!data) return empty("当前范围暂无表");
      const picker = select(available, tableName);
      picker.addEventListener("change", () => { tableName = picker.value; render(); });
      const base = controls(tableSchema, data, [], {default_time_field: fieldOptions(tableName)});
      return el("div", {class: "stack"},
        el("label", {}, "选择表", picker),
        fold("表基础说明与别名", el("div", {class: "stack"}, base.grid,
          el("div", {class: "actions"},
            action("保存表信息", event => task(event.currentTarget, async () => {
              const patch = base.read(true);
              if (Object.keys(patch).length) await save("tables/update", {table: tableName, patch});
              else message("表信息没有待保存的修改");
            }), "primary"), impactButton("table", tableName)))),
        fieldGrid(Object.values(data.fields), false));
    }

    function enumsView() {
      const available = Object.fromEntries(Object.entries(snapshot.tables).flatMap(([id, entry]) =>
        Object.entries(entry.fields).filter(([, field]) =>
          !field.is_core_sensitive && !field.sensitive && field.status !== "sensitive")
          .map(([column, field]) => [fieldKey(id, column), `${entry.name} · ${field.business_name || column}`])));
      if (!Object.hasOwn(available, enumField)) {
        enumField = Object.keys(snapshot.enums_and_cleaning.enums).find(key => Object.hasOwn(available, key))
          || Object.keys(available)[0];
      }
      if (!enumField) return empty("当前范围没有可编辑的字段");
      const [selectedTable, column] = enumField.split(".");
      const picker = select(available, enumField);
      picker.addEventListener("change", () => { enumField = picker.value; render(); });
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
      for (const [code, item] of Object.entries(snapshot.enums_and_cleaning.enums[enumField] || {})) addRow(code, item);
      return el("div", {class: "stack"}, el("label", {}, "选择字段", picker),
        el("div", {class: "table-scroll"}, el("table", {},
          el("thead", {}, el("tr", {}, ["标准码", "中文显示名", "口语别名", "操作"]
            .map(text => el("th", {scope: "col"}, text)))), rows)),
        el("div", {class: "actions"}, action("新增取值", () => addRow().focus()),
          action("保存取值与别名", event => task(event.currentTarget, async () => {
            const entries = Array.from(rows.children, row => row.read());
            const map = Object.fromEntries(entries);
            if (Object.keys(map).length !== entries.length) throw new Error("同一字段的标准码不能重复");
            await save("enums/upsert", {table: selectedTable, column, enum_map: map});
          }), "primary"), impactButton("enum", enumField)));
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
        el("div", {class: "actions end"},
          impact ? impact(note, form) : null,
          preview ? action(previewLabel, event => task(event.currentTarget, async () => {
            const result = await preview(payload(form));
            output.replaceChildren(result.sql ? el("pre", {}, result.sql) : null,
              result.value != null ? el("div", {class: "result-value"},
                el("span", {class: "muted"}, "试算结果"), el("div", {class: "big-value"}, show(result.value))) : null);
            note(result.message || "只读试算通过", "success");
          }, note)) : null,
          action("校验并保存", event => task(event.currentTarget, async () => {
            await submit(payload(form));
            dialog.close();
          }, note), "primary")));
      content.addEventListener("input", () => { output.replaceChildren(); note(""); });
      const dialog = showDialog(title, content);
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
      return el("div", {class: "stack"},
        el("div", {class: "actions"}, action("新增清洗规则", () => cleaningEditor(null), "primary")),
        table(["规则编号", "目标字段", "规则与说明", "操作"], rules.map(row => [
          row.rule_id, fieldKey(row.table, row.field), fold("查看规则", el("pre", {}, show(row))),
          el("div", {class: "actions"}, action("编辑", () => cleaningEditor(row)),
            impactButton("cleaning_rule", row.rule_id),
            confirmDelete("cleaning_rule", row.rule_id, "cleaning/delete", "rule_id"))
        ])));
    }

    function metricEditor(row) {
      const source = row || {metric_type: "atomic", answer_type: "scalar_number",
        as_of_mode: "current_only", aggregation: "COUNT", is_default: false, aliases: []};
      objectEditor({
        title: row ? "编辑指标" : "新增指标", schema: metricSchema, data: source,
        locked: row ? ["metric_id"] : [], options: {source_table: tableOptions()},
        payload: form => ({metric_payload: {...(row ? form.read(true) : form.read()),
          metric_id: row?.metric_id || form.items[0].read()}}),
        preview: data => api(`${prefix}/metrics/preview`, data), submit: data => save("metrics/upsert", data),
        impact: row ? outlet => impactButton("metric", row.metric_id, outlet) :
          (outlet, form) => impactButton("table", () => form.items.find(item => item.key === "source_table").read() ||
            form.items.find(item => item.key === "primary_tables").read()[0], outlet)
      });
    }

    function metricsView() {
      const rows = snapshot.metrics.metrics;
      const groups = snapshot.metrics.conflict_groups || {};
      return el("div", {class: "stack"},
        el("div", {class: "actions"}, action("新增指标", () => metricEditor(null), "primary")),
        table(["指标", "口径与冲突分组", "单位", "操作"], rows.map(row => [
          el("div", {}, el("strong", {}, row.name), el("div", {}, el("code", {}, row.metric_id))),
          el("div", {class: "actions"}, row.is_default ? badge("默认口径", "good") : null,
            row.conflict_group ? badge(typeof groups[row.conflict_group] === "string" ?
              groups[row.conflict_group] : row.conflict_group, "warn") : null),
          row.unit,
          el("div", {class: "actions"}, action("编辑或试算", () => metricEditor(row)),
            impactButton("metric", row.metric_id), confirmDelete("metric", row.metric_id, "metrics/delete", "metric_id"))
        ])));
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
      return el("div", {class: "stack"},
        el("div", {class: "actions"}, action("新增关联", () => relationEditor(null), "primary")),
        table(["关系", "源表与目标表", "基数", "来源与扇出", "操作"],
          snapshot.relations.relations.map(row => {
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
          })));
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

    function render() {
      navigation.replaceChildren(...menus.map(([key, label]) => el("button", {
        type: "button", "aria-current": key === menu ? "true" : null,
        onclick: () => { menu = key; message(""); render(); }
      }, label, key === "pending" && snapshot ? badge(show(snapshot.pending_review_fields.length), "warn") : null)));
      const heading = menus.find(([key]) => key === menu)[1];
      const views = {pending: () => fieldGrid(snapshot.pending_review_fields, true), tables: tablesView,
        enums: enumsView, cleaning: cleaningView, metrics: metricsView, relations: relationsView, revisions: revisionsView};
      pane.replaceChildren(el("h3", {}, heading), notices, snapshot ? views[menu]() : empty("正在读取元数据目录"));
    }

    scope.addEventListener("change", () => { message(""); load(); });
    return {open() { if (!snapshot) render(); load(); }};
  }

  return {mount};
})();
