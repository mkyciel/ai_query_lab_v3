"use strict";

// 仅实现编辑器交互所需的 DOM，由真实编辑器处理渲染、点击和请求。
class Element {
  constructor(tag, attrs = {}, ...children) {
    this.tagName = tag.toUpperCase();
    this.attrs = {...attrs};
    this.value = attrs.value ?? "";
    this.type = attrs.type;
    this.checked = !!attrs.checked;
    this.disabled = !!attrs.disabled;
    this.onclick = attrs.onclick;
    this.children = [];
    this.listeners = new Map();
    this.classList = {add: name => { this.attrs.class = [this.attrs.class, name].filter(Boolean).join(" "); }};
    this.append(...children);
  }
  set value(value) {
    const text = String(value);
    this.inputValue = this.tagName === "INPUT" ? text.replace(/[\r\n]/g, "") : text;
  }
  get value() { return this.inputValue; }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join(""); }
  set textContent(value) { this.replaceChildren(value); }
  get options() { return this.children; }
  get rows() { return this.children; }
  get isConnected() { return true; }
  append(...children) {
    for (const child of children.flat(Infinity).filter(item => item != null)) {
      if (child instanceof Element) child.parent = this;
      this.children.push(child);
    }
  }
  prepend(child) { child.parent = this; this.children.unshift(child); }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  setAttribute(key, value) { this.attrs[key] = value; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(type, fn, {once = false} = {}) {
    this.listeners.set(type, [...(this.listeners.get(type) || []), {fn, once}]);
  }
  close() {
    this.open = false;
    const handlers = this.listeners.get("close") || [];
    this.listeners.set("close", handlers.filter(handler => !handler.once));
    for (const {fn} of handlers) fn();
  }
  closest(tag) {
    if (this.tagName === tag.toUpperCase()) return this;
    return this.parent?.closest(tag);
  }
  *descendants() {
    for (const child of this.children) {
      if (!(child instanceof Element)) continue;
      yield child;
      yield* child.descendants();
    }
  }
  querySelector(selector) {
    const selectors = {
      "input:checked": node => node.tagName === "INPUT" && node.checked,
      ".muted": node => node.attrs.class === "muted"
    };
    return [...this.descendants()].find(selectors[selector]);
  }
}

const el = (tag, attrs, ...children) => new Element(tag, attrs, ...children);
const window = {WorkbenchUI: {
  el, show: value => value ?? "", badge: value => el("span", {}, value), empty: value => el("p", {}, value),
  table: (headers, rows) => el("table", {}, headers, rows),
  fold: (label, content) => el("details", {}, el("summary", {}, label), content),
  pairs: values => el("dl", {}, values)
}};
const document = {getElementById: () => el("div")};
load(arguments[0]);

const aliases = ["甲,乙", "丙、丁", "戊，己"];
const field = {business_name: "类别", description: "旧说明", semantic_role: "dimension",
               status: "active", aliases, enum_dict_id: "sample"};
const snapshot = {
  tables: {
    entries: {name: "记录表", description: "旧表说明", aliases, domain_id: "sample", fields: {category: field}},
    samples: {name: "样本表", description: "样本说明", domain_id: "sample", fields: {}}
  },
  metrics: {metrics: [{metric_id: "sample_count", name: "样本数", metric_type: "atomic", source_table: "entries",
                       aggregation: "COUNT", measure_expr: "*", calculation_notes: "旧备注", aliases}]},
  enums_and_cleaning: {enum_dicts: {sample: {dict_id: "sample", name: "旧字典名", used_by: [],
                                            values: {A: {label: "旧展示名", aliases}}}}, cleaning_rules: []},
  relations: {relations: []},
  pending_review_fields: [],
  domains_and_period: {
    domains: [{domain_id: "sample", name: "样本域"}], metric_domains: [],
    business_period: {start_date: "2025-01-01", end_date: "2025-12-31"}, default_as_of: "2025-12-31"
  }
};

const writes = [];
const root = el("main");
let dialog, impact;
const editor = window.MetadataEditor.mount(root, {
  async api(path, payload) {
    if (path.endsWith("/snapshot?scope=all")) return snapshot;
    if (path.endsWith("/impact")) return impact;
    writes.push({path, payload});
    return {ok: true, target_id: "sample"};
  },
  busy: (_button, work) => work(),
  showDialog(title, content, actions) {
    dialog = el("dialog", {}, content, actions);
    dialog.open = true;
    dialog.title = title;
    return dialog;
  }
});

