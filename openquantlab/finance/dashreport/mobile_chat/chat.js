(() => {
  "use strict";
  const prefix = "/dash-financial-report/chat";
  // Progress/status copy. The gateway injects a JSON island (see index.html) whose ui
  // table + lang match features.mobile_chat.status_language. If it is absent (older page
  // or the JS loaded standalone) we fall back to English so behaviour is unchanged.
  const STATUS_EN = {
    activity: "Activity", working: "Working…",
    round_summary: "Round {n} · Planning summary",
    waiting_full_plan: "Waiting for the full plan", waiting_suffix: " · Waiting…",
    waiting_output: "Waiting for script output…",
    connecting_task: "Connecting…", task_progress: "Task progress",
    live_execution_log: "Live execution log",
    tool_start: "Calling MCP · {label}", tool_done: "MCP completed · {label}",
    tool_fail: "MCP failed · {label}", query_complete: "Query complete.",
    activity_done: "Done.", connected: "Connected to task.",
    following_log: "Following scheduled execution log.",
    waiting_answer: "Waiting for your answer.",
    waiting_review: "Waiting for parameter review.",
    waiting_confirm: "Waiting for your confirmation.",
    select_instrument: "Select an instrument to continue.",
    review_params: "Review task parameters.", ready_review: "Ready for review.",
    enter_account: "Enter account details.", response: "Response",
    response_complete: "Response complete.", no_results: "No results to display.",
    request_closed: "Request closed. No action submitted.",
    request_ended: "Request ended before completion.",
  };
  const STATUS = (() => {
    const el = document.getElementById("chat-status");
    let payload = null;
    try { payload = el ? JSON.parse(el.textContent) : null; } catch (_) { payload = null; }
    if (!payload || typeof payload !== "object" || !payload.ui) return {lang: "en", ui: STATUS_EN};
    return {lang: payload.lang || "en", ui: Object.assign({}, STATUS_EN, payload.ui)};
  })();
  const L = STATUS.ui;
  const fill = (template, values) =>
    String(template).replace(/\{(\w+)\}/g, (m, k) => (k in values ? values[k] : m));
  const toolFriendly = STATUS.lang === "zh" ? {
    query_table: "读取数据", get_holdings: "读取持仓", get_chart: "生成图表",
    get_performance: "计算绩效", search_instruments: "检索标的", get_stock_price: "获取报价",
    market_screen: "筛选市场", query_strategy_data: "查询数据",
    submit_backtest: "运行回测", run_strategy_backtest: "运行回测",
    get_scheduled_strategy_status: "查看定时任务", get_cron_logs: "查看定时日志",
    list_cron_tasks: "列出定时任务", run_cron_task: "触发定时任务",
  } : {};
  const login = document.querySelector("#login");
  const composer = document.querySelector("#composer");
  const messages = document.querySelector("#messages");
  const welcome = [...messages.children];
  const status = document.querySelector("#status");
  const question = document.querySelector("#question");
  const history = [];
  let lastClarification = null;
  let lastStrategyView = null;
  let lastScheduledTask = null;
  let lastInstrument = null;
  let lastInstrumentAmbiguous = false;
  let lastBacktestId = null;
  const running = new Map();
  const displayedJobs = new Set();
  const displayedSubmissions = new Set();
  const activeJobStatuses = new Set(["queued", "running", "charting"]);
  const storedSubmissionLimit = 16;
  const transcriptLimit = 20;
  const transcriptSize = 512 * 1024;
  const conversationStorageKey = "openquant_chat_conversation";
  const conversationIdPattern = /^[a-f0-9]{32}$/;
  const transcript = [];
  const turnHeadings = new WeakMap();
  const scheduledStreams = new Map();
  let identity = null;
  let tablePresentation = {};
  let sessionController = new AbortController();
  let conversationId = newConversationId();
  const tabName = window.name || (window.name = `openquant-chat:${newConversationId()}`);
  let releaseConversation;
  const chartFrames = new WeakMap();
  const narrowChartViewport = matchMedia("(max-width: 550px)");
  let mathReady;
  let mathQueue = Promise.resolve();
  const markdownVersions = new WeakMap();
  const viewLabels = {
    cn: "A-share",
    us: "US",
    cn_dynamic: "A-share Dynamic",
    us_dynamic: "US Dynamic",
    backtest: "Backtest",
  };

  const chartLabels = {annual_return: "Annual Return", heatmap: "Heatmap",
    industry_strength: "Industry Strength", strategy: "Strategy Tracking", trade: "Position Trend",
    pnl_trend: "Earnings Trend", industry_position: "Position Weight",
    industry_profit: "Earnings Weight", kline: "Candlestick & Trades"};

  const cronLabels = {
    cn_stock: "CN Strategy",
    us_stock: "US Strategy",
    cn_proxy: "CN Proxy",
    overseas_proxy: "Overseas Proxy",
    cn_actions: "CN Actions",
    us_actions: "US Actions",
  };

  const accountActions = {
    create_dash_user: ["Add user", "Create", "Created."],
    reset_dash_user_password: ["Reset password", "Reset", "Reset."],
  };

  window.addEventListener("message", event => {
    const frame = event.source && chartFrames.get(event.source);
    const message = event.data;
    const height = message?.params?.height;
    if (frame?.isConnected && event.origin === "null" &&
        message?.method === "ui/notifications/size-changed" &&
        Number.isFinite(height) && height > 0 && height <= 12000) {
      frame.style.setProperty("--mcp-chart-height", `${Math.ceil(height)}px`);
    }
  });

  function sendChartViewport(frame) {
    // The sandboxed frame has an opaque origin. Only send the viewport category.
    frame.contentWindow?.postMessage({
      method: "openquantlab/chart-viewport", narrow: narrowChartViewport.matches,
    }, "*");
  }

  narrowChartViewport.addEventListener("change", () => {
    for (const frame of messages.querySelectorAll(".chart-card iframe")) {
      if (chartFrames.get(frame.contentWindow) === frame) sendChartViewport(frame);
    }
  });

  function node(tag, text, parent) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (parent) parent.append(element);
    return element;
  }

  function loadMathJax() {
    if (!mathReady) {
      window.MathJax = {
        startup: {typeset: false},
        loader: {load: ["ui/safe"]},
        options: {enableMenu: false, safeOptions: {
          allow: {URLs: "none", classes: "none", cssIDs: "none", styles: "none"},
        }},
        tex: {inlineMath: [["$", "$"], ["\\(", "\\)"]]},
      };
      mathReady = new Promise((resolve, reject) => {
        const script = node("script");
        script.src = "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-mml-chtml.js";
        script.onload = () => window.MathJax.startup.promise.then(() => resolve(window.MathJax), reject);
        script.onerror = reject;
        document.head.append(script);
      });
    }
    return mathReady;
  }

  function renderMarkdown(element, text, html) {
    const version = (markdownVersions.get(element) || 0) + 1;
    markdownVersions.set(element, version);
    window.MathJax?.typesetClear?.([element]);
    if (typeof html === "string") element.innerHTML = html;
    else element.textContent = text;
    for (const table of element.querySelectorAll("table")) {
      const wrapper = node("div");
      wrapper.className = "analysis-table-scroll";
      wrapper.tabIndex = 0;
      wrapper.setAttribute("role", "region");
      wrapper.setAttribute("aria-label", "Analysis table");
      if (table.rows[0]?.cells.length >= 5) wrapper.dataset.wide = "";
      table.replaceWith(wrapper);
      wrapper.append(table);
      for (const value of table.querySelectorAll("td strong")) {
        if (/^[+\-−]?\d[\d,.]*(?:[%‰x])?$/.test(value.textContent.trim())) {
          value.classList.add("analysis-number");
        }
      }
    }
    if (!element.querySelector(".analysis-math")) return;
    mathQueue = mathQueue.then(async () => {
      const math = await loadMathJax();
      if (element.isConnected && markdownVersions.get(element) === version) {
        await math.typesetPromise([...element.querySelectorAll(".analysis-math")]);
      }
    }).catch(() => {});
  }

  function newConversationId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)),
      value => value.toString(16).padStart(2, "0")).join("");
  }

  function storedConversation() {
    try {
      const stored = sessionStorage.getItem(conversationStorageKey);
      return stored?.length <= transcriptSize ? JSON.parse(stored) : null;
    } catch {
      return null;
    }
  }

  function saveConversation() {
    if (!identity) return;
    try {
      const snapshot = {
        identity, tabName, conversationId, history, lastClarification, lastStrategyView, lastScheduledTask,
        lastInstrument, lastInstrumentAmbiguous, turns: transcript.slice(-transcriptLimit),
      };
      let data = JSON.stringify(snapshot);
      while (data.length > transcriptSize && snapshot.turns.length > 1) {
        snapshot.turns.shift();
        data = JSON.stringify(snapshot);
      }
      if (data.length > transcriptSize && snapshot.turns.length) {
        const newest = snapshot.turns[0];
        snapshot.turns[0] = {...newest, results: [], omittedResults: true};
        data = JSON.stringify(snapshot);
      }
      if (data.length <= transcriptSize) sessionStorage.setItem(conversationStorageKey, data);
    } catch {
      // The current conversation still works if browser storage is unavailable.
    }
  }

  function claimConversation(id, signal) {
    if (!navigator.locks) return Promise.resolve(true);
    return new Promise(resolve => {
      navigator.locks.request(`openquant-chat:${id}`, {ifAvailable: true}, lock => {
        if (!lock || signal.aborted) return resolve(false);
        return new Promise(release => {
          releaseConversation = release;
          resolve(true);
        });
      }).catch(() => resolve(true));
    });
  }

  window.addEventListener("pagehide", () => releaseConversation?.());
  window.addEventListener("pageshow", event => {
    // The cached document may predate a newer Chat visit in this tab.
    if (event.persisted) window.location.reload();
  });

  async function resumeConversation(signal) {
    const stored = storedConversation();
    // A new tab can receive a copy of sessionStorage from its opener.
    const reload = performance.getEntriesByType("navigation")[0]?.type === "reload";
    const belongsToTab = stored?.tabName === tabName ||
      (stored?.tabName == null && (reload || !window.opener));
    const candidate = belongsToTab && stored?.identity === identity &&
      typeof stored.conversationId === "string" && conversationIdPattern.test(stored.conversationId)
      ? stored.conversationId : null;
    const resumed = candidate && await claimConversation(candidate, signal);
    if (signal.aborted) return false;
    if (resumed) {
      conversationId = candidate;
      if (Array.isArray(stored.history)) history.push(...stored.history.filter(item => typeof item === "string").slice(-6));
      lastClarification = typeof stored.lastClarification === "string" ? stored.lastClarification : null;
      lastStrategyView = Object.hasOwn(viewLabels, stored.lastStrategyView) ? stored.lastStrategyView : null;
      lastScheduledTask = Object.hasOwn(cronLabels, stored.lastScheduledTask) ? stored.lastScheduledTask : null;
      const instrument = stored.lastInstrument;
      if (["cn", "us"].includes(instrument?.market) && typeof instrument.symbol === "string" &&
          instrument.symbol.length > 0 && instrument.symbol.length <= 16) {
        lastInstrument = {market: instrument.market, symbol: instrument.symbol};
      }
      lastInstrumentAmbiguous = stored.lastInstrumentAmbiguous === true;
      if (Array.isArray(stored.turns)) transcript.push(...stored.turns.slice(-transcriptLimit));
    } else {
      await claimConversation(conversationId, signal);
    }
    if (!signal.aborted) saveConversation();
    return Boolean(resumed);
  }

  function conversationPath(path) {
    return `${prefix}${path}?conversation_id=${conversationId}`;
  }

  function submissionStorageKey() {
    return `openquant_chat_submissions:${identity}:${conversationId}`;
  }

  function pendingSubmissionIds() {
    if (!identity) return [];
    try {
      const stored = JSON.parse(sessionStorage.getItem(submissionStorageKey()) || "[]");
      if (!Array.isArray(stored)) return [];
      return stored.filter(id => typeof id === "string" && /^[a-f0-9]{32}$/.test(id))
        .slice(-storedSubmissionLimit);
    } catch {
      return [];
    }
  }

  function keepSubmissionId(id, pending) {
    if (!identity) return;
    const remaining = pendingSubmissionIds().filter(prior => prior !== id);
    if (pending) remaining.push(id);
    try {
      if (remaining.length) {
        sessionStorage.setItem(submissionStorageKey(), JSON.stringify(remaining.slice(-storedSubmissionLimit)));
      } else {
        sessionStorage.removeItem(submissionStorageKey());
      }
    } catch {
      // Receipt polling in the current page does not depend on browser storage.
    }
  }

  async function api(path, body, signal) {
    const sessionSignal = sessionController.signal;
    const response = await fetch(path, {
      signal: signal || sessionSignal,
      ...(body === undefined ? {} : {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
      }),
    });
    const value = await response.json().catch(() => ({}));
    if (sessionSignal.aborted) throw sessionSignal.reason;
    if (!response.ok) {
      if (response.status === 401) showLogin();
      const error = new Error(typeof value.detail === "string" ? value.detail : "The request failed. Check your input and try again.");
      error.status = response.status;
      throw error;
    }
    return value;
  }

  async function streamMessage(body, onEvent) {
    const signal = sessionController.signal;
    const response = await fetch(prefix + "/messages", {
      method: "POST",
      headers: {"Content-Type": "application/json", Accept: "text/event-stream"},
      body: JSON.stringify(body),
      signal,
    });
    if (signal.aborted) throw signal.reason;
    if (!response.ok) {
      if (response.status === 401) showLogin();
      const value = await response.json().catch(() => ({}));
      throw new Error(typeof value.detail === "string" ? value.detail : "Could not send the message. Try again.");
    }
    if (!response.body || !response.headers.get("content-type")?.includes("text/event-stream")) {
      return response.json();
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let receivedResult = false;
    try {
      while (true) {
        const {value, done} = await reader.read();
        if (done) throw new Error("The connection ended before a result arrived. Try the query again.");
        buffer += decoder.decode(value, {stream: true});
        const events = buffer.split("\n\n");
        buffer = events.pop();
        for (const event of events) {
          const lines = event.split("\n");
          const type = lines.find(line => line.startsWith("event: "))?.slice(7);
          const payload = lines.find(line => line.startsWith("data: "))?.slice(6);
          if (!type || !payload) continue;
          const data = JSON.parse(payload);
          if (type === "result") {
            receivedResult = true;
            return data;
          }
          if (type === "error") throw new Error(data.detail);
          onEvent(type, data);
        }
      }
    } finally {
      if (!receivedResult) await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }

  function toolMessage({name, phase, message, current, total, chart}) {
    const friendly = toolFriendly[name] || name;
    const label = chart ? `${friendly} (${chart})` : friendly;
    if (phase === "start") return fill(L.tool_start, {label});
    if (phase === "done") return fill(L.tool_done, {label});
    if (phase === "failed") return fill(L.tool_fail, {label});
    if (message) return message;
    if (Number.isFinite(current)) return `${name} · ${current}${total != null ? "/" + total : ""}`;
    return "";
  }

  function resetConversation() {
    sessionController.abort();
    sessionController = new AbortController();
    releaseConversation?.();
    releaseConversation = null;
    for (const stop of running.values()) stop();
    displayedJobs.clear();
    displayedSubmissions.clear();
    for (const stream of scheduledStreams.values()) stream.close();
    scheduledStreams.clear();
    resetRestoreScheduler();
    history.length = 0;
    transcript.length = 0;
    lastClarification = null;
    lastStrategyView = null;
    lastScheduledTask = null;
    lastInstrument = null;
    lastInstrumentAmbiguous = false;
    lastBacktestId = null;
    for (const field of messages.querySelectorAll('.account-form input[type="password"]')) field.value = "";
    messages.replaceChildren(...welcome);
    question.value = "";
    sendButton.disabled = false;
    try {
      if (identity) sessionStorage.removeItem(submissionStorageKey());
      if (identity) sessionStorage.removeItem(`openquant_chat_submissions:${identity}`);
      sessionStorage.removeItem(conversationStorageKey);
      sessionStorage.removeItem("openquant_mobile_job");
      sessionStorage.removeItem("openquant_mobile_job_kind");
    } catch {
      // Authorization changes still clear in-memory content when storage is blocked.
    }
    conversationId = newConversationId();
  }

  function displayLogin() {
    login.hidden = false;
    document.querySelector("#chat").hidden = true;
    document.querySelector("#role").textContent = "";
  }

  function showLogin() {
    resetConversation();
    identity = null;
    displayLogin();
  }

  function card(title, user = false, parent = messages) {
    const container = node("article", user ? title : undefined, parent);
    container.className = user ? "message user" : "message";
    if (!user && title) node("h2", title, container);
    return container;
  }

  function details(parent, title, data) {
    const section = node("details", undefined, parent);
    node("summary", title, section);
    node("pre", JSON.stringify(data, null, 2), section);
  }

  function table(parent, headings, records, presentation) {
    if (!records.length) {
      node("p", "No matching records.", parent);
      return;
    }
    const wrapper = node("div", undefined, parent);
    wrapper.className = presentation ? "table query-table" : "table";
    if (presentation) {
      if (presentation.strategyTable) wrapper.classList.add("strategy-query-table");
      wrapper.tabIndex = 0;
      wrapper.setAttribute("role", "region");
      wrapper.setAttribute("aria-label", "Query results table");
    }
    const grid = node("table", undefined, wrapper);
    const row = node("tr", undefined, node("thead", undefined, grid));
    headings.forEach((heading, index) => {
      const cell = node("th", heading, row);
      cell.scope = "col";
      if (presentation?.numeric[index]) cell.classList.add("numeric");
      if (presentation && presentation.pinnedColumn === presentation.keys[index]) cell.classList.add("pinned-column");
    });
    const body = node("tbody", undefined, grid);
    for (const record of records) {
      const entry = node("tr", undefined, body);
      record.forEach((value, index) => {
        const cell = node("td", undefined, entry);
        if (presentation) {
          if (presentation.numeric[index]) cell.classList.add("numeric");
          if (String(presentation.keys[index]).toUpperCase() === "NAME") cell.classList.add("instrument-name");
          if (presentation.keys[index] === presentation.pinnedColumn) cell.classList.add("pinned-column");
          showQueryCell(cell, presentation.keys[index], value, presentation.numberFormats?.[presentation.keys[index]]);
        } else {
          cell.textContent = value == null ? "—" : String(value);
        }
      });
    }
    return grid;
  }

  const percentColumns = new Set(["MAX DD", "WIN RATE", "PNL RATIO", "TOTAL PNL RATIO", "LRATIO"]);
  const decimal = new Intl.NumberFormat("en-US", {maximumFractionDigits: 2});
  const percent = new Intl.NumberFormat("en-US", {style: "percent", maximumFractionDigits: 2});
  const strategyNumberFormats = {
    int: new Intl.NumberFormat("en-US", {useGrouping: false, maximumFractionDigits: 0}),
    float: new Intl.NumberFormat("en-US", {useGrouping: false, minimumFractionDigits: 2, maximumFractionDigits: 2}),
    ratio: new Intl.NumberFormat("en-US", {
      useGrouping: false, style: "percent", minimumFractionDigits: 2, maximumFractionDigits: 2,
    }),
    // Market capitalisation arrives in currency units; 亿 keeps the column readable for a
    // Chinese-speaking audience without changing the underlying value.
    compact: {format: value => `${(Number(value) / 100000000).toFixed(2)}亿`},
    // Already-percent numbers (returns, dividend yield): sign only, never rescaled. The
    // existing `ratio` formatter multiplies by 100 for 0-1 inputs and must not be reused here.
    percent_signed: {format: value => `${Number(value).toFixed(2)}%`},
  };
  const isNumeric = value => typeof value === "number"
    || typeof value === "string" && /^[-+]?\d+(?:\.\d+)?$/.test(value);

  function showQueryCell(cell, key, value, numberFormat) {
    if (value == null || value === "") {
      cell.textContent = "—";
    } else if (key === "DAILY RETURN") {
      const section = node("details", undefined, cell);
      node("summary", "View series", section);
      node("pre", Array.isArray(value) ? JSON.stringify(value) : String(value), section);
    } else if (key === "PROFIT TREND") {
      const source = /^<img\s+src=["'](data:image\/svg\+xml;base64,[A-Za-z0-9+/=]+)["']/i.exec(value)?.[1];
      if (source) {
        const sparkline = node("img", undefined, cell);
        sparkline.alt = "Profit trend";
        sparkline.src = source;
      } else {
        cell.textContent = "—";
      }
    } else if (cell.classList.contains("numeric") && isNumeric(value)) {
      const formatter = strategyNumberFormats[numberFormat] || (percentColumns.has(key) ? percent : decimal);
      cell.textContent = formatter.format(Number(value));
      cell.title = String(value);
    } else {
      // Dash adds presentational markup to labels such as industry and rank.
      cell.textContent = String(value).replace(/<\/?(?:span|b|strong|i|em|u)\b[^>]*>/gi, "");
    }
  }

  // market_screen rows arrive with lowercase field ids. The tool already returns a
  // "columns" map in display order, so use that as the single source of truth and only
  // translate the ids we have a friendly label for.
  const SCREEN_TEXT = ["symbol", "name", "industry", "sector"];
  const SCREEN_LABELS = {
    symbol: "代码", name: "名称", industry: "行业", sector: "板块", close: "收盘价", pe: "PE",
    total_value: "总市值", dividend_yield: "股息率%",
  };
  const screenLabel = key => SCREEN_LABELS[key] || key.replace(/^ret_(\d+)d$/, "涨幅$1日%");
  // The tool reports per-field display hints whose names are the strategyNumberFormats keys,
  // so the backend never has to know how the page renders. An unrecognised hint falls back
  // to the default grouped-number column rather than a raw value.
  const screenFormats = data => Object.fromEntries(Object.entries(data.formats || {})
    .map(([key, hint]) => [key, strategyNumberFormats[hint] ? hint : "float"]));

  function showQueryTable(parent, data) {
    const rows = data.rows || [];
    const screen = !data.table && data.columns && data.market ? data : null;
    const layout = !data.scope && tablePresentation.tables?.[data.table];
    const hidden = layout ? (layout.hidden_columns || tablePresentation.hidden_columns) : [];
    const fields = Object.keys(rows[0] || {}).filter(key => !hidden.includes(key));
    const leading = (layout?.columns || (screen ? Object.keys(screen.columns) : ["SYMBOL", "NAME", "IND"]))
      .filter(key => fields.includes(key));
    const keys = [...leading, ...fields.filter(key => !leading.includes(key))];
    const textKeys = screen ? SCREEN_TEXT : ["SYMBOL", "NAME", "IND"];
    const numeric = keys.map(key => {
      if (layout?.number_formats[key]) return true;
      return !textKeys.includes(key) && rows.some(row => isNumeric(row[key]))
        && rows.every(row => row[key] == null || ["", "-"].includes(row[key]) || isNumeric(row[key]));
    });
    const headings = {"IND": "Industry", "IDX": "Idx", "SHARPE RATIO": "Sharpe",
      "SORTINO RATIO": "Sortino", "STRATEGY CNT": "Strat Int", ...SCREEN_LABELS};
    const labels = layout ? tablePresentation.labels : headings;
    table(parent, keys.map(key => (screen ? screenLabel(key) : labels[key] || key)),
      rows.map(row => keys.map(key => row[key])), {
      keys, numeric, strategyTable: Boolean(layout), pinnedColumn: layout?.pinned_column,
      numberFormats: layout?.number_formats || (screen ? screenFormats(data) : undefined),
    });
    if (rows.length && data.total != null) {
      const offset = data.offset || 0;
      const caption = node("p", `Showing ${decimal.format(offset + 1)}–${decimal.format(offset + rows.length)} of ${decimal.format(data.total)}`, parent);
      caption.className = "query-table-caption";
    }
  }

  function showIndustrySource(parent, data) {
    if (!data) return;
    const {industry, classification, as_of, complete} = data;
    const labels = [
      industry?.name, industry?.code, industry?.level ? `Level ${industry.level}` : null,
      industry?.parent, classification, as_of ? `Constituents as of ${as_of}` : "Constituent date unavailable",
      complete === false ? "Incomplete list" : null,
    ].filter(Boolean);
    const caption = node("p", labels.join(" · "), parent);
    caption.className = "query-table-caption";
    for (const entry of data.sources || [data]) {
      const label = data.sources ? entry.industry?.name || "Source"
        : entry.source === "online" ? "Online source" : "Local market mapping";
      caption.append(" · ");
      let url;
      try {
        url = new URL(entry.source_url);
      } catch {}
      if (url?.protocol === "https:" && !url.username && !url.password) {
        const link = node("a", label, caption);
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
      } else {
        caption.append(label);
      }
    }
  }

  function showPagedTable(parent, tool, initial, pagination) {
    const source = ["search_instruments", "query_strategy_data", "market_screen"].includes(tool)
      ? node("p", undefined, parent) : null;
    if (source) source.className = "query-table-caption";
    const content = node("div", undefined, parent);
    let data = initial;

    function render() {
      content.replaceChildren();
      if (tool === "get_industry_constituents") {
        showIndustrySource(content, data);
      } else if (tool === "search_instruments") {
        source.textContent = data.as_of ? `“${data.query}” · Market data as of ${data.as_of}`
          : "No local market data are available.";
        if (!data.as_of) return;
      } else if (tool === "market_screen") {
        const labels = [`As of ${data.as_of}`];
        const filters = data.filters || {};
        for (const key of ["industry", "sector", "industry_kw", "name_kw"]) {
          if (filters[key]) labels.push(`${key.replace("_kw", "")}=${filters[key]}`);
        }
        if (filters.unmapped_excluded) labels.push(`${filters.unmapped_excluded} unmapped skipped`);
        if (data.sessions_scanned) labels.push(`${data.sessions_scanned} sessions read`);
        if (data.truncated) labels.push(`top ${data.total} of ${data.filtered_total} matches`);
        source.textContent = labels.filter(Boolean).join(" · ");
      } else if (source) {
        const labels = (data.industries || []).map(name =>
          data.industry_ranks?.[name] ? `#${data.industry_ranks[name]} ${name}` : name);
        if (data.scope) labels.push(data.scope === "market" ? "Market constituents" : "Strategy holdings");
        if (data.market_as_of) labels.push(`Prices ${data.market_as_of} (${data.currency})`);
        if (data.scope === "market" && data.held_count != null) labels.push(`${data.held_count} held`);
        if (data.holdings_available === false) labels.push("Holdings data unavailable");
        if (data.as_of) labels.push(`Strategy ${data.as_of}`);
        for (const {field, dates} of data.trade_date_windows || []) {
          if (!dates.length) continue;
          const range = dates.length <= 5 ? dates.join(", ")
            : `${dates.at(-1)} to ${dates[0]} (${dates.length} sessions)`;
          labels.push(`${field}: ${range}`);
        }
        if (data.ranking_view && data.ranking_view !== data.view && data.ranking_as_of) {
          labels.push(`${viewLabels[data.ranking_view]} ranking ${data.ranking_as_of}`);
        }
        if (data.holdings_view && data.holdings_view !== data.view && data.holdings_as_of) {
          labels.push(`${viewLabels[data.holdings_view]} holdings ${data.holdings_as_of}`);
        }
        source.textContent = labels.join(" · ");
        source.hidden = !labels.length;
      }
      showQueryTable(content, data);
    }

    render();
    if (!pagination || (!data.offset && data.next_offset == null)) return;

    const controls = node("nav", undefined, parent);
    controls.className = "table-pagination";
    controls.setAttribute("aria-label", "Table pagination");
    const previous = node("button", "Previous", controls);
    const next = node("button", "Next", controls);
    previous.type = next.type = "button";
    const status = node("span", undefined, controls);
    status.setAttribute("role", "status");

    function updateButtons() {
      previous.disabled = !data.offset;
      next.disabled = data.next_offset == null;
    }

    async function load(offset) {
      previous.disabled = next.disabled = true;
      status.textContent = "Loading…";
      try {
        data = await api(prefix + "/table-page", {...pagination, tool, offset});
        render();
        status.textContent = "";
      } catch (error) {
        status.textContent = error.message;
      } finally {
        updateButtons();
      }
    }

    previous.addEventListener("click", () => load(Math.max(0, data.offset - pagination.limit)));
    next.addEventListener("click", () => load(data.next_offset));
    updateButtons();
  }

  function settingsRows(value, path, rows) {
    if (value !== null && typeof value === "object") {
      const entries = Object.entries(value);
      if (entries.length) {
        for (const [key, item] of entries) {
          const parameter = Array.isArray(value) ? `${path}[${key}]` : path ? `${path}.${key}` : key;
          settingsRows(item, parameter, rows);
        }
        return;
      }
    }
    rows.push([path, typeof value === "string" && value ? value : JSON.stringify(value)]);
  }

  function showSettings(data, container) {
    const parent = card("Strategy settings", false, container);
    if (data.source === "active" || data.source === "default") {
      node("p", data.source === "active" ? "Active configuration" : "Default configuration", parent)
        .className = "query-table-caption";
    }
    const entries = Object.entries(data.parameters || {});
    if (!entries.length) node("p", "No settings parameters available.", parent);
    for (const [name, parameters] of entries) {
      const group = node("section", undefined, parent);
      group.className = "settings-parameter-group";
      const title = name.replaceAll("_", " ");
      node("h3", title.charAt(0).toUpperCase() + title.slice(1), group);
      const rows = [];
      const nested = parameters !== null && typeof parameters === "object" &&
        !Array.isArray(parameters) && Object.keys(parameters).length > 0;
      settingsRows(parameters, nested ? "" : name, rows);
      table(group, ["Parameter", "Value"], rows);
    }
    details(parent, "Raw JSON", data);
  }

  function showResult({tool, data, title, pagination}, container = messages) {
    if (tool === "get_settings") {
      showSettings(data, container);
      return;
    }
    if (tool === "query_strategy_data") {
      const parent = card(`${viewLabels[data.view]} · ${title || "Data query"}`, false, container);
      showPagedTable(parent, tool, data, pagination);
      return;
    }
    if (tool === "market_screen") {
      // The market is already the leading half of the title, so the instrument label must
      // describe the product type only; "stock" in a cn screen is not another "A-share".
      // Copy stays Chinese to match this card's Chinese column headers.
      const instrument = {stock: "股票", etf: "ETF", any: "全部标的"}[data.instrument] || data.instrument;
      const parent = card(`${data.market === "cn" ? "A股" : "美股"}筛选 · ${instrument}`, false, container);
      showPagedTable(parent, tool, data, pagination);
      return;
    }
    if (tool === "get_trade_date") {
      const market = data.market === "cn" ? "A-share" : "US";
      const parent = card(`${market} trading date`, false, container);
      node("p", `${data.trade_date} · ${data.offset ? `T−${data.offset}` : "T"} as of ${data.as_of}`, parent);
      return;
    }
    if (tool === "chart_error") {
      card(`${viewLabels[data.view]} · Could not load ${chartLabels[data.kind] || data.kind}`, false, container);
      return;
    }
    if (tool === "table_catalog") {
      const parent = card("Available strategy tables", false, container);
      if (data.unavailable) node("p", "The requested table is unavailable on this page.", parent);
      for (const view of data.views) {
        node("h3", view.title, parent);
        table(parent, ["Table", "Ask for"], (view.table_catalog || []).map(item => [
          item.title, `获取${view.name_zh}${item.aliases[0]}`,
        ]));
      }
      return;
    }
    if (tool === "search_instruments") {
      const market = data.market === "cn" ? "A-share" : "US";
      const parent = card(`${market} ${data.kind === "etf" ? "ETF" : "instrument"} matches`, false, container);
      showPagedTable(parent, tool, data, pagination);
      return;
    }
    if (tool === "get_industry_constituents") {
      const market = data.market === "cn" ? "A-share" : "US";
      const parent = card(`${market} industry constituents`, false, container);
      showPagedTable(parent, tool, data, pagination);
      return;
    }
    if (tool === "list_views" && Array.isArray(data.views) && data.views.every(view => view.chart_catalog)) {
      const parent = card("Available charts", false, container);
      for (const view of data.views) {
        node("h3", `${view.title} (${view.view})`, parent);
        node("p", `Show all ${view.title} charts · 获取${view.name_zh}所有图表`, parent);
        table(parent, ["Chart", "Ask for"], view.chart_catalog.map(({kind, title, aliases}) => [
          `${title} (${kind})`, `获取${view.name_zh}${aliases.find(name => /[\u3400-\u9fff]/.test(name)) || title}`,
        ]));
      }
      return;
    }
    if (tool === "session_status") {
      const parent = card("Current session", false, container);
      const labels = {submit_backtest: "Backtest", submit_analysis: "AI analysis",
        run_cron_task: "Scheduled task", update_settings: "Settings change",
        create_dash_user: "User creation", reset_dash_user_password: "Password reset"};
      if (data.pending) node("p", `${labels[data.pending]} is awaiting confirmation.`, parent);
      if (!data.jobs.length) {
        node("p", "No tasks have been submitted in this session.", parent);
      } else {
        const types = {backtest: "Backtest", analysis: "AI analysis", cron: "Scheduled task"};
        const statuses = {queued: "Queued", running: "Running", done: "Complete", failed: "Failed", not_found: "Expired"};
        table(parent, ["Type", "Task ID", "Status"],
          data.jobs.map(job => [types[job.kind], job.id, statuses[job.status] || job.status]));
      }
      return;
    }
    if (tool === "get_chart") {
      const heading = title || `${viewLabels[data.view] || data.view} · ${chartLabels[data.kind] || "Chart"}`;
      const parent = card(heading, false, container);
      parent.classList.add("chart-card");
      const url = new URL(data.view_url, window.location.origin);
      const valid = url.protocol === "https:" || (url.protocol === "http:" && url.hostname === "127.0.0.1");
      if (!valid || !/^\/charts\/[a-f0-9]{32}$/.test(url.pathname)) {
        node("p", "This chart link is invalid.", parent);
        return;
      }
      const chart = node("iframe");
      chart.title = heading;
      chart.sandbox = "allow-scripts";
      chart.referrerPolicy = "no-referrer";
      parent.append(chart);
      chartFrames.set(chart.contentWindow, chart);
      const embeddedUrl = new URL(url);
      embeddedUrl.searchParams.set("embed", "mobile-chat");
      embeddedUrl.searchParams.set("viewport", narrowChartViewport.matches ? "narrow" : "wide");
      chart.addEventListener("load", () => sendChartViewport(chart));
      chart.src = embeddedUrl.href;
      const link = node("a", "Open chart in a new tab", parent);
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      if (data.figure) details(parent, "Chart data", data.figure);
      return;
    }
    if (tool === "get_dashboard") {
      const parent = card(`${viewLabels[data.view] || data.view} · ${data.as_of || "Strategy overview"}`);
      const latest = data.latest || {};
      const shown = { "Positions": latest.stock_cnt, "Total assets": latest.final_value, "Cash": latest.cash };
      table(parent, ["Metric", data.currency || "Value"], Object.entries(shown));
      details(parent, "Full data", data);
      return;
    }
    if (tool === "list_cron_tasks" && Array.isArray(data.jobs)) {
      const parent = card("Scheduled tasks", false, container);
      if (data.jobs.length) {
        table(parent, ["Task", "Cron expression"], data.jobs.map(job => [cronLabels[job.name] || job.name, job.schedule]));
        details(parent, "Full data", data);
      } else {
        node("p", "No matching scheduled tasks.", parent);
      }
      return;
    }
    if (tool === "get_scheduled_strategy_status") {
      const parent = card(`${cronLabels[data.task] || data.task} · Execution log`, false, container);
      const status = {completed: "Complete", error_in_log: "Error recorded",
        unconfirmed: "Completion unconfirmed", unavailable: "Log unavailable"};
      const metadata = [["Source", data.source], ["Status", status[data.status]]];
      if (data.log_updated_at) metadata.push(["Log updated", data.log_updated_at]);
      if (data.elapsed) metadata.push(["Elapsed", data.elapsed]);
      table(parent, ["Field", "Value"], metadata);
      if (data.evidence.length) {
        const entries = node("ul", null, parent);
        for (const line of data.evidence) node("li", line, entries);
      }
      return;
    }
    if (tool === "cron_preview") {
      const parent = card("Scheduled task preview", false, container);
      node("p", cronLabels[data.task] || data.task, parent);
      const args = Object.entries(data.args || {});
      if (args.length) table(parent, ["Parameter", "Value"], args.map(([key, value]) => [key, JSON.stringify(value)]));
      else node("p", "This run would use the script defaults.", parent);
      return;
    }
    const titles = {query_table: "Holdings", list_cron_tasks: "Scheduled tasks",
      list_views: "Strategy views", get_backtest: "Backtest data", get_job: "Task status",
      list_analysis_presets: "AI analysis presets", list_backtest_candidates: "Backtest candidates"};
    const heading = tool === "query_table" && data.title
      ? `${data.view_title || viewLabels[data.view]} · ${data.title}` : titles[tool] || "Results";
    const parent = card(heading, false, container);
    if (tool === "query_table") {
      showPagedTable(parent, tool, data, pagination);
    } else {
      details(parent, "View data", data);
      parent.querySelector("details").open = true;
    }
  }

  function showInstrumentSelection({term, request, matches, analysis}) {
    const parent = card(analysis ? "Choose an analysis instrument" : "Choose a backtest instrument");
    node("p", `“${term}” matches ${matches.length} instruments. Select a symbol to edit your request.`, parent);
    table(parent, ["Symbol", "Name"], matches);
    const index = request.toLowerCase().indexOf(term.toLowerCase());
    if (index < 0) return;
    const rows = parent.querySelectorAll("tbody tr");
    matches.forEach(([symbol], i) => {
      const cell = rows[i].cells[0];
      cell.textContent = "";
      const button = node("button", symbol, cell);
      button.type = "button";
      button.addEventListener("click", () => {
        question.value = request.slice(0, index) + symbol + request.slice(index + term.length);
        question.focus();
      });
    });
  }

  function storeResult(turn, result) {
    // A chart's sandboxed frame loads by URL. Avoid persisting an entire figure.
    if (result.tool === "get_chart") {
      const {view, kind, view_url} = result.data;
      turn.results.push({tool: result.tool, title: result.title, data: {view, kind, view_url}});
    } else {
      turn.results.push(result);
    }
  }

  function showTranscript() {
    for (const turn of transcript) {
      if (typeof turn?.text !== "string") continue;
      const from = messages.children.length;
      card(turn.text, true);
      const parent = card(turn.heading || "Result");
      turnHeadings.set(turn, parent.querySelector("h2"));
      if (turn.reply) node("p", turn.reply, parent);
      const deferredResults = replayDisplayItems(turn, parent);
      for (const [index, result] of (turn.results || []).entries()) {
        if (!deferredResults.has(index)) showResult(result);
      }
      if (turn.omittedResults) node("p", "Some results were too large to restore.", parent);
      if (turn.selection) showInstrumentSelection(turn.selection);
      // Stamp every top-level card this round produced (including tables and charts, which
      // are siblings of the round, not children), so ordering survives a later merge.
      tagLatest(turn.at, from);
    }
  }

  function currentTheme() {
    return matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  // Restore performance: rebuilt rounds re-request their tables/charts. Doing that eagerly
  // for every round on load is what makes a refresh stutter (a burst of requests, one MCP
  // session each, plus every chart iframe booting at once). Instead, restored items wait for
  // an explicit click and are fetched in ONE batched request, with a global in-flight cap.
  const restoreQueue = [];
  let restoreInFlight = 0;
  const RESTORE_CONCURRENCY = 3;

  function restoreAcquire(task) {
    if (restoreInFlight < RESTORE_CONCURRENCY) { restoreInFlight += 1; task(); }
    else { restoreQueue.push(task); }
  }

  function restoreRelease() {
    restoreInFlight -= 1;
    const next = restoreQueue.shift();
    if (next) { restoreInFlight += 1; next(); }
  }

  function resetRestoreScheduler() {
    restoreQueue.length = 0;
    restoreInFlight = 0;
  }

  function restoreItemPayload(item) {
    if (item.tool === "get_chart") {
      return {type: "chart", view: item.view, kind: item.kind, run_id: item.run_id,
        symbol: item.symbol, days: item.days, theme: currentTheme()};
    }
    return {type: "table", tool: item.tool, args: item.args || {}};
  }

  function applyRestoredItem(slot, item, result) {
    if (!slot) return;
    if (result && result.ok) {
      const payload = {tool: item.tool, data: result.data, title: item.title};
      if (item.tool !== "get_chart") payload.pagination = item.args || {};
      showResult(payload, slot);
    } else {
      card(`${item.title || "Result"} · no longer available`, false, slot);
    }
  }

  async function loadRoundItems(turn, slots, items) {
    const signal = sessionController.signal;
    try {
      const data = await api(conversationPath("/conversation/data"),
        {items: items.map(restoreItemPayload)}, signal);
      const results = data && Array.isArray(data.results) ? data.results : null;
      if (!results) throw new Error("incomplete restore payload");
      results.forEach((result, index) => applyRestoredItem(slots[index], items[index], result));
    } catch (error) {
      if (signal.aborted) return;
      if ([401, 403, 404].includes(error.status)) {
        items.forEach((item, index) =>
          card(`${item.title || "Result"} · no longer available`, false, slots[index]));
        return;
      }
      // Fallback to the previous per-item behavior (each request still throttled).
      items.forEach((item, index) => restoreAcquire(() => {
        fillDisplayItem(slots[index], item).finally(restoreRelease);
      }));
    } finally {
      restoreRelease();
    }
  }

  function replayDisplayItems(turn, parent) {
    const items = turn.items || [];
    const results = turn.results || [];
    const groups = {chart: [], table: []};
    const consumedItems = new Set();
    const deferredResults = new Set();

    items.forEach(item => {
      groups[item.tool === "get_chart" ? "chart" : "table"].push({item});
    });
    results.forEach((result, resultIndex) => {
      const match = items.findIndex((item, itemIndex) =>
        !consumedItems.has(itemIndex) && item.tool === result.tool);
      if (match >= 0) {
        consumedItems.add(match);
        deferredResults.add(resultIndex);
        return;
      }
      const category = result.tool === "get_chart" ? "chart"
        : result.tool === "query_table" ? "table" : null;
      if (category) {
        groups[category].push({result});
        deferredResults.add(resultIndex);
      }
    });

    for (const category of ["chart", "table"]) {
      const entries = groups[category];
      if (!entries.length) continue;
      const holdings = category === "table" &&
        entries.every(entry => (entry.item || entry.result).tool === "query_table");
      const title = category === "chart" ? "Charts" : holdings ? "Holdings" : "Tables";
      const action = card(title, false, parent.parentElement || messages);
      const slots = entries.map(() => node("div", undefined, messages));
      const remoteEntries = entries.map((entry, index) => ({...entry, slot: slots[index]}))
        .filter(entry => entry.item);
      const cachedEntries = entries.map((entry, index) => ({...entry, slot: slots[index]}))
        .filter(entry => entry.result);
      const button = node("button", category === "chart" ? "Load charts"
        : holdings ? "Load holdings" : "Load tables", action);
      button.type = "button";
      button.addEventListener("click", () => {
        action.remove();
        for (const entry of cachedEntries) showResult(entry.result, entry.slot);
        if (remoteEntries.length) {
          restoreAcquire(() => loadRoundItems(turn, remoteEntries.map(entry => entry.slot),
            remoteEntries.map(entry => entry.item)));
        }
      }, {once: true});
    }
    return deferredResults;
  }

  async function fillDisplayItem(slot, item) {
    const signal = sessionController.signal;
    try {
      if (item.tool === "get_chart") {
        const data = await api(conversationPath("/charts"), {
          view: item.view, kind: item.kind, run_id: item.run_id, symbol: item.symbol,
          days: item.days, theme: currentTheme(),
        }, signal);
        showResult({tool: "get_chart", data, title: item.title}, slot);
      } else {
        const data = await api(conversationPath("/table-page"),
          {tool: item.tool, ...(item.args || {})}, signal);
        showResult({tool: item.tool, data, title: item.title, pagination: item.args}, slot);
      }
    } catch (error) {
      if (signal.aborted) return;
      card(`${item.title || "Result"} · no longer available`, false, slot);
    }
  }

  function tagLatest(at, from) {
    // Stamp the cards a primitive or round appended since `from`, so they sort by their
    // real time instead of by arrival. Already-stamped siblings (earlier rounds) are left.
    if (!Number.isFinite(at)) return;
    for (let index = messages.children.length - 1; index >= from; index -= 1) {
      const child = messages.children[index];
      if (child.nodeType === 1 && !child.dataset.at) child.dataset.at = at;
    }
  }

  function stabilizeOrder() {
    // One stable sort by wall-clock stamp. Rounds, task cards and receipts carry a stamp;
    // untouched live nodes (no stamp) keep their relative place, so this never reorders an
    // in-flight reply.
    const ordered = [...messages.children].map((child, index) => [child, index]).sort(([a, ai], [b, bi]) => {
      const left = Number(a.dataset?.at);
      const right = Number(b.dataset?.at);
      if (Number.isFinite(left) && Number.isFinite(right) && left !== right) return left - right;
      return ai - bi;
    });
    for (const [child] of ordered) messages.append(child);
  }

  function settleTurn(turn, message) {
    if (!turn) return;
    turn.heading = message;
    turn.awaitingConfirmation = false;
    const heading = turnHeadings.get(turn);
    if (heading) heading.textContent = message;
    saveConversation();
  }

  function executionLog(parent) {
    const execution = node("details", undefined, parent);
    execution.open = true;
    execution.hidden = true;
    execution.className = "task-activity";
    node("summary", "Execution log", execution);
    const log = node("pre", L.waiting_output, execution);
    log.className = "cron-log task-activity-scroll";
    log.tabIndex = 0;
    log.setAttribute("aria-label", "Recent execution log");
    let logOffset = -1;
    function renderLog(snapshot, append = false) {
      if (!snapshot || snapshot.offset < logOffset) return;
      execution.hidden = false;
      const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight <= 24;
      if (snapshot.text && (append || snapshot.text !== log.textContent)) {
        log.textContent = append && logOffset >= 0 ? log.textContent + "\n" + snapshot.text : snapshot.text;
        if (atBottom) log.scrollTop = log.scrollHeight;
      }
      logOffset = snapshot.offset;
    }
    return {execution, renderLog};
  }

  function watchScheduled(task) {
    if (!Object.hasOwn(cronLabels, task) || scheduledStreams.has(task)) return;
    const parent = card(`${cronLabels[task]} · ${L.live_execution_log}`);
    const current = node("p", L.connecting_task, parent);
    current.setAttribute("role", "status");
    const source = node("p", undefined, parent);
    source.hidden = true;
    const {execution, renderLog} = executionLog(parent);
    const path = `${prefix}/scheduled-logs/${encodeURIComponent(task)}`;
    let watchId;
    let stream;
    let connectedBefore = false;
    let cursor = 0;
    let retryTimer;
    let retries = 0;
    const labels = {
      running: "Running",
      done: "Complete",
      failed: "Failed",
      not_running: "No scheduled run is active.",
      unconfirmed: "The run ended without a completion record.",
      unavailable: "The execution log is unavailable.",
      disconnected: "The connection closed. The run's final status is unknown.",
    };
    function render(data) {
      current.textContent = labels[data.status] || "Awaiting status";
      if (data.source) {
        source.hidden = false;
        source.textContent = `Source · ${data.source}`;
      }
      if (data.status === "running") execution.hidden = false;
    }
    function close() {
      clearTimeout(retryTimer);
      stream?.close();
      stream = undefined;
    }
    function finish(data) {
      render(data);
      if (data.error) node("p", data.error, parent);
      close();
      scheduledStreams.delete(task);
    }
    function connect() {
      if (!watchId || document.hidden || stream || scheduledStreams.get(task) !== subscription) return;
      const params = new URLSearchParams({watch_id: watchId});
      if (connectedBefore) {
        params.set("after", String(cursor));
        current.textContent = "Reconnecting…";
      }
      connectedBefore = true;
      const connection = new EventSource(`${path}/events?${params}`);
      stream = connection;
      function listen(event, receive) {
        connection.addEventListener(event, message => {
          if (stream !== connection) return;
          const data = JSON.parse(message.data);
          if (data.cursor != null) {
            if (data.cursor <= cursor) return;
            cursor = data.cursor;
          }
          retries = 0;
          receive(data);
        });
      }
      listen("state", render);
      listen("cron_log", data => {
        render({status: "running"});
        renderLog(data, true);
      });
      listen("complete", finish);
      listen("unavailable", data => finish({...data, status: "unavailable"}));
      connection.onopen = () => {
        if (stream === connection && cursor) render({status: "running"});
      };
      connection.onerror = () => {
        if (stream !== connection) return;
        close();
        if (document.hidden) return;
        if (retries >= 3) {
          render({status: "disconnected"});
          return;
        }
        current.textContent = "Reconnecting…";
        retryTimer = setTimeout(connect, 500 * 2 ** retries++);
      };
    }
    const subscription = {close, onVisibilityChange() {
      if (document.hidden) close();
      else {
        retries = 0;
        connect();
      }
    }};
    scheduledStreams.set(task, subscription);
    api(`${path}/watch`, {}).then(data => {
      watchId = data.watch_id;
      connect();
    }).catch(error => {
      if (scheduledStreams.get(task) === subscription) finish({status: "unavailable", error: error.message});
    });
  }

  document.addEventListener("visibilitychange", () => {
    for (const subscription of scheduledStreams.values()) subscription.onVisibilityChange();
  });

  function watch(jobId, kind, snapshot) {
    if (displayedJobs.has(jobId)) return;
    displayedJobs.add(jobId);
    let taskKind = kind;
    const parent = card(L.task_progress);
    node("p", jobId, parent).className = "task-id";
    const current = node("p", L.connecting_task, parent);
    current.setAttribute("role", "status");
    const activity = node("details", undefined, parent);
    activity.className = "task-activity";
    activity.open = true;
    node("summary", L.activity, activity);
    const feed = node("div", undefined, activity);
    feed.className = "task-activity-scroll";
    feed.tabIndex = 0;
    feed.setAttribute("role", "region");
    feed.setAttribute("aria-label", "Task activity");
    feed.setAttribute("aria-live", "off");
    const progress = node("ul", undefined, feed);
    const reasoning = node("div", undefined, feed);
    const reasoningPanels = new Map();
    const {execution, renderLog} = executionLog(parent);
    const summary = node("div", undefined, parent);
    const analysisPreview = node("div", undefined, feed);
    analysisPreview.hidden = true;
    node("h2", "Answer in progress", analysisPreview);
    const analysisText = node("div", undefined, analysisPreview);
    analysisText.className = "ai-summary-response";
    const charts = node("div", undefined, messages);
    const shown = new Set();
    let followActivity = true;
    feed.addEventListener("scroll", () => {
      followActivity = feed.scrollHeight - feed.scrollTop - feed.clientHeight <= 24;
    }, {passive: true});
    function scrollActivity() {
      if (followActivity) feed.scrollTop = feed.scrollHeight;
    }
    function updateAnalysisPreview(text, html) {
      renderMarkdown(analysisText, text, html);
      analysisPreview.hidden = !text;
      scrollActivity();
    }
    function updateReasoning(summaries) {
      for (const [key, title] of [["planner", "Query planner summary"], ["answer", "Analysis reasoning summary"]]) {
        const text = summaries[key];
        if (typeof text !== "string" || !text) continue;
        if (!reasoningPanels.has(key)) {
          const section = node("section", undefined, reasoning);
          section.className = "task-reasoning";
          node("h3", title, section);
          reasoningPanels.set(key, node("p", undefined, section));
        }
        reasoningPanels.get(key).textContent = text;
      }
      scrollActivity();
    }
    let rememberedBacktest = false;
    function render(data, isFinal = false) {
      if (data.kind === "backtest") taskKind = "backtest";
      if (data.kind === "cron") {
        taskKind = "cron";
        execution.hidden = false;
        renderLog(data.cron_log);
        if (!isFinal) scheduleStatusCheck();
      }
      const labels = {queued: "Queued", running: "Running", charting: "Backtest complete. Preparing charts…",
        done: "Complete", failed: "Failed", not_found: "Task not found"};
      const label = labels[data.status] || data.status || "Awaiting status";
      if (current.textContent !== label) current.textContent = label;
      for (const message of Array.isArray(data.progress) ? data.progress : [data.progress]) {
        if (message) add(message);
      }
      if (data.analysis_reasoning) updateReasoning(data.analysis_reasoning);
      if (isFinal || data.analysis_preview) {
        updateAnalysisPreview(isFinal ? "" : data.analysis_preview, isFinal ? undefined : data.analysis_preview_html);
      }
      if (isFinal && data.error) node("p", data.error, summary);
      if (isFinal && data.result?.analysis) {
        node("h2", "AI analysis results", summary);
        const answer = node("div", undefined, summary);
        answer.className = "ai-summary-response";
        renderMarkdown(answer, data.result.analysis, data.result.analysis_html);
        if (data.result.local_data && data.result.local_query) {
          showResult({tool: "query_strategy_data", data: data.result.local_data, title: "Analysis data",
            pagination: {query: data.result.local_query, limit: 25}}, summary);
        }
      } else if (isFinal && data.result) {
        details(summary, "Task result", data.result);
      }
      if (taskKind === "backtest" && ["charting", "done"].includes(data.status) && data.symbols?.length) {
        if (!rememberedBacktest && data.status === "done") {
          lastBacktestId = jobId;
          rememberedBacktest = true;
        }
        summary.replaceChildren();
        const currency = data.market === "us" ? "USD" : "CNY";
        const money = new Intl.NumberFormat("en", {style: "currency", currency});
        const format = value => typeof value === "number" ? money.format(value) : "—";
        const pct = typeof data.return_pct === "number" ? `${data.return_pct.toFixed(2)}%` : "—";
        table(summary, ["Backtest metric", "Result"], [
          ["Symbols", data.symbols.join(", ")], ["Backtest date", data.start_date ? `${data.start_date} → ${data.date}` : data.date],
          ["Return", pct], ["Ending portfolio value", format(data.total_value)], ["Ending cash", format(data.cash)]
        ]);
        if (isFinal) details(summary, "Backtest details", data);
      }
    }
    function add(message) {
      if (!shown.has(message)) {
        shown.add(message);
        node("li", message, progress);
        if (progress.childElementCount > 80) {
          shown.delete(progress.firstChild.textContent);
          progress.firstChild.remove();
        }
        scrollActivity();
      }
    }
    let finished = false;
    let stream;
    let statusTimer;
    let checkingStatus = false;
    function finish() {
      finished = true;
      clearTimeout(statusTimer);
      stream?.close();
      running.delete(jobId);
    }
    function complete(data) {
      if (finished) return;
      render(data, true);
      finish();
    }
    function scheduleStatusCheck(delay = 5000) {
      if (finished || statusTimer != null || checkingStatus) return;
      statusTimer = setTimeout(checkCronStatus, delay);
    }
    async function checkCronStatus() {
      statusTimer = undefined;
      checkingStatus = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 10000);
      try {
        const data = await api(conversationPath(path), undefined, controller.signal);
        if (finished) return;
        if (activeJobStatuses.has(data.status)) render(data);
        else complete(data);
      } catch (error) {
        if (finished) return;
        if ([401, 403, 404].includes(error.status)) {
          current.textContent = error.message;
          finish();
        } else {
          current.textContent = "Reconnecting to task status…";
        }
      } finally {
        clearTimeout(timeout);
        checkingStatus = false;
        scheduleStatusCheck();
      }
    }
    const path = `/jobs/${encodeURIComponent(jobId)}`;
    const shownCharts = new Set();
    let reconnectAttempts = 0;
    function openStream() {
      const source = new EventSource(conversationPath(path + "/events"));
      stream = source;
      running.set(jobId, finish);
      function listen(event, handler) {
        source.addEventListener(event, ({data}) => {
          if (!finished && stream === source) handler(JSON.parse(data));
        });
      }
      listen("state", data => {
        reconnectAttempts = 0;
        render(data);
      });
      listen("progress", data => add(data.message));
      listen("analysis_preview", data => updateAnalysisPreview(data.text, data.html));
      listen("analysis_reasoning", updateReasoning);
      listen("cron_log", renderLog);
      listen("tool", data => {
        const message = toolMessage(data);
        if (message) add(message);
      });
      listen("chart", result => {
        if (shownCharts.has(result.title)) return;
        shownCharts.add(result.title);
        showResult(result, charts);
      });
      listen("complete", complete);
      function disconnected() {
        if (finished || stream !== source) return;
        source.close();
        stream = undefined;
        if (taskKind === "cron") scheduleStatusCheck(0);
        else retryFromSnapshot();
      }
      source.addEventListener("unavailable", disconnected, {once: true});
      source.onerror = disconnected;
    }
    async function retryFromSnapshot() {
      statusTimer = undefined;
      if (finished) return;
      reconnectAttempts += 1;
      try {
        const data = await api(conversationPath(path));
        if (finished) return;
        const active = activeJobStatuses.has(data.status);
        const needsCharts = data.kind === "backtest" && data.status === "done";
        if (!active && !needsCharts) return complete(data);
        render(data);
        if (reconnectAttempts <= 3) {
          openStream();
          return;
        }
      } catch (error) {
        if (finished) return;
        current.textContent = error.message;
        if ([401, 403, 404].includes(error.status)) return finish();
        if (reconnectAttempts <= 3) {
          current.textContent = "Reconnecting to task status…";
          statusTimer = setTimeout(retryFromSnapshot, 1200);
          return;
        }
      }
      const retry = node("button", "Reconnect", parent);
      retry.addEventListener("click", () => {
        retry.remove();
        reconnectAttempts = 0;
        retryFromSnapshot();
      }, {once: true});
    }
    if (snapshot && !activeJobStatuses.has(snapshot.status)) {
      // A restored result can be read from its snapshot. Generate charts only on request.
      complete(snapshot);
      if (taskKind === "backtest" && snapshot.status === "done") {
        const button = node("button", "Load charts", parent);
        button.addEventListener("click", () => {
          button.remove();
          finished = false;
          openStream();
        }, {once: true});
      }
      return;
    }
    if (snapshot) render(snapshot);
    openStream();
    if (taskKind === "cron") scheduleStatusCheck();
  }

  function cronForm(preview, parent) {
    node("p", cronLabels[preview.task] || preview.task, parent);
    if (preview.schedule) node("p", `Schedule: ${preview.schedule}`, parent).className = "cron-hint";
    node("p", "Review the parameters for this run. Blank fields use the configured or script defaults.", parent)
      .className = "cron-hint";
    const form = node("form", undefined, parent);
    form.className = "cron-form";
    const grid = node("div", undefined, form);
    grid.className = "cron-fields";
    const readers = [];
    for (const field of preview.fields || []) {
      const value = preview.args[field.name];
      const block = node("fieldset", undefined, grid);
      const title = node("legend", field.label, block);
      const id = `${preview.id}-${field.name}`;
      title.id = id;
      if (field.type === "multi_choice") {
        const choices = node("div", undefined, block);
        choices.className = "cron-choices";
        const options = field.choices.map(choice => {
          const label = node("label", undefined, choices);
          const input = node("input", undefined, label);
          input.type = "checkbox";
          input.value = choice;
          input.checked = value?.includes(choice) || false;
          node("span", choice, label);
          return input;
        });
        choices.addEventListener("change", event => {
          if (!event.target.checked) return;
          for (const input of options) {
            if (input !== event.target && (event.target.value === "all" || input.value === "all")) input.checked = false;
          }
        });
        readers.push([field.name, () => options.filter(input => input.checked).map(input => input.value)]);
      } else {
        const wrapper = field.type === "boolean" ? node("label", undefined, block) : block;
        const control = node(field.type === "choice" ? "select" : "input", undefined, wrapper);
        control.setAttribute("aria-labelledby", id);
        control.setAttribute("aria-describedby", `${id}-help`);
        if (field.type === "boolean") {
          wrapper.className = "cron-toggle";
          control.type = "checkbox";
          control.checked = value === true;
          node("span", "Enabled", wrapper);
          readers.push([field.name, () => control.checked]);
        } else if (field.type === "choice") {
          node("option", "Configured or script default", control).value = "";
          for (const choice of field.choices) node("option", choice, control).value = choice;
          control.value = value ?? "";
          readers.push([field.name, () => control.value]);
        } else {
          control.type = {date: "date", integer: "number"}[field.type] || "text";
          if (field.type === "integer") {
            control.min = field.minimum;
            control.max = field.maximum;
            control.step = 1;
            control.placeholder = `${field.minimum}–${field.maximum}`;
          } else if (field.type === "symbols") {
            control.autocapitalize = "characters";
            control.spellcheck = false;
          }
          control.value = Array.isArray(value) ? value.join(", ") : value ?? "";
          readers.push([field.name, () => {
            if (field.type === "symbols") return control.value.trim().split(/[\s,，]+/).filter(Boolean);
            if (field.type === "integer" && control.value !== "") return control.valueAsNumber;
            return control.value;
          }]);
        }
      }
      const fallback = preview.defaults?.[field.name];
      const defaultText = Array.isArray(fallback) ? fallback.join(", ") : fallback;
      node("small", fallback == null ? field.help : `${field.help} Crontab: ${defaultText}.`, block).id = `${id}-help`;
    }
    return {
      form,
      setDisabled(disabled) {
        for (const group of form.querySelectorAll("fieldset")) group.disabled = disabled;
      },
      values() {
        if (!readers.length) return preview.args;
        return Object.fromEntries(readers.map(([name, read]) => [name, read()])
          .filter(([, value]) => Array.isArray(value) ? value.length : value !== ""));
      },
    };
  }

  function showSubmissionResult(parent, response, onSettled, accountMessage) {
    if (response.status === "rejected" || response.status === "failed") {
      parent.replaceChildren(node("p", response.detail || "The confirmed action was rejected."));
      onSettled("The confirmed action failed.");
      return true;
    }
    if (response.status !== "accepted" && !response.job && !response.saved && !response.account) return false;
    const label = accountMessage || (response.saved?.status === "unchanged" ? "The settings already match the requested values."
      : response.saved?.cron_status === "updated" ? "Settings saved and crontab updated."
      : response.saved === true ? "Account change saved."
      : response.saved ? "Settings saved." : response.job ? "Task submitted." : "Confirmed request complete.");
    parent.replaceChildren(node("p", label));
    onSettled(accountMessage || (response.saved ? "Settings request complete." : "Task confirmed."));
    if (response.job) watch(response.job.job_id, response.job.kind);
    if (response.saved && typeof response.saved === "object") details(parent, "Save details", response.saved);
    return true;
  }

  function watchSubmission(id, parent, onSettled, accountMessage) {
    if (displayedSubmissions.has(id)) return;
    displayedSubmissions.add(id);
    const current = sessionController.signal;
    const message = node("p", "Checking the submission receipt…", parent);
    message.setAttribute("role", "status");
    const checkButton = node("button", "Check submission", parent);
    let checks = 0;
    let timer;
    async function check() {
      clearTimeout(timer);
      if (current.aborted || !parent.isConnected || checkButton.disabled) return;
      checkButton.disabled = true;
      try {
        const receipt = await api(conversationPath(`/submissions/${encodeURIComponent(id)}`));
        if (current.aborted) return;
        if (showSubmissionResult(parent, receipt, onSettled, accountMessage)) {
          keepSubmissionId(id, false);
          return;
        }
        message.textContent = receipt.status === "submitting" ? "The submission is being processed."
          : "The submission outcome is unknown. Check its status before starting a new request.";
      } catch (error) {
        if (current.aborted) return;
        message.textContent = error.status === 404 ? "No submission receipt is available yet."
          : "The submission status could not be checked.";
      }
      checkButton.disabled = false;
      if (++checks < 5) timer = setTimeout(check, 1500);
    }
    current.addEventListener("abort", () => clearTimeout(timer), {once: true});
    checkButton.addEventListener("click", check);
    check();
  }

  function showConfirmationResponse(parent, response, id, onSettled, accountMessage) {
    if (!parent.isConnected) return;
    if (showSubmissionResult(parent, response, onSettled, accountMessage)) {
      keepSubmissionId(id, false);
      displayedSubmissions.add(id);
    } else {
      watchSubmission(response.submission_id || id, parent, onSettled, accountMessage);
    }
  }

  function uncertainSubmission(error) {
    return !error.status || error.status >= 500;
  }

  function accountConfirmation(preview, onSettled) {
    if (typeof preview.id !== "string") {
      throw new Error("The account preview is incomplete. Ask for the operation again.");
    }
    const creating = preview.tool === "create_dash_user";
    const [title, action, complete] = accountActions[preview.tool];
    const parent = card(title);
    parent.classList.add("confirmation");
    const form = node("form", undefined, parent);
    form.className = "account-form";
    const fields = node("div", undefined, form);
    fields.className = "account-fields";
    function input(label, attrs) {
      const group = node("label", label, fields);
      return Object.assign(node("input", undefined, group), attrs);
    }
    const username = input("Username", {
      type: "text", required: true, maxLength: 128, autocomplete: "off", spellcheck: false,
      value: typeof preview.username === "string" ? preview.username : "",
    });
    username.autocapitalize = "none";
    const passwordOptions = {type: "password", required: true, maxLength: 1024, autocomplete: "new-password"};
    const password = input("New password", passwordOptions);
    const repeated = input("Repeat new password", passwordOptions);
    const expiry = creating ? input("Expires at (UTC+8, optional)", {type: "datetime-local"}) : null;
    const actions = node("div", undefined, form);
    actions.className = "actions";
    const submit = node("button", action, actions);
    const cancel = node("button", "Cancel", actions);
    submit.type = "submit";
    cancel.type = "button";
    const feedback = node("p", undefined, form);
    feedback.className = "account-feedback";
    feedback.setAttribute("role", "status");

    function clearPasswords() {
      password.value = "";
      repeated.value = "";
    }

    cancel.addEventListener("click", async () => {
      submit.disabled = cancel.disabled = true;
      clearPasswords();
      try {
        await api(prefix + "/cancel", {id: preview.id, conversation_id: conversationId});
        parent.replaceChildren(node("p", "Canceled."));
        onSettled("Confirmation canceled.");
      } catch {
        parent.replaceChildren(node("p", "Could not cancel this preview."));
        onSettled("Could not cancel this preview.");
      }
    });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (submit.disabled || !form.reportValidity()) return;
      if (!username.value.trim()) {
        feedback.textContent = "Enter a username.";
        username.focus();
        return;
      }
      if (password.value !== repeated.value) {
        feedback.textContent = "The passwords do not match.";
        repeated.focus();
        return;
      }
      submit.disabled = cancel.disabled = true;
      feedback.textContent = "Submitting…";
      const body = {id: preview.id, conversation_id: conversationId,
        username: username.value.trim(), password: password.value};
      if (creating) body.expires_at = expiry.value ? expiry.value + "+08:00" : null;
      clearPasswords();
      keepSubmissionId(preview.id, true);
      try {
        const request = api(prefix + "/accounts/confirm", body);
        delete body.password;
        const response = await request;
        showConfirmationResponse(parent, response, preview.id, onSettled, complete);
      } catch (error) {
        if (!parent.isConnected) return;
        if (uncertainSubmission(error)) {
          feedback.textContent = "Checking whether the account change was submitted…";
          watchSubmission(preview.id, parent, onSettled, complete);
          return;
        }
        keepSubmissionId(preview.id, false);
        const messages = {
          400: "Check the account details and enter the password again.",
          401: "Sign in again to manage users.",
          403: "Only the super administrator can manage users.",
          404: "The username was not found. Check it and enter the password again.",
          409: "The username or preview is unavailable. Check the username or request a new preview.",
          422: "Check the username, password, and expiry and try again.",
        };
        feedback.textContent = messages[error.status] || "Could not save the account. Verify the result before retrying.";
        submit.disabled = cancel.disabled = false;
      }
    });
  }

  function confirm(preview, onSettled) {
    if (Object.hasOwn(accountActions, preview.tool)) {
      accountConfirmation(preview, onSettled);
      return;
    }
    const isSetting = preview.tool === "update_settings";
    const isBacktest = preview.tool === "submit_backtest";
    const isAnalysis = preview.tool === "submit_analysis";
    const isCron = preview.tool === "run_cron_task";
    const valid = typeof preview.id === "string" &&
      (isSetting && Array.isArray(preview.changes) ||
       isBacktest && Array.isArray(preview.symbols) && typeof preview.trade_date === "string" ||
       isAnalysis && typeof preview.kind === "string" ||
       isCron && typeof preview.task === "string" && preview.args && typeof preview.args === "object");
    if (!valid) throw new Error("The action preview is incomplete. Refresh the page and try again.");
    const title = isSetting ? "Review settings changes" : isBacktest ? "Review backtest"
      : isAnalysis ? "Review AI analysis" : "Review scheduled task run";
    const parent = card(title);
    parent.classList.add("confirmation");
    let editor;
    if (isSetting) {
      table(parent, ["Setting", "Current", "New value"], preview.changes.map(c => [c.path, c.old, c.new]));
      if (Object.keys(preview.previous_schedules || {}).length) {
        node("p", "Confirm to save the active settings JSON and update the system crontab.", parent);
      }
    } else if (isBacktest) {
      const grid = table(parent, ["Backtest parameters", "Value"], [
        ["Market", preview.market === "us" ? "US" : "A-shares"],
        ["Symbols", preview.symbols.join(", ")],
        ...(preview.industry_source ? [["Instruments", preview.symbols.length]] : []),
        ["Date", preview.start_date ? `${preview.start_date} → ${preview.trade_date}` : preview.trade_date],
      ]);
      const symbolsRow = [...grid.querySelectorAll("tbody tr")]
        .find(row => row.cells[0]?.textContent === "Symbols");
      if (symbolsRow) {
        const input = symbolsRow.cells[1];
        input.contentEditable = "plaintext-only";
        input.setAttribute("role", "textbox");
        input.setAttribute("aria-label", "Symbols");
        input.spellcheck = false;
        input.classList.add("editable-confirmation-value");
        const form = node("form", undefined, parent);
        form.className = "inline-confirmation-form";
        form.insertBefore(grid.closest(".table"), form.firstChild);
        editor = {
          form,
          input,
          values() {
            return input.textContent.split(/[,，;；、\n]+/).map(value => value.trim()).filter(Boolean);
          },
        };
      }
      showIndustrySource(parent, preview.industry_source);
      if (preview.parameter_overrides) details(parent, "Run-only overrides", preview.parameter_overrides);
      node("p", "Returns, drawdown, and trade charts will appear when the backtest finishes.", parent);
    } else if (isAnalysis) {
      const count = preview.local_data_count;
      const countLabel = preview.scope_summary ? (count === 1 ? "matching instrument" : "matching instruments") : "matching records";
      const rows = [
        ["View", preview.view], ["Type", preview.kind === "stock_analysis" ? "Stock analysis" : "Custom query"],
        ["Symbols", preview.symbols?.join(", ") || preview.symbol],
        ["Instruments", preview.symbol_count], ["Preset", preview.preset], ["Custom question", preview.prompt],
        ["Filter scope", preview.scope_summary],
        ["Strategy data", count == null ? null : `${count} ${countLabel}`],
        ["Price history", preview.year_return ? "Adjusted rolling-year return" : null],
        ["Run ID", preview.run_id],
      ].filter(([, value]) => value);
      const grid = table(parent, ["Analysis parameters", "Value"], rows);
      showIndustrySource(parent, preview.industry_source);
      if (preview.view !== "backtest" && (Array.isArray(preview.symbols) || typeof preview.symbol === "string")) {
        const isList = Array.isArray(preview.symbols);
        const form = node("form", undefined, parent);
        form.className = "inline-confirmation-form";
        form.insertBefore(grid.closest(".table"), form.firstChild);
        const symbolRow = [...grid.querySelectorAll("tbody tr")]
          .find(row => row.cells[0]?.textContent === "Symbols");
        const input = symbolRow?.cells[1];
        if (input) {
          input.contentEditable = "plaintext-only";
          input.setAttribute("role", "textbox");
          input.setAttribute("aria-label", isList ? "Symbols" : "Symbol or company name");
          input.spellcheck = false;
          input.classList.add("editable-confirmation-value");
        }
        const promptRow = preview.kind === "custom_query"
          ? [...grid.querySelectorAll("tbody tr")].find(row => row.cells[0]?.textContent === "Custom question")
          : null;
        const promptInput = promptRow?.cells[1];
        if (promptInput) {
          promptInput.contentEditable = "plaintext-only";
          promptInput.setAttribute("role", "textbox");
          promptInput.setAttribute("aria-label", "Custom question");
          promptInput.spellcheck = false;
          promptInput.classList.add("editable-confirmation-value");
        }
        editor = {
          form,
          input,
          promptInput,
          values() {
            if (!input) return isList ? [] : "";
            return isList
              ? input.textContent.split(/[,，;；、\n]+/).map(value => value.trim()).filter(Boolean)
              : input.textContent.trim();
          },
          prompt() {
            return promptInput?.textContent.trim() || null;
          },
        };
      }
    } else {
      editor = cronForm(preview, parent);
    }
    const actions = node("div", undefined, editor?.form || parent);
    actions.className = "actions";
    const review = editor && node("button", "Review", actions);
    const button = node("button", "Confirm", actions);
    const cancel = node("button", "Cancel", actions);
    button.type = cancel.type = "button";
    if (editor) {
      const feedback = node("p", undefined, editor.form);
      feedback.setAttribute("role", "status");
      feedback.className = isAnalysis ? "analysis-feedback" : "cron-feedback";
      button.disabled = Boolean(preview.needs_review);
      if (review) review.disabled = !preview.needs_review;
      if (isAnalysis) {
        review.type = "submit";
        editor.form.addEventListener("input", () => {
          button.disabled = true;
          review.disabled = false;
          feedback.textContent = "Review the updated instruments or question before confirming.";
        });
      } else {
        if (isBacktest) {
          review.type = "button";
          review.addEventListener("click", () => editor.form.requestSubmit());
        } else {
          review.type = "submit";
        }
        function changed() {
          button.disabled = true;
          review.disabled = false;
          feedback.textContent = "Review the updated parameters before confirming.";
        }
        editor.form.addEventListener("input", changed);
        editor.form.addEventListener("change", changed);
      }
      const setEditorDisabled = disabled => {
        if (editor.setDisabled) {
          editor.setDisabled(disabled);
          return;
        }
        if (editor.input) {
          if ("disabled" in editor.input) editor.input.disabled = disabled;
          else editor.input.contentEditable = disabled ? "false" : "plaintext-only";
        }
        if (editor.promptInput) {
          editor.promptInput.contentEditable = disabled ? "false" : "plaintext-only";
        }
      };
      editor.form.addEventListener("submit", async event => {
        event.preventDefault();
        if (review.disabled || !editor.form.reportValidity()) return;
        const values = editor.values();
        review.disabled = button.disabled = cancel.disabled = true;
        setEditorDisabled(true);
        try {
          const body = isAnalysis
            ? {id: preview.id, conversation_id: conversationId,
              ...(Array.isArray(values) ? {symbols: values} : {symbol: values}),
              ...(editor.prompt?.() ? {prompt: editor.prompt()} : {})}
            : isBacktest
              ? {id: preview.id, symbols: values, conversation_id: conversationId}
              : {id: preview.id, args: values, conversation_id: conversationId};
          const endpoint = isAnalysis ? "/analysis-preview"
            : isBacktest ? "/backtest-preview" : "/cron-preview";
          const result = await api(prefix + endpoint, body);
          parent.remove();
          confirm(result.confirmation, onSettled)?.focus();
        } catch (error) {
          feedback.textContent = error.message;
          setEditorDisabled(false);
          review.disabled = cancel.disabled = false;
        }
      });
    }
    cancel.addEventListener("click", async () => {
      button.disabled = cancel.disabled = true;
      if (review) review.disabled = true;
      try {
        await api(prefix + "/cancel", {id: preview.id, conversation_id: conversationId});
        parent.replaceChildren(node("p", "Canceled."));
        onSettled("Confirmation canceled.");
      } catch (error) {
        parent.replaceChildren(node("p", error.message));
        onSettled("Could not cancel this preview.");
      }
    });
    button.addEventListener("click", async () => {
      button.disabled = cancel.disabled = true;
      if (review) review.disabled = true;
      button.textContent = "Submitting…";
      keepSubmissionId(preview.id, true);
      try {
        const response = await api(prefix + "/confirm", {id: preview.id, conversation_id: conversationId});
        showConfirmationResponse(parent, response, preview.id, onSettled);
      } catch (error) {
        if (!parent.isConnected) return;
        if (uncertainSubmission(error)) {
          watchSubmission(preview.id, parent, onSettled);
          return;
        }
        keepSubmissionId(preview.id, false);
        parent.replaceChildren(node("p", error.message));
        onSettled("The confirmed action failed.");
      }
    }, {once: true});
    return button;
  }

  async function restoreTask(job, at, from) {
    if (displayedJobs.has(job.job_id)) return;
    // Entries label an ordering kind ("task") and keep the domain kind under task_kind, while
    // the older /jobs shape carries the domain kind directly. watch() needs the domain kind.
    const taskKind = job.task_kind || job.kind;
    const stamp = Number.isFinite(at) ? at : Date.now() / 1000;
    if (activeJobStatuses.has(job.status)) {
      watch(job.job_id, taskKind, job);
      tagLatest(stamp, from);
      return;
    }
    try {
      const snapshot = await api(conversationPath(`/jobs/${encodeURIComponent(job.job_id)}`));
      if (!sessionController.signal.aborted) watch(job.job_id, taskKind, snapshot);
    } catch (error) {
      if (!sessionController.signal.aborted && ![401, 403, 404].includes(error.status)) {
        watch(job.job_id, taskKind);
      }
    }
    tagLatest(stamp, from);
  }

  function restoreReceipt(submissionId, turn, at, from) {
    if (displayedSubmissions.has(submissionId)) return;
    const parent = card("Confirmed request");
    if (Number.isFinite(at)) parent.dataset.at = at;
    watchSubmission(submissionId, parent, outcome => settleTurn(turn, outcome));
    tagLatest(Number.isFinite(at) ? at : Date.now() / 1000, from);
  }

  function restoredRound(entry) {
    // A cross-device round becomes a real transcript turn: its text shows at once and its
    // chart/table references replay in place, so the ordering matches the producing device.
    return {text: entry.user, heading: "Earlier reply (summary)", reply: entry.assistant,
      results: [], items: entry.items || [], restored: true, at: entry.at};
  }

  async function restoreHistory(resumed) {
    const signal = sessionController.signal;
    let body;
    try {
      body = await api(conversationPath("/conversation"));
    } catch (error) {
      if (signal.aborted || [401, 404].includes(error.status)) return;
      // Server timeline unavailable: still surface this device's local transcript once, so a
      // returning user keeps seeing their history instead of an empty pane.
      if (resumed) showTranscript();
      status.textContent = "The previous conversation could not be loaded.";
      return;
    }
    if (signal.aborted) return;
    const {confirmation, entries, turns} = body;
    const normalizeRoundText = text =>
      String(text ?? "").replace(/\s+/g, " ").trim().slice(0, 1500).toLowerCase();
    // The server timeline is this account's authoritative round set, already ordered by
    // wall-clock (entries.sort on at, seq). A returning tab reconciles its local transcript
    // against it so every browser of one account converges to the same rounds in the same
    // order: a matched local round keeps its richer content (full tables, live charts) but is
    // placed by the server stamp, and rounds made on another device are pulled in as restored.
    const mergeAccountRounds = serverQa => {
      const local = transcript.filter(item => typeof item?.text === "string");
      if (!serverQa.length) {
        if (local.length) return local;
        return (Array.isArray(turns) ? turns : []).filter(turn =>
          turn && typeof turn.user === "string" && typeof turn.assistant === "string")
          .map(turn => ({text: turn.user, heading: "Earlier reply (summary)", reply: turn.assistant,
            results: [], restored: true}));
      }
      const used = new Array(local.length).fill(false);
      const merged = [];
      for (const entry of serverQa) {
        const key = normalizeRoundText(entry.user);
        let matched = null;
        for (let index = 0; index < local.length; index += 1) {
          if (!used[index] && normalizeRoundText(local[index].text) === key) {
            used[index] = true;
            matched = local[index];
            break;
          }
        }
        if (matched) {
          // Adopt the account stamp so the round's position is server-decided, identical on
          // every device; a local round without stored references can still borrow the server's.
          if (Number.isFinite(entry.at)) matched.at = entry.at;
          if (!matched.items?.length && Array.isArray(entry.items) && entry.items.length) {
            matched.items = entry.items;
          }
          merged.push(matched);
        } else {
          merged.push(restoredRound(entry));
        }
      }
      // Local rounds the kept timeline dropped (over the cap) or has not flushed yet still
      // belong on screen; append them in their existing order.
      for (let index = 0; index < local.length; index += 1) if (!used[index]) merged.push(local[index]);
      return merged;
    };
    // `entries` is the account truth for which rounds exist; use it on both a returning tab and
    // a fresh device. Only fall back to local/summary rendering when the server gives no timeline.
    if (Array.isArray(entries)) {
      transcript.length = 0;
      transcript.push(...mergeAccountRounds(entries.filter(entry => entry?.kind === "qa")));
      messages.replaceChildren();
      showTranscript();
    } else if (!transcript.length && Array.isArray(turns) && turns.length) {
      // Oldest servers return only turns/jobs: replay the kept summaries.
      for (const turn of turns) {
        if (typeof turn?.user === "string" && typeof turn?.assistant === "string") {
          transcript.push({text: turn.user, heading: "Earlier reply (summary)", reply: turn.assistant,
            results: [], restored: true});
        }
      }
      if (transcript.length) showTranscript();
    } else if (!resumed && transcript.length && !messages.children.length) {
      showTranscript();
    }
    if (!signal.aborted) saveConversation();

    const roundsRendered = Array.isArray(entries);
    if (roundsRendered) {
      const seen = new Set();
      for (const entry of entries) {
        if (signal.aborted) return;
        if (entry.kind !== "task" && entry.kind !== "submission") continue;
        if (entry.kind === "submission") seen.add(entry.submission_id);
        const from = messages.children.length;
        if (entry.kind === "task") await restoreTask(entry, entry.at, from);
        else restoreReceipt(entry.submission_id,
          transcript.find(item => item.confirmationId === entry.submission_id), entry.at, from);
      }
      // A receipt this browser submitted but that is no longer flagged unresolved on the
      // server (accepted mid-flight) still needs one more check, as before.
      for (const id of pendingSubmissionIds()) {
        if (signal.aborted) return;
        if (seen.has(id)) continue;
        restoreReceipt(id, transcript.find(turn => turn.confirmationId === id), undefined,
          messages.children.length);
      }
    } else {
      // Older servers return only turns/jobs; fall back to the un-ordered task restore.
      try {
        const state = await api(conversationPath("/jobs"));
        if (signal.aborted) return;
        for (const job of [...(state.jobs || [])].reverse()) {
          await restoreTask(job, job.created_at, messages.children.length);
        }
        const receiptIds = new Set([
          ...(state.submissions || []).map(({submission_id}) => submission_id).reverse(),
          ...pendingSubmissionIds(),
        ]);
        for (const id of receiptIds) {
          restoreReceipt(id, transcript.find(turn => turn.confirmationId === id), undefined,
            messages.children.length);
        }
      } catch (error) {
        if (!signal.aborted) status.textContent = "Previous tasks could not be loaded.";
      }
    }
    restorePendingConfirmation(signal, confirmation);
    if (!signal.aborted) stabilizeOrder();
  }

  function restorePendingConfirmation(signal, confirmation) {
    const awaiting = [...transcript].reverse().filter(item => item.awaitingConfirmation &&
      !displayedSubmissions.has(item.confirmationId));
    const turn = awaiting.find(item => item.confirmationId === confirmation?.id) || awaiting[0];
    if (confirmation && !pendingSubmissionIds().includes(confirmation.id) &&
        !displayedSubmissions.has(confirmation.id)) {
      if (turn) {
        turn.confirmationId = confirmation.id;
        saveConversation();
      }
      confirm(confirmation, outcome => settleTurn(turn, outcome));
    } else if (turn && !confirmation) {
      settleTurn(turn, "This preview is no longer available. Ask again to prepare a new one.");
    }
  }

  async function start() {
    const signal = sessionController.signal;
    let session;
    try {
      session = await api(prefix + "/session");
    } catch (error) {
      if (!signal.aborted) {
        if (!identity) displayLogin();
        status.textContent = error.message;
      }
      return;
    }
    if (signal.aborted) return;
    const nextIdentity = session.identity || session.role;
    if (identity && identity !== nextIdentity) resetConversation();
    identity = nextIdentity;
    tablePresentation = session.table_presentation || {};
    const current = sessionController.signal;
    sendButton.disabled = true;
    const resumed = await resumeConversation(current);
    if (current.aborted) return;
    // No eager pre-render here: restoreHistory renders the merged transcript exactly once, and
    // rendering twice was rebuilding the whole transcript and firing duplicate refetches.
    document.querySelector("#role").textContent = session.role === "admin" ? "Super Admin" : "Member";
    document.querySelector(".intro").textContent = session.role === "admin"
      ? "Explore strategies and charts, run backtests or AI analysis, and manage settings and scheduled tasks."
      : "Explore strategies, view charts and settings, or run a backtest.";
    login.hidden = true;
    document.querySelector("#chat").hidden = false;
    status.textContent = "";
    try {
      // Rounds, task cards and receipts are restored together, in the account's real order,
      // so a reload or a second device does not drop every card to the bottom of the page.
      await restoreHistory(resumed);
    } finally {
      if (!current.aborted) sendButton.disabled = false;
    }
  }

  login.addEventListener("submit", async event => {
    event.preventDefault();
    const submit = login.querySelector("button");
    submit.disabled = true;
    try {
      await api("/dash-financial-report/_session", Object.fromEntries(new FormData(login)));
      login.reset();
      await start();
    } catch (error) {
      status.textContent = "Could not sign in. Check your username and password.";
    } finally {
      submit.disabled = false;
    }
  });

  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const graphemes = Intl.Segmenter && new Intl.Segmenter(undefined, {granularity: "grapheme"});

  function followMessages() {
    const page = document.scrollingElement;
    const getBottom = () => Math.max(0, page.scrollHeight - page.clientHeight);
    let bottom = getBottom();
    let changingDisclosure = false;

    function align() {
      // Use the previous bottom so a resize from a newly arrived result does
      // not look like the user has scrolled away.
      const following = bottom - Math.max(0, page.scrollTop) <= 24;
      const next = getBottom();
      if (next !== bottom && following && !changingDisclosure) page.scrollTop = next;
      bottom = next;
    }

    // A manually opened table or activity log should stay where it was opened.
    messages.addEventListener("click", event => {
      if (!event.target.closest("summary")) return;
      changingDisclosure = true;
      requestAnimationFrame(() => {
        bottom = getBottom();
        changingDisclosure = false;
      });
    });

    // Jobs and chart frames can update the conversation after /messages ends.
    const observer = new ResizeObserver(align);
    observer.observe(messages);
    observer.observe(composer);
    window.addEventListener("resize", align, {passive: true});
  }

  function planningSummary(steps, round) {
    const item = node("li", undefined, steps);
    item.className = "task-reasoning";
    const details = node("details", undefined, item);
    details.className = "planning-summary";
    const toggle = node("summary", fill(L.round_summary, {n: round}), details);
    const state = node("span", undefined, toggle);
    state.className = "planning-state";
    state.title = L.waiting_full_plan;
    state.setAttribute("aria-hidden", "true");
    const preview = node("span", undefined, toggle);
    preview.className = "planning-summary-preview";
    preview.setAttribute("aria-hidden", "true");
    const tail = node("span", undefined, preview);
    const full = node("p", undefined, details);
    let frame, waiting;

    function stopPreview() {
      clearTimeout(waiting);
      cancelAnimationFrame(frame);
      state.textContent = "";
    }

    function finish() {
      stopPreview();
      tail.textContent = full.textContent;
    }

    function update(text) {
      // SSE carries cumulative snapshots. Keep the expanded version current and
      // interpolate only the unread suffix in the collapsed three-line preview.
      stopPreview();
      const prefix = tail.textContent;
      full.textContent = text;
      waiting = setTimeout(() => { state.textContent = L.waiting_suffix; }, 350);
      if (details.open || reducedMotion.matches || document.hidden || !text.startsWith(prefix) ||
          text.length <= prefix.length + 1) {
        tail.textContent = text;
        return;
      }
      const suffix = text.slice(prefix.length);
      const parts = graphemes ? Array.from(graphemes.segment(suffix), part => part.segment) : Array.from(suffix);
      const start = performance.now();
      const duration = Math.min(200, parts.length * 15);
      function paint(now) {
        const count = Math.max(1, Math.ceil(parts.length * (now - start) / duration));
        tail.textContent = prefix + parts.slice(0, count).join("");
        if (count < parts.length) frame = requestAnimationFrame(paint);
      }
      paint(start);
    }
    return {update, finish};
  }

  function mcpActivity(activity) {
    const panel = node("details", undefined, activity);
    panel.className = "mcp-activity";
    panel.hidden = true;
    const toggle = node("summary", undefined, panel);
    const latest = node("span", undefined, toggle);
    latest.setAttribute("aria-live", "polite");
    const log = node("div", undefined, panel);
    log.className = "task-activity-scroll";
    log.tabIndex = 0;
    log.setAttribute("role", "region");
    log.setAttribute("aria-label", "MCP activity history");
    const events = node("ul", undefined, log);
    panel.addEventListener("toggle", () => {
      if (panel.open) log.scrollTop = log.scrollHeight;
    });

    function update(message, phase) {
      panel.hidden = false;
      const follow = panel.open && log.scrollHeight - log.scrollTop - log.clientHeight <= 24;
      const entry = node("li", message, events);
      if (phase === "failed") entry.className = "mcp-failed";
      if (follow) log.scrollTop = log.scrollHeight;
      toggle.title = message;
      latest.textContent = message;
      toggle.classList.toggle("mcp-failed", phase === "failed");
      if (!reducedMotion.matches && !panel.open) {
        // Move the disclosure and its label together, outside the text's ellipsis box.
        toggle.animate?.([{transform: "translateY(.18em)", opacity: .8}, {transform: "none", opacity: 1}],
          {duration: 140, easing: "ease-out"});
      }
    }
    return {update, keepOpen: () => panel.open || toggle.classList.contains("mcp-failed")};
  }

  const sendButton = composer.querySelector("button");
  question.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey ||
        event.isComposing || event.keyCode === 229 || !matchMedia("(any-pointer: fine)").matches) return;
    event.preventDefault();
    if (!event.repeat && !sendButton.disabled) composer.requestSubmit(sendButton);
  });

  composer.addEventListener("submit", async event => {
    event.preventDefault();
    const text = question.value.trim();
    if (!text || sendButton.disabled) return;
    const conversation = conversationId;
    sendButton.disabled = true;
    question.value = "";
    const turn = {text, heading: "The request ended before a response was received.", results: [],
      at: Date.now() / 1000};
    transcript.push(turn);
    if (transcript.length > transcriptLimit) transcript.shift();
    saveConversation();
    card(text, true);
    const progress = card(L.working);
    const heading = progress.querySelector("h2");
    turnHeadings.set(turn, heading);
    heading.setAttribute("role", "status");
    const activity = node("details", undefined, progress);
    activity.className = "chat-activity";
    activity.hidden = true;
    activity.open = true;
    node("summary", L.activity, activity);
    const steps = node("ul", undefined, activity);
    const mcp = mcpActivity(activity);
    const planningSummaries = new Map();
    let activeSummary;
    function finishActivity(message) {
      node("li", message, steps);
      activity.hidden = false;
      if (!planningSummaries.size && !mcp.keepOpen()) activity.open = false;
    }
    try {
      const theme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
      const strategyViews = new Set();
      const scheduledTaskResults = new Set();
      function rememberResult({tool, data}) {
        if (tool === "get_backtest" && data.status === "done" && data.symbols?.length) {
          lastBacktestId = data.run_id;
        }
        if (tool === "get_scheduled_strategy_status" && Object.hasOwn(cronLabels, data.task)) {
          scheduledTaskResults.add(data.task);
        }
        if (data.view && data.view !== "backtest" && Object.hasOwn(viewLabels, data.view)) {
          strategyViews.add(data.view);
        }
      }
      const body = {
        text, conversation_id: conversation, tab_scoped: true, history: history.slice(-6), theme, strategy_view: lastStrategyView,
        last_clarification: lastClarification,
        last_scheduled_task: lastScheduledTask,
        last_instrument: lastInstrument, last_backtest_id: lastBacktestId,
        last_instrument_ambiguous: lastInstrumentAmbiguous || undefined,
      };
      const response = await streamMessage(body, (type, data) => {
        if (conversation !== conversationId) return;
        if (type === "planning_summary") {
          const {round, text} = data;
          if (!Number.isInteger(round) || round < 1 || typeof text !== "string" || !text.trim()) return;
          activity.hidden = false;
          const summary = planningSummaries.get(round) || planningSummary(steps, round);
          if (activeSummary !== summary) activeSummary?.finish();
          planningSummaries.set(round, summary);
          activeSummary = summary;
          activeSummary.update(text);
          return;
        }
        activeSummary?.finish();
        activeSummary = null;
        if (type === "chart") {
          rememberResult(data);
          showResult(data);
          storeResult(turn, data);
          return;
        }
        const description = type === "tool" ? toolMessage(data) : data.message;
        if (!description) return;
        activity.hidden = false;
        // The connection notice arrives as a stage, before the first tool event.
        if (type === "tool" || (type === "stage" && description.includes("MCP"))) {
          mcp.update(description, data.phase);
          heading.textContent = L.working;
          return;
        }
        node("li", description, steps);
        heading.textContent = description;
      });
      if (conversation !== conversationId) return;
      history.push(text);
      if (history.length > 6) history.shift();
      lastClarification = response.clarification ? response.reply : null;
      for (const output of response.results || []) rememberResult(output);
      const scheduledWatches = (response.scheduled_watches || []).filter(
        ({task}) => Object.hasOwn(cronLabels, task)
      );
      for (const {task} of scheduledWatches) scheduledTaskResults.add(task);
      if (strategyViews.size) lastStrategyView = strategyViews.size === 1 ? [...strategyViews][0] : null;
      if (scheduledTaskResults.size) {
        lastScheduledTask = scheduledTaskResults.size === 1 ? [...scheduledTaskResults][0] : null;
      }
      if (Object.hasOwn(response, "instrument_lookup_ambiguous") || !lastClarification) {
        lastInstrumentAmbiguous = response.instrument_lookup_ambiguous === true;
      }
      if (lastInstrumentAmbiguous) {
        lastInstrument = null;
      } else if (Object.hasOwn(response, "instrument_lookup")) {
        lastInstrument = response.instrument_lookup;
      } else {
        if (!lastClarification) lastInstrument = null;
        const lookups = (response.results || []).filter(output => output.tool === "search_instruments");
        if (lookups.length === 1) {
          const {market, rows, total} = lookups[0].data;
          if (total === 1 && rows?.length === 1 && rows[0].SYMBOL) lastInstrument = {market, symbol: rows[0].SYMBOL};
        }
      }
      if (response.selection) {
        heading.textContent = L.select_instrument;
        showInstrumentSelection(response.selection);
        turn.selection = response.selection;
        finishActivity(L.select_instrument);
      } else if (response.clarification) {
        heading.textContent = response.reply;
        finishActivity(L.waiting_answer);
      } else if (response.confirmation) {
        turn.awaitingConfirmation = true;
        turn.confirmationId = response.confirmation.id;
        confirm(response.confirmation, outcome => {
          settleTurn(turn, outcome);
          finishActivity(outcome);
        });
        if (Object.hasOwn(accountActions, response.confirmation.tool)) {
          heading.textContent = L.enter_account;
        } else {
          heading.textContent = response.confirmation.needs_review ? L.review_params : L.ready_review;
        }
        finishActivity(response.confirmation.needs_review ? L.waiting_review : L.waiting_confirm);
      } else if (response.streamed_charts || response.results?.length || response.watches?.length || scheduledWatches.length) {
        heading.textContent = response.streamed_charts
          ? response.reply || L.query_complete
          : scheduledWatches.length ? L.following_log
          : response.results?.length ? L.query_complete : L.connected;
        if (response.reply && !response.streamed_charts) {
          node("p", response.reply, progress);
          turn.reply = response.reply;
        }
        for (const output of response.results || []) {
          showResult(output);
          storeResult(turn, output);
        }
        for (const jobId of response.watches || []) watch(jobId);
        for (const {task} of scheduledWatches) watchScheduled(task);
        // Keep the last Activity line distinct from the heading so "Query complete."
        // is not shown twice (once as the title, once as the trailing bullet).
        finishActivity(L.activity_done);
      } else {
        if (response.reply) {
          heading.textContent = L.response;
          node("p", response.reply, progress);
          turn.reply = response.reply;
          finishActivity(L.response_complete);
        } else {
          heading.textContent = L.no_results;
          finishActivity(L.request_closed);
        }
      }
    } catch (error) {
      if (conversation !== conversationId) return;
      heading.textContent = error.message;
      finishActivity(L.request_ended);
    } finally {
      activeSummary?.finish();
      if (conversation === conversationId) {
        turn.heading = heading.textContent;
        saveConversation();
        sendButton.disabled = false;
      }
    }
  });
  followMessages();
  start();
})();