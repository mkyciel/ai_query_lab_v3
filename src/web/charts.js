"use strict";

window.ResultCharts = (() => {
  const {el} = window.WorkbenchUI;
  const colors = ["#315ae7", "#08867b", "#a25111", "#8248b4", "#ad375d", "#46732d",
    "#267499", "#69543c"];
  const number = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 4});
  const compact = new Intl.NumberFormat("zh-CN", {notation: "compact", maximumFractionDigits: 1});
  const formats = {
    "0.00%": new Intl.NumberFormat("zh-CN", {style: "percent", minimumFractionDigits: 2, maximumFractionDigits: 2}),
    '0.00"%"': new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2}),
    "#,##0.00": new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2}),
    "#,##0": new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 0})
  };

  function svg(name, attributes, content) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const [key, value] of Object.entries(attributes || {})) node.setAttribute(key, value);
    if (content != null) node.textContent = content;
    return node;
  }

  function valueLabel(spec, field, value, withUnit = true) {
    if (!Number.isFinite(value)) return "—";
    const format = spec.unit_formats[field];
    const formatted = (formats[format] || number).format(value);
    if (format === "0.00%") return formatted;
    if (format === '0.00"%"') return formatted + "%";
    return formatted + (withUnit && spec.unit ? " " + spec.unit : "");
  }

  function shorten(value, limit) {
    let width = 0;
    let label = "";
    for (const character of String(value)) {
      width += character.codePointAt(0) > 255 ? 2 : 1;
      if (width > limit) return label + "…";
      label += character;
    }
    return label;
  }

  function caption(x, y, value, attributes, full = value) {
    const node = svg("text", {x, y, ...attributes}, value);
    if (full !== value) node.append(svg("title", {}, full));
    return node;
  }

  function mark(node, text, readout) {
    node.classList.add("chart-mark");
    node.setAttribute("tabindex", "0");
    node.setAttribute("role", "img");
    node.setAttribute("aria-label", text);
    node.append(svg("title", {}, text));
    const show = () => { readout.textContent = text; };
    const reset = () => { readout.textContent = ""; };
    node.addEventListener("pointerenter", show);
    node.addEventListener("pointerleave", () => { if (document.activeElement !== node) reset(); });
    node.addEventListener("focus", show);
    node.addEventListener("blur", reset);
    return node;
  }

  function legend(entries) {
    return el("ul", {class: "chart-legend", "aria-label": "图例"}, entries.map(([label, color, value]) => {
      const swatch = svg("svg", {width: 12, height: 12, viewBox: "0 0 12 12", "aria-hidden": "true"});
      swatch.append(svg("rect", {width: 12, height: 12, rx: 3, fill: color}));
      return el("li", {}, swatch, el("span", {}, label), value ? el("strong", {}, value) : null);
    }));
  }

  function kpis(spec) {
    return el("div", {class: "result-kpis"}, spec.series.map(series => el("div", {class: "result-kpi"},
      el("span", {class: "muted"}, series.name),
      el("strong", {}, valueLabel(spec, series.field, series.values[0])),
      spec.x_labels.length ? el("span", {class: "muted"}, spec.x_labels[0]) : null)));
  }

  function pie(spec, readout) {
    const series = spec.series[0];
    const scale = spec.unit_formats[series.field] === "0.00%" ? 100 : 1;
    const drawing = svg("svg", {class: "chart-pie", viewBox: "0 0 210 210", role: "group", "aria-label": "占比环形图"});
    drawing.append(svg("circle", {cx: 105, cy: 105, r: 76, class: "chart-ring", "stroke-width": 32, fill: "none"}));
    let offset = 0;
    const items = spec.x_labels.map((label, index) => {
      const value = valueLabel(spec, series.field, series.values[index]);
      const share = Math.min(series.values[index] * scale, Math.max(0, 100 - offset));
      const color = colors[index % colors.length];
      if (share > 0) {
        drawing.append(mark(svg("circle", {cx: 105, cy: 105, r: 76, pathLength: 100,
          "stroke-dasharray": `${share} ${100 - share}`, "stroke-dashoffset": -offset,
          "stroke-width": 32, transform: "rotate(-90 105 105)", fill: "none", stroke: color}),
        `${label} · ${value}`, readout));
        offset += share;
      }
      return [label, color, value];
    });
    return el("div", {class: "chart-pie-layout"}, drawing, legend(items));
  }

  function cartesian(spec, readout) {
    const labels = spec.x_labels;
    const series = spec.series;
    const line = spec.chart_type === "line";
    const horizontal = spec.chart_type === "horizontal_bar";
    const values = series.flatMap(item => item.values).filter(Number.isFinite);
    const normalize = values.reduce((largest, value) => Math.max(largest, Math.abs(value)), 0) || 1;
    const range = values.map(value => value / normalize);
    let min = range.reduce((low, value) => Math.min(low, value), line ? Infinity : 0);
    let max = range.reduce((high, value) => Math.max(high, value), line ? -Infinity : 0);
    if (max === min) {
      const center = max;
      min = center === 0 && !line ? 0 : center - .1;
      max = center + .1;
    }
    const width = 960;
    const height = horizontal ? 70 + labels.length * Math.max(32, series.length * 19 + 8) : 325;
    const left = horizontal ? 214 : 82;
    const right = horizontal ? width - 112 : width - 38;
    const top = 32;
    const bottom = height - 56;
    const band = horizontal ? (bottom - top) / labels.length : (right - left) / labels.length;
    const scale = value => (value / normalize - min) / (max - min);
    const axis = value => horizontal ? left + scale(value) * (right - left) : bottom - scale(value) * (bottom - top);
    const position = index => horizontal ? top + band * (index + .5) : left + band * (index + .5);
    const drawing = svg("svg", {class: "chart-cartesian", viewBox: `0 0 ${width} ${height}`, role: "group",
      "aria-label": line ? "折线图" : horizontal ? "横向条形图" : "柱状图"});
    const commonFormat = spec.unit_formats[series[0].field];
    const sharedFormat = series.every(item => spec.unit_formats[item.field] === commonFormat);
    const descriptive = sharedFormat && (commonFormat === "0.00%" || commonFormat === '0.00"%"');
    for (let i = 0; i <= 4; i++) {
      const ratio = i / 4;
      const pixel = horizontal ? left + ratio * (right - left) : bottom - ratio * (bottom - top);
      const value = (min + ratio * (max - min)) * normalize;
      const label = !Number.isFinite(value) ? "" : descriptive ? valueLabel(spec, series[0].field, value, false) :
        Math.abs(value) >= 1e16 || (value !== 0 && Math.abs(value) < 1e-4) ? value.toExponential(1) : compact.format(value);
      drawing.append(svg("line", horizontal ?
        {x1: pixel, y1: top, x2: pixel, y2: bottom, class: "chart-gridline"} :
        {x1: left, y1: pixel, x2: right, y2: pixel, class: "chart-gridline"}));
      drawing.append(horizontal ? caption(pixel, bottom + 20, label, {"text-anchor": "middle"}) :
        caption(left - 10, pixel + 4, label, {"text-anchor": "end"}));
    }
    const stride = horizontal ? 1 : Math.max(1, Math.ceil(78 / band));
    for (const [index, label] of labels.entries()) {
      if (index % stride !== 0) continue;
      drawing.append(horizontal ? caption(left - 12, position(index) + 4, shorten(label, 28),
        {"text-anchor": "end"}, label) :
        caption(position(index), bottom + 20, shorten(label, Math.floor(band * stride / 7) - 1),
          {"text-anchor": "middle"}, label));
    }
    drawing.append(caption(right, height - 10, horizontal ? (spec.unit || "") : spec.x_field,
      {"text-anchor": "end"}));
    if (horizontal || spec.unit) drawing.append(caption(left, 16, horizontal ? spec.x_field : spec.unit));
    const size = Math.min(horizontal ? 14 : 42, band * .74 / series.length);
    const zero = axis(0);
    for (const [index, item] of series.entries()) {
      const color = colors[index % colors.length];
      let path = "";
      let continued = false;
      const marks = [];
      for (const [i, value] of item.values.entries()) {
        if (!Number.isFinite(value)) { continued = false; continue; }
        const text = valueLabel(spec, item.field, value);
        const tip = `${labels[i]} · ${item.name} · ${text}`;
        const point = axis(value);
        if (line) {
          path += `${continued ? "L" : "M"}${position(i)} ${point} `;
          continued = true;
          marks.push(mark(svg("circle", {cx: position(i), cy: point, r: 4.5, fill: color,
            stroke: "#fff", "stroke-width": 1.5}), tip, readout));
          continue;
        }
        const start = position(i) + (index - series.length / 2) * size;
        const distance = Math.max(1, Math.abs(point - zero));
        marks.push(mark(svg("rect", horizontal ?
          {x: Math.min(zero, point), y: start, width: distance, height: Math.max(.5, size - 2), fill: color, rx: 2} :
          {x: start, y: Math.min(zero, point), width: Math.max(.5, size - 2), height: distance, fill: color, rx: 2}),
        tip, readout));
        const short = shorten(text, horizontal ? 16 : 10);
        if (horizontal) {
          const labelWidth = short.length * 7;
          const before = value < 0 && point - left > labelWidth + 8;
          const x = point + (before ? -5 : 5);
          marks.push(caption(x, start + size / 2 + 4, short,
            {"text-anchor": before ? "end" : "start",
              class: !before && value < 0 && distance > labelWidth + 8 ? "chart-value inside" : "chart-value"}, text));
        } else if (size * 1.5 >= short.length * 7) {
          const inside = value < 0 && point + 14 > bottom - 3;
          marks.push(caption(start + size / 2, point + (value < 0 && !inside ? 14 : -6), short,
            {"text-anchor": "middle", class: inside && distance > 18 ? "chart-value inside" : "chart-value"}, text));
        }
      }
      if (line) drawing.append(svg("path", {d: path, fill: "none", stroke: color, "stroke-width": 2.5}));
      drawing.append(...marks);
    }
    return el("div", {class: "chart-plot"}, drawing,
      legend(series.map((item, index) => [item.name, colors[index % colors.length]])));
  }

  function render(spec, columns, displayColumns) {
    if (!spec?.series?.length || spec.unverified_chart_warning) return null;
    const labels = new Map(columns.map((field, index) => [field, displayColumns?.[index]]));
    spec = {...spec, x_field: labels.get(spec.x_field) || spec.x_field,
      series: spec.series.map(series => ({...series, name: labels.get(series.field) || series.name}))};
    if (spec.chart_type === "kpi_card") return kpis(spec);
    if (!["pie", "line", "bar", "horizontal_bar"].includes(spec.chart_type) || !spec.x_labels.length) return null;
    const readout = el("p", {class: "chart-readout", role: "status"});
    const drawing = spec.chart_type === "pie" ? pie(spec, readout) : cartesian(spec, readout);
    return el("div", {class: "result-chart"}, drawing, readout);
  }

  return {render};
})();