function expect(actual, expected, message) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    throw Error(`${message}，预期 ${JSON.stringify(expected)}，实际 ${JSON.stringify(actual)}`);
  }
}
function find(container, match, description) {
  const node = [...container.descendants()].find(match);
  if (!node) throw Error(`找不到${description}，页面内容 ${container.textContent}`);
  return node;
}
function click(container, label) {
  const button = find(container, node => node.tagName === "BUTTON" && node.textContent === label, label);
  return button.onclick({currentTarget: button});
}
function input(container, label) {
  return find(container, node => node.attrs["aria-label"] === label, label);
}

async function run(scenario) {
  editor.open();
  await Promise.resolve();
  if (scenario === "field") {
    click(root, "编辑");
    await click(dialog, "保存字段");
    expect(writes.length, 0, "字段无改动时零写入");
    dialog.close();
    click(root, "编辑");
    input(dialog, "口径补充说明（选填）").value = "新说明";
    await click(dialog, "保存字段");
    expect(writes.at(-1)?.payload.patch, {description: "新说明"}, "只提交实际变更的字段属性");
    click(root, "编辑");
    const control = input(dialog, "常用别名");
    expect(control.value, aliases.join("\n"), "含标点的别名按行展示");
    control.value += "\n庚,辛";
    await click(dialog, "保存字段");
    expect(writes.at(-1)?.payload.patch, {aliases: [...aliases, "庚,辛"]}, "按行保存完整别名");
  } else if (scenario === "table") {
    click(root, "编辑表信息");
    input(dialog, "表说明").value = "新表说明";
    await click(dialog, "保存表信息");
    expect(writes.at(-1)?.payload.patch, {description: "新表说明"}, "表说明更新只提交变动");
    click(root, "编辑表信息");
    input(dialog, "常用别名").value += "\n庚、辛";
    await click(dialog, "保存表信息");
    expect(writes.at(-1)?.payload.patch.aliases, [...aliases, "庚、辛"], "保留表别名标点");
  } else if (scenario === "metric") {
    click(root, "指标管理");
    click(root, "编辑 / 试算");
    input(dialog, "计算备注").value = "新备注";
    await click(dialog, "校验并保存");
    expect(writes.at(-1)?.payload.metric_payload.aliases, aliases, "改备注时保留指标别名");
  } else if (scenario === "enum") {
    click(root, "枚举字典");
    input(root, "中文展示名").value = "新展示名";
    await click(root, "保存字典");
    expect(writes.at(-1)?.payload.dict_payload.values.A, {label: "新展示名", aliases}, "改展示名时保留字典别名");
  } else if (scenario === "period") {
    click(root, "基础设置");
    const label = "清空周期并启用自动计算";
    let saving = click(root, label);
    expect(dialog?.title, "确认修改数据周期或观测日", "清空周期前弹出确认");
    expect(writes.length, 0, "确认前零写入");
    click(dialog, "取消");
    await saving;
    expect(writes.length, 0, "取消后零写入");
    saving = click(root, label);
    click(dialog, "确认保存");
    await saving;
    expect(writes.at(-1)?.payload, {business_period: null, confirmed_period_change: true}, "确认后写入");
  } else if (scenario === "domain-impact") {
    impact = {target_id: "sample", summary: "涉及 1 张表", tables: [{table: "samples", name: "样本表"}]};
    click(root, "基础设置");
    await click(root, "查看引用");
    expect(dialog.textContent.includes("样本表"), true, "展示后端返回的表引用");
    click(dialog, "跳转编辑");
    expect(dialog.title, "编辑表信息 · 样本表", "跳转到对应的表");
  } else if (scenario === "field-impact") {
    const ref = "entries.category";
    impact = {target_id: ref, summary: "涉及 2 处引用", field_references: [
      {table: "entries", reference: ref, reason: "表主键"}, {reference: ref, reason: "字段引用枚举字典"}
    ]};
    click(root, "编辑");
    await click(dialog, "影响范围");
    const jumpButtons = () => [...dialog.descendants()].filter(
      node => node.tagName === "BUTTON" && node.textContent === "跳转编辑");
    const [byTable] = jumpButtons();
    expect(jumpButtons().length, 2, "展示两处字段引用");
    byTable.onclick({currentTarget: byTable});
    expect(dialog.title, "编辑表信息 · 记录表", "表级配置进入表编辑");
    dialog.close();
    click(root, "编辑");
    await click(dialog, "影响范围");
    const [, byField] = jumpButtons();
    byField.onclick({currentTarget: byField});
    expect(dialog.title, "编辑字段 · 类别", "字段级配置进入字段编辑");
    input(dialog, "口径补充说明（选填）").value = "跳转后更新";
    await click(dialog, "保存字段");
    expect(writes.at(-1)?.payload.column, "category", "跳转后的字段保留物理列名");
  }
  print("通过");
}

run(arguments[1]).catch(error => { print(String(error), error.stack); quit(1); });
