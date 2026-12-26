// The page. It asks this computer for /api/report and draws it; names go in as text, never as HTML.

const PARTS = {
  model: ["Model: thinking, writing, no recorded step", "k0"],
  shell: ["Shell commands", "k1"],
  tests: ["Tests and lint", "k2"],
  tools: ["File and other tools", "k3"],
  subagents: ["Waiting for subagents", "k4"],
  waiting: ["Waiting: loops, background work, CI, limits", "k5"],
  you: ["Questions open to you", "k6"],
  other: ["Queue and compaction", "rest"],
};
const KINDS = {
  input: ["Input, not cached", "k0"],
  cache_read: ["Context read from the cache", "k1"],
  cache_write: ["Context written to the cache", "k2"],
  output: ["Output, with thinking", "k3"],
};
const TABS = ["overview", "tasks", "limits", "findings"];
const WINDOWS = { "5h": "5 hours", weekly: "Week" };
const REFRESH_MS = 60_000;
const $ = (id) => document.getElementById(id);
const state = { tab: "overview", days: 7, project: null, sort: "task_s", report: null, shown: "" };

// Elements

function el(name, attributes = {}, ...children) {
  const node = document.createElement(name);
  for (const [key, value] of Object.entries(attributes)) {
    if (key === "class") node.className = value;
    else if (value !== undefined && value !== null && value !== false) node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

function svg(name, attributes = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

function withTip(node, value, label) {
  const show = (event) => {
    const box = $("tooltip");
    box.replaceChildren(el("b", {}, value), el("div", { class: "muted" }, label));
    box.hidden = false;
    const at = node.getBoundingClientRect();
    const x = event.type === "focus" ? at.left + at.width / 2 : event.clientX;
    const y = event.type === "focus" ? at.top : event.clientY;
    const { offsetWidth: width, offsetHeight: height } = box;
    box.style.left = `${Math.max(8, Math.min(x + 12, innerWidth - width - 8))}px`;
    box.style.top = `${y - height - 12 < 8 ? y + 18 : y - height - 12}px`;
  };
  const hide = () => ($("tooltip").hidden = true);
  node.addEventListener("pointermove", show);
  node.addEventListener("focus", show);
  node.addEventListener("pointerleave", hide);
  node.addEventListener("blur", hide);
  return node;
}

// Numbers

const compactNumber = new Intl.NumberFormat("en", { notation: "compact", maximumSignificantDigits: 3 });
const wholeNumber = new Intl.NumberFormat("en", { maximumFractionDigits: 0 });
const tokens = (value) => compactNumber.format(value);
const whole = (value) => wholeNumber.format(value);
const percent = (share) => (share > 0 && share < 0.01 ? "<1%" : `${Math.round(100 * share)}%`);

function money(value) {
  if (!value) return "$0";
  if (value < 0.01) return "<$0.01";
  return value < 100 ? `$${value.toFixed(2)}` : `$${wholeNumber.format(value)}`;
}

function time(seconds) {
  if (!seconds) return "0";
  if (seconds < 60) return `${Math.round(seconds)} s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  return seconds < 360_000 ? `${(seconds / 3600).toFixed(1)} h` : `${wholeNumber.format(seconds / 3600)} h`;
}

const cost = (row) => (row.unpriced && !row.cost ? "no price" : `${money(row.cost)}${row.unpriced ? "+" : ""}`);
const dayName = (day, options = { day: "numeric", month: "short" }) =>
  new Date(`${day}T12:00:00`).toLocaleDateString("en-GB", options);
const moment = (text) =>
  new Date(text).toLocaleString("en-GB", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

// Pieces

function table(columns, rows) {
  const kind = (column) => (column.num ? "num" : column.class);
  return el(
    "div",
    { class: "scroll" },
    el(
      "table",
      {},
      el("thead", {}, el("tr", {}, columns.map((c) => el("th", { class: kind(c), scope: "col" }, c.name)))),
      el("tbody", {}, rows.map((row) => el("tr", {}, columns.map((c) => el("td", { class: kind(c) }, c.cell(row)))))),
    ),
  );
}

function meter(value, most) {
  const bar = el("i");
  bar.style.width = `${most ? (100 * value) / most : 0}%`;
  return value ? bar : "";
}

/** A bar of parts: {name, value, text, color}. `whole` is what the full width stands for. */
function stack(parts, { whole: total, tall = false, track = false } = {}) {
  const sum = parts.reduce((all, part) => all + part.value, 0);
  const full = total ?? sum;
  const label = parts.filter((part) => part.value).map((part) => `${part.name}: ${part.text}`).join(", ");
  const bar = el("div", { class: `stack${tall ? " tall" : ""}${track ? " track" : ""}`, role: "img", "aria-label": label });
  for (const part of parts) {
    if (!part.value) continue;
    const block = el("span", { class: part.color });
    block.style.flex = track ? `0 0 calc(${(100 * part.value) / full}% - 2px)` : `${part.value} 0 0`;
    bar.append(withTip(block, part.text, part.name));
  }
  return bar;
}

/** The names behind the colours, with the share of each when the parts have values. */
function legend(parts) {
  const sum = parts.reduce((all, part) => all + part.value, 0);
  const entry = (part) => [el("span", { class: `swatch ${part.color}` }), part.name, sum ? el("b", {}, ` ${percent(part.value / sum)}`) : null];
  return el("ul", { class: "legend" }, parts.map((part) => el("li", {}, entry(part))));
}

function niceStep(most) {
  const raw = most / 3;
  const size = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 2.5, 5, 10].map((factor) => factor * size).find((step) => step >= raw);
}

function columnChart(rows, value, text, tick) {
  const holder = el("div", { class: "chart" });
  const draw = () => {
    const width = Math.max(holder.clientWidth, 240);
    const [height, left, top, bottom] = [180, 44, 8, 24];
    const most = Math.max(...rows.map(value));
    const step = most ? niceStep(most) : 1;
    const ceiling = most ? Math.ceil(most / step) * step : 1;
    const y = (amount) => top + (height - top - bottom) * (1 - amount / ceiling);
    const slot = (width - left) / rows.length;
    const thick = Math.min(24, Math.max(2, slot - 2));
    const chart = svg("svg", { height, viewBox: `0 0 ${width} ${height}`, role: "group" });
    for (let amount = 0; most && amount <= ceiling + step / 100; amount += step) {
      chart.append(svg("line", { x1: left, x2: width, y1: y(amount), y2: y(amount), class: amount ? "grid" : "base" }));
      chart.append(svg("text", { x: left - 8, y: y(amount) + 4, "text-anchor": "end" }, tick(amount)));
    }
    const every = Math.ceil(56 / slot);
    rows.forEach((row, index) => {
      const x = left + index * slot + (slot - thick) / 2;
      const [start, end] = [y(0), y(value(row))];
      const round = Math.min(4, thick / 2, start - end);
      const shape = `M${x},${start}V${end + round}q0,${-round} ${round},${-round}h${thick - 2 * round}q${round},0 ${round},${round}V${start}Z`;
      const day = svg("g", { class: "day", tabindex: 0, role: "img", "aria-label": `${dayName(row.day)}: ${text(row)}` });
      if (value(row)) day.append(svg("path", { d: shape, class: "bar" }));
      day.append(svg("rect", { x: left + index * slot, y: top, width: slot, height: height - top - bottom, class: "hit" }));
      chart.append(withTip(day, text(row), dayName(row.day, { weekday: "long", day: "numeric", month: "long" })));
      if ((rows.length - 1 - index) % every === 0) {
        const anchor = index === rows.length - 1 && slot < 40 ? ["end", x + thick] : ["middle", x + thick / 2];
        chart.append(svg("text", { x: anchor[1], y: height - 6, "text-anchor": anchor[0] }, dayName(row.day)));
      }
    });
    holder.replaceChildren(chart);
  };
  new ResizeObserver(draw).observe(holder);
  return holder;
}

function tile(label, value, now, before, note) {
  let delta = note ?? "";
  if (before && state.report.days > 1) {
    const change = now / before - 1;
    const size = Math.abs(change) >= 9.995 ? "over 10 times" : `${change >= 0 ? "+" : "−"}${Math.round(100 * Math.abs(change))}%`;
    delta = `${size} vs the ${state.report.days} days before`;
  }
  return el("div", { class: "tile" }, el("div", { class: "label" }, label), el("div", { class: "value" }, value), el("div", { class: "delta" }, delta));
}

const card = (title, note, ...children) =>
  el("section", { class: "card" }, el("h2", {}, title), note ? el("p", { class: "muted" }, note) : null, ...children);
const empty = (text) => el("p", { class: "empty" }, text);

// Views

function overview(report) {
  const { totals, previous } = report;
  if (!totals.requests && !totals.runs) return [empty("Nothing was used in this range.")];
  const tiles = [
    tile("Cost at API prices", cost(totals), totals.cost, previous?.cost),
    tile("Tokens", tokens(totals.tokens), totals.tokens, previous?.tokens, `${whole(totals.requests)} requests`),
  ];
  if (report.has_t3) {
    tiles.unshift(
      tile("Agent time", time(totals.agent_s), totals.agent_s, previous?.agent_s, "all agents added up"),
      tile("Task time", time(totals.task_s), totals.task_s, previous?.task_s, "parallel work counted once"),
    );
    tiles.push(tile("Tasks", whole(totals.tasks), totals.tasks, previous?.tasks, `${whole(totals.runs)} runs`));
  }
  if (totals.sessions || !report.has_t3) {
    tiles.push(tile(report.has_t3 ? "Sessions outside T3 Code" : "Sessions", whole(totals.sessions), totals.sessions, previous?.sessions));
  }
  const page = [el("div", { class: "tiles" }, tiles)];
  if (report.days > 1) page.push(...dailyCharts(report));
  const parts = report.time_parts.map((row) => part(PARTS[row.part], row.seconds, time(row.seconds)));
  if (totals.agent_s) {
    const note = `Every second of ${time(totals.agent_s)} of runs is in one part. Between runs, main threads waited another ${time(report.between)} for their own work.`;
    page.push(card("Where the agent time went", note, stack(parts, { tall: true }), legend(parts.filter((p) => p.value)), partTable("Part", parts, "Time")));
  }
  page.push(projectsCard(report));
  const kinds = report.token_kinds.map((row) => ({ ...part(KINDS[row.kind], row.cost, money(row.cost)), tokens: row.tokens }));
  const priced = kinds.some((kind) => kind.value);
  page.push(
    el(
      "div",
      { class: "pair" },
      card(
        "What the cost is made of",
        "Tokens of each kind at list prices.",
        priced ? stack(kinds, { tall: true }) : null,
        priced ? legend(kinds.filter((kind) => kind.value)) : null,
        table(
          [
            { name: "Kind", cell: (row) => row.name },
            { name: "Tokens", num: true, cell: (row) => tokens(row.tokens) },
            { name: "Cost", num: true, cell: (row) => row.text },
          ],
          kinds,
        ),
      ),
      card(
        "Models",
        "Per account, by cost.",
        table(
          [
            { name: "Model", class: "name", cell: (row) => [row.model, el("span", { class: "sub" }, row.account)] },
            { name: "Requests", num: true, cell: (row) => whole(row.requests) },
            { name: "Tokens", num: true, cell: (row) => tokens(row.tokens) },
            { name: "Cost", num: true, cell: cost },
          ],
          report.models,
        ),
      ),
    ),
  );
  page.push(about(report));
  return page;
}

const part = ([name, color], value, text) => ({ name, color, value, text });

function partTable(head, parts, value) {
  const all = parts.reduce((sum, p) => sum + p.value, 0);
  return el(
    "details",
    {},
    el("summary", {}, "As a table"),
    table(
      [
        { name: head, cell: (row) => row.name },
        { name: value, num: true, cell: (row) => row.text },
        { name: "Share", num: true, cell: (row) => percent(row.value / all) },
      ],
      parts.filter((p) => p.value),
    ),
  );
}

function dailyCharts(report) {
  const rows = report.daily;
  const days = `${dayName(report.from)} to ${dayName(report.to)}`;
  const charts = [card("Cost per day", `API list prices, ${days}`, columnChart(rows, (row) => row.cost, cost, (v) => `$${v < 10 && v % 1 ? v.toFixed(1) : whole(v)}`))];
  if (report.has_t3) {
    const hours = (row) => row.agent_s / 3600;
    charts.unshift(card("Agent time per day", `Hours of all agents together, ${days}`, columnChart(rows, hours, (row) => time(row.agent_s), (v) => `${+v.toFixed(1)} h`)));
  } else {
    charts.push(card("Tokens per day", days, columnChart(rows, (row) => row.tokens, (row) => tokens(row.tokens), tokens)));
  }
  return [
    el("div", { class: "pair" }, charts),
    el(
      "details",
      { class: "card" },
      el("summary", {}, "The days as a table"),
      table(
        [
          { name: "Day", cell: (row) => dayName(row.day, { weekday: "short", day: "numeric", month: "short" }) },
          ...(report.has_t3 ? [{ name: "Agent time", num: true, cell: (row) => time(row.agent_s) }] : []),
          { name: "Requests", num: true, cell: (row) => whole(row.requests) },
          { name: "Tokens", num: true, cell: (row) => tokens(row.tokens) },
          { name: "Cost", num: true, cell: cost },
        ],
        [...rows].reverse(),
      ),
    ),
  ];
}

function projectsCard(report) {
  const rows = report.projects;
  const most = Math.max(...rows.map((row) => row.cost));
  const columns = [
    { name: "Project", class: "name", cell: (row) => row.title },
    { name: "Cost", num: true, cell: cost },
    { name: "", class: "meter", cell: (row) => meter(row.cost, most) },
    { name: "Tokens", num: true, cell: (row) => tokens(row.tokens) },
  ];
  if (report.has_t3) {
    columns.push(
      { name: "Agent time", num: true, cell: (row) => time(row.agent_s) },
      { name: "Task time", num: true, cell: (row) => time(row.task_s) },
      { name: "Tasks", num: true, cell: (row) => whole(row.tasks) },
    );
  }
  return card("Projects", "By cost.", table(columns, rows));
}

function about(report) {
  const { prices } = report;
  const lines = [
    `Cost is what the tokens would cost at API list prices (${prices.from}, ${prices.date}). It is not what a subscription charges you. A “+” means that some tokens have no price.`,
    "Task time is the time in which a main thread ran or waited for its own work, or one of its subagents ran. Your own pauses are not in it.",
    "A run counts on the day it was asked for, a request on its own day.",
  ];
  if (report.platform !== "win32") lines.push("Time in which this computer slept is not known here, so a run that was open then looks longer than it was.");
  return card("About these numbers", null, ...lines.map((line) => el("p", { class: "muted" }, line)));
}

function tasksView(report) {
  const page = [];
  if (report.task_count) {
    const rows = [...report.tasks].sort((a, b) => b[state.sort] - a[state.sort]).slice(0, 100);
    const select = el(
      "select",
      { "aria-label": "Sort tasks by" },
      [["task_s", "Task time"], ["agent_s", "Agent time"], ["cost", "Cost"], ["tokens", "Tokens"]].map(([value, name]) =>
        el("option", { value, selected: state.sort === value }, name),
      ),
    );
    select.addEventListener("change", () => {
      state.sort = select.value;
      render();
    });
    const used = Object.keys(PARTS).filter((name) => rows.some((row) => row.parts[name]));
    const split = (row) => used.map((name) => part(PARTS[name], row.parts[name] ?? 0, time(row.parts[name] ?? 0)));
    const count = report.task_count > rows.length ? `${rows.length} of ${whole(report.task_count)}` : whole(report.task_count);
    page.push(
      el(
        "section",
        { class: "card" },
        el("div", { class: "toolbar" }, el("h2", {}, `Tasks (${count})`), el("label", { class: "field" }, "Sort by", select)),
        el("p", { class: "muted" }, "A task is a main thread with all its subagents. The bar splits the time of the main thread."),
        legend(used.map((name) => part(PARTS[name], 0, ""))),
        table(
          [
            { name: "Task", class: "name", cell: (row) => [row.title, el("span", { class: "sub" }, row.project)] },
            { name: "Task time", num: true, cell: (row) => time(row.task_s) },
            { name: "Where it went", class: "meter", cell: (row) => stack(split(row)) },
            { name: "Agent time", num: true, cell: (row) => [time(row.agent_s), row.subagent_s ? el("span", { class: "sub" }, `${time(row.subagent_s)} in subagents`) : null] },
            { name: "Runs", num: true, cell: (row) => [whole(row.runs), row.unfinished ? el("span", { class: "sub" }, `${row.unfinished} unfinished`) : null] },
            { name: "Tokens", num: true, cell: (row) => tokens(row.tokens) },
            { name: "Cost", num: true, cell: cost },
          ],
          rows,
        ),
      ),
    );
  }
  if (report.session_count) {
    const count = report.session_count > report.sessions.length ? `last ${report.sessions.length} of ${whole(report.session_count)}` : whole(report.session_count);
    page.push(
      card(
        `${report.has_t3 ? "Sessions outside T3 Code" : "Sessions"} (${count})`,
        "Only their tokens are known. A transcript does not say how long a command or a wait took.",
        table(
          [
            { name: "Last request", cell: (row) => moment(row.last) },
            { name: "Project", class: "name", cell: (row) => row.project },
            { name: "Model", cell: (row) => [row.model, el("span", { class: "sub" }, row.account)] },
            { name: "Requests", num: true, cell: (row) => whole(row.requests) },
            { name: "Tokens", num: true, cell: (row) => tokens(row.tokens) },
            { name: "Cost", num: true, cell: cost },
          ],
          report.sessions,
        ),
      ),
    );
  }
  return page.length ? page : [empty("No tasks or sessions in this range.")];
}

function limitParts(row) {
  const known = row.projects.map((p) => ({ name: p.title, value: p.percent, text: `${p.percent}%`, color: p.color === null ? "rest" : `k${p.color}` }));
  if (row.unmatched) known.push({ name: "No matching use on this computer", value: row.unmatched, text: `${row.unmatched}%`, color: "rest" });
  if (row.unseen) known.push({ name: "Before the first reading", value: row.unseen, text: `${row.unseen}%`, color: "rest" });
  return known;
}

function limitsView(report) {
  const { current, ended, ended_count: count } = report.limits;
  if (!current.length && !ended.length) {
    return [empty("No limit readings yet. They come from T3 Code and from Codex' own files.")];
  }
  const page = [
    el(
      "p",
      { class: "muted" },
      "Which project filled each limit. This is an estimate: a rise of the percentage is divided over the requests made since the last rise, by their cost. Limits belong to an account, so the project filter does not change them.",
    ),
  ];
  if (current.length) {
    page.push(
      el(
        "div",
        { class: "windows" },
        current.map((row) =>
          el(
            "section",
            { class: "card window" },
            el("div", { class: "head" }, el("h2", {}, `${row.account}, ${WINDOWS[row.kind].toLowerCase()}`), el("span", { class: "used" }, `${row.used}%`)),
            stack(limitParts(row), { whole: 100, track: true }),
            el("ul", {}, limitParts(row).map((p) => el("li", {}, el("span", {}, el("span", { class: `swatch ${p.color}` }), p.name), el("span", {}, p.text)))),
            el("p", { class: "muted" }, `Resets ${moment(row.end)}. Last reading ${moment(row.last_seen)}.`),
          ),
        ),
      ),
    );
  }
  if (ended.length) {
    page.push(
      card(
        `Earlier windows (${ended.length < count ? `last ${ended.length} of ${whole(count)}` : whole(count)})`,
        "The highest percentage that was read. The real end can be higher.",
        table(
          [
            { name: "Ended", cell: (row) => moment(row.end) },
            { name: "Account", cell: (row) => row.account },
            { name: "Window", cell: (row) => WINDOWS[row.kind] },
            { name: "Used", num: true, cell: (row) => `${row.used}%` },
            { name: "By project", class: "meter", cell: (row) => stack(limitParts(row), { whole: 100, track: true }) },
            { name: "Most by", class: "name", cell: (row) => row.projects.slice(0, 2).map((p) => `${p.title} ${p.percent}%`).join(", ") || "unknown" },
          ],
          ended,
        ),
      ),
    );
  }
  return page;
}

function findingCard(item) {
  const size = [item.cost ? money(item.cost) : null, item.seconds ? time(item.seconds) : null].filter(Boolean);
  return el(
    "article",
    { class: "card finding" },
    el(
      "div",
      {},
      el("h3", {}, item.title),
      item.suggestion ? el("p", { class: "advice" }, item.suggestion) : null,
      el("ul", {}, item.evidence.map((line) => el("li", {}, line))),
      el("p", { class: "why" }, `Confidence ${item.confidence}. ${item.why}`),
    ),
    el("div", { class: "size" }, el("span", { class: "muted" }, item.kind === "save" ? "at most" : ""), el("b", {}, size.join(" and "))),
  );
}

function findingsView(report) {
  const save = report.findings.filter((item) => item.kind === "save");
  const use = report.findings.filter((item) => item.kind === "use");
  if (!save.length && !use.length) return [empty("Nothing stands out in this range.")];
  return [
    save.length ? el("h2", { class: "group" }, "What you could change") : null,
    save.length ? el("p", { class: "muted" }, "The size is what the cause costs now in this range. That is the most a change can save, not what it will save.") : null,
    ...save.map(findingCard),
    use.length ? el("h2", { class: "group" }, "Where it went") : null,
    ...use.map(findingCard),
  ].filter(Boolean);
}

// Frame

const VIEWS = { overview, tasks: tasksView, limits: limitsView, findings: findingsView };
const ICONS = { error: "!", warning: "!", info: "i" };

function render() {
  const report = state.report;
  for (const button of document.querySelectorAll("[data-days]")) button.setAttribute("aria-pressed", +button.dataset.days === state.days);
  for (const link of document.querySelectorAll("#tabs a")) {
    const name = link.hash.slice(1).split("?")[0];
    link.href = address(name);
    if (name === state.tab) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (!report) return;
  if (!report.collected_at) {
    const text = report.failure ? `The first collection failed: ${report.failure.error}.` : "Nothing was collected yet.";
    $("main").replaceChildren(empty(`${text} The page looks again every minute.`));
    return;
  }
  $("filters").hidden = $("tabs").hidden = false;
  $("freshness").textContent = `Collected ${moment(report.collected_at)}`;
  $("project").replaceChildren(
    el("option", { value: "" }, "All projects"),
    ...report.projects_known.map((p) => el("option", { value: p.key, selected: p.key === report.project }, p.title)),
  );
  $("notices").replaceChildren(
    ...report.notices.map((notice) =>
      el("div", { class: `notice ${notice.level}` }, el("span", { class: "icon", "aria-hidden": "true" }, ICONS[notice.level]), el("strong", {}, notice.title), el("p", {}, notice.text)),
    ),
  );
  $("tooltip").hidden = true;
  $("main").replaceChildren(...VIEWS[state.tab](report));
}

function address(tab = state.tab) {
  const query = new URLSearchParams({ days: state.days });
  if (state.project) query.set("project", state.project);
  return `#${tab}?${query}`;
}

function readAddress() {
  const [tab, query] = location.hash.slice(1).split("?");
  const wanted = new URLSearchParams(query);
  state.tab = TABS.includes(tab) ? tab : "overview";
  if ([1, 7, 30, 90].includes(+wanted.get("days"))) state.days = +wanted.get("days");
  if (query !== undefined) state.project = wanted.get("project");
}

async function load() {
  const query = new URLSearchParams({ days: state.days });
  if (state.project) query.set("project", state.project);
  const wanted = query.toString();
  if (state.report && !state.shown.startsWith(wanted)) $("main").classList.add("loading");
  try {
    const answer = await fetch(`api/report?${wanted}`);
    if (!answer.ok) throw new Error(await answer.text());
    const report = await answer.json();
    const shown = `${wanted} ${report.collected_at} ${report.failure?.at}`;
    if (shown === state.shown) return;
    Object.assign(state, { report, shown });
    render();
  } catch (error) {
    if (state.report) $("freshness").textContent = "The program does not answer. Is it still running?";
    else $("main").replaceChildren(empty(`The report could not be loaded. ${error.message}`));
    state.shown = "";
  } finally {
    $("main").classList.remove("loading");
  }
}

function go(change) {
  Object.assign(state, change);
  history.replaceState(null, "", address());
  render();
  load();
}

for (const button of document.querySelectorAll("[data-days]")) button.addEventListener("click", () => go({ days: +button.dataset.days }));
$("project").addEventListener("change", () => go({ project: $("project").value || null }));
addEventListener("hashchange", () => {
  readAddress();
  render();
  load();
});
document.addEventListener("visibilitychange", () => document.hidden || load());
setInterval(() => document.hidden || load(), REFRESH_MS);
readAddress();
load();
