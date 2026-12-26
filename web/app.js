"use strict";
const $ = (selector) => document.querySelector(selector);
const all = (selector) => [...document.querySelectorAll(selector)];
const set = (selector, value) => {
  $(selector).textContent = value;
};
const paths = [
  [99, 302],
  [164, 302],
  [205, 261],
  [205, 225],
  [284, 225],
  [358, 225],
  [409, 174],
  [482, 174],
  [516, 140],
  [585, 140],
  [619, 106],
  [710, 106],
];
const titles = {
  PLACED: "Order placed",
  PAID: "Payment verified",
  ACCEPTED: "Restaurant accepted",
  READY: "Ready for pickup",
  OFFERED: "Offer sent",
  OFFER_EXPIRED: "Offer expired",
  DISPATCH_RETRY: "Retry scheduled",
  DISPATCH_PAUSED: "Dispatch paused",
  DISPATCH_RECOVERED: "Dispatch recovered",
  DISPATCH_RESUMED: "Back in queue",
  REDISPATCHED: "Finding a new rider",
  ASSIGNED: "Rider assigned",
  BATCHED: "Route planned",
  PICKED_UP: "Picked up",
  DELIVERED: "Delivered",
};
let session,
  selected = 0,
  zoom = 1,
  position = 0,
  animation;
const clock = (n) =>
  n == null ? "—" : Math.floor(n / 60) + "m " + String(n % 60).padStart(2, "0") + "s";

async function api(path, options = {}, run = null) {
  const headers = { "Content-Type": "application/json" };
  if (run) headers.Authorization = "Bearer " + run.token;
  const response = await fetch(path, {
    cache: "no-store",
    ...options,
    headers: { ...headers, ...options.headers },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.error?.message || "Request failed (" + response.status + ")");
  }
  return response;
}
async function health() {
  const ok = await api("/health")
    .then((r) => r.json())
    .then((data) => data.ok)
    .catch(() => false);
  $(".health").classList.toggle("online", ok);
  set("#health", ok ? "API online" : "API unavailable");
}
health();

function scale() {
  const [x, y] = paths[position],
    w = 820 / zoom,
    h = 408 / zoom;
  const clamp = (n, max) => Math.max(0, Math.min(n, max));
  $(".city").setAttribute(
    "viewBox",
    [clamp(x - w / 2, 820 - w), clamp(y - h / 2, 408 - h), w, h].join(" "),
  );
  $("#plus").disabled = zoom >= 2;
  $("#minus").disabled = zoom <= 1;
}
$("#plus").onclick = () => {
  zoom += 0.5;
  scale();
};
$("#minus").onclick = () => {
  zoom -= 0.5;
  scale();
};
scale();

function moveTo(n) {
  if (n < 0 || n === position) return;
  cancelAnimationFrame(animation);
  const [a, b] = paths[position],
    [x, y] = paths[n];
  const start = performance.now(),
    skip = n !== position + 1 || matchMedia("(prefers-reduced-motion: reduce)").matches;
  position = n;
  if (zoom > 1) scale();
  function frame(t) {
    const fraction = skip ? 1 : Math.min(1, Math.max(0, (t - start) / 800));
    const point = [a + (x - a) * fraction, b + (y - b) * fraction];
    $("#rider").setAttribute("transform", "translate(" + point.join(" ") + ")");
    $("#travelled").setAttribute(
      "d",
      "M" +
        paths
          .slice(0, n)
          .concat([point])
          .map((p) => p.join(" "))
          .join("L"),
    );
    if (fraction < 1) animation = requestAnimationFrame(frame);
  }
  animation = requestAnimationFrame(frame);
}
function render(run) {
  const rows = run?.snapshots || [];
  const delivered = rows.map((r) => r?.status === "DELIVERED");
  const picked = rows.some((r) => r?.status === "PICKED_UP" || r?.status === "DELIVERED");
  const rider = rows.find((r) => r?.rider_id);
  const count = delivered.filter(Boolean).length;
  const paired = rows.some((r) => r?.stops_before !== undefined);
  const done = count === 2;
  const next = rows.find((r) => r && r.status !== "DELIVERED");
  set(
    "#capacity",
    !run ? "2 orders" : rows.filter((r) => r?.rider_id && r.status !== "DELIVERED").length + " / 2",
  );
  const methods = {
    road: "Road ETA",
    straight_line: "Straight-line ETA",
    mixed: "Mixed ETA",
    stationary: "At stop",
  };
  set(
    "#distance",
    next?.distance_m != null
      ? methods[next.eta_source] + " · " + (next.distance_m / 1000).toFixed(2) + " km to next drop. "
      : "",
  );
  set("#eta", done ? "Done" : clock(next?.eta_seconds));
  set("#batch", done ? "Delivered" : paired ? "Batched" : "2 orders");
  set(
    "#state",
    !run ? "Route preview" : done ? "Route complete" : rider ? "Live tracking" : "Dispatching",
  );
  $(".mapstate").classList.toggle("running", !!run && !done);
  set(
    "#riderStatus",
    !run
      ? "Waiting for dispatch"
      : done
        ? "Both orders delivered"
        : picked
          ? "Out for delivery"
          : rider
            ? "Heading to pickup"
            : "Finding a rider",
  );
  set("#riderName", rider ? "Rider " + rider.rider_id.slice(-5).toUpperCase() : "Demo rider");
  set(
    "#pickup",
    !run
      ? "Two orders, one pickup"
      : picked
        ? "Picked up"
        : rider
          ? "Rider assigned"
          : "Preparing orders",
  );
  const stops = all("#stops li");
  stops[0].classList.toggle("done", picked);
  [0, 1].forEach((n) => {
    stops[n + 1].classList.toggle("done", !!delivered[n]);
    const eta = rows[n]?.eta_seconds;
    const info = delivered[n] ? "Delivered" : eta == null ? "" : "ETA " + clock(eta);
    set("#drop" + n, "Order " + (n ? "B" : "A") + " · ₹" + (n ? 251 : 189) + (info ? " · " + info : ""));
  });
  set(
    "#hint",
    done
      ? "Both test orders reached their destinations. Select an order below to inspect its events."
      : paired
        ? "One rider, two stops. The second ETA includes a 30-second stop at the first address."
        : "A 20-second simulation using real API calls and accelerated GPS pings.",
  );
}
function showLog() {
  if (!session) return;
  const log = $("#log");
  log.replaceChildren();
  for (const e of (session.events[selected] || []).slice().reverse()) {
    const row = document.createElement("div");
    row.className = "event";
    const stamp = document.createElement("time"),
      detail = document.createElement("span");
    stamp.textContent = new Date(e.at * 1000).toLocaleTimeString("en-GB", { hour12: false });
    detail.textContent = e.detail || "";
    row.append(stamp, document.createTextNode(titles[e.event] || e.event), detail);
    log.append(row);
  }
  if (!log.children.length) log.textContent = "Waiting for events…";
}
let questionID = 0;
function enableAsk(enabled) {
  all(".chips button, #ask button, #question").forEach((b) => (b.disabled = !enabled));
}
function promptSupport() {
  ++questionID;
  enableAsk(!!session);
  $("#question").value = "";
  set("#source", "");
  set(
    "#answer",
    "Ask about order " +
      (selected ? "B" : "A") +
      (session
        ? ". Answers use the current order record."
        : " during the demo. Answers use the current order record."),
  );
}
all("[data-tab]").forEach(
  (btn, n) =>
    (btn.onclick = () => {
      selected = n;
      all("[data-tab]").forEach((b, i) => b.setAttribute("aria-pressed", i === n));
      showLog();
      promptSupport();
    }),
);
async function ask(question) {
  const run = session,
    index = selected;
  if (!run || !question.trim()) return;
  const id = ++questionID;
  enableAsk(false);
  set("#answer", "Checking the order…");
  set("#source", "");
  try {
    const response = await api(
      "/api/support/ask",
      {
        method: "POST",
        signal: AbortSignal.timeout(12000),
        body: JSON.stringify({ order_id: run.orders[index], question }),
      },
      run,
    );
    const data = await response.json();
    if (id !== questionID) return;
    set("#answer", data.answer);
    const labels = {
      get_order_tracking: "Tracking",
      classify_delay: "Delay check",
      get_latest_event: "Timeline",
      get_dispatch_summary: "Dispatch",
      get_payment_state: "Payment",
      get_customer_options: "Cancellation policy",
      get_delay_evidence: "Timing",
    };
    set(
      "#source",
      "Order " +
        (index ? "B" : "A") +
        " · " +
        new Date().toLocaleTimeString("en-GB") +
        " · " +
        data.tools.map((t) => labels[t] || t).join(" + "),
    );
    $("#question").value = "";
  } catch (e) {
    if (id === questionID) set("#answer", e.message + ". Try again or start a new demo.");
  } finally {
    if (id === questionID) enableAsk(true);
  }
}
all(".chips button").forEach((btn) => (btn.onclick = () => ask(btn.textContent)));
$("#ask").onsubmit = (event) => {
  event.preventDefault();
  ask($("#question").value);
};

function offerChart(values) {
  const list = $("#samples");
  list.replaceChildren();
  list.hidden = !values.length;
  const fmt = (ms) => (ms >= 1000 ? (ms / 1000).toFixed(2) + " s" : ms.toFixed(1) + " ms");
  const max = Math.max(1, ...values);
  values.forEach((ms, index) => {
    const bar = document.createElement("li");
    bar.style.height = Math.max(4, (100 * ms) / max) + "%";
    bar.title = "Order " + (index + 1) + " · " + fmt(ms);
    bar.setAttribute("aria-label", bar.title);
    list.append(bar);
  });
  set("#offerRange", values.length ? "Latest " + fmt(values.at(-1)) : "");
  set(
    "#sampleNote",
    values.length
      ? "Last " + values.length + " first offers · Oldest to newest · Peak " + fmt(Math.max(...values))
      : "No first offers recorded yet. Run the demo to create two test orders.",
  );
}

async function refresh() {
  if ($("#refresh").disabled) return;
  $("#refresh").disabled = true;
  set("#summary", "Checking…");
  try {
    const data = await (await api("/api/status", { signal: AbortSignal.timeout(10000) })).json();
    set("#summary", data.status === "ok" ? "Healthy" : "Needs attention");
    set("#queued", data.queued_jobs);
    set("#retrying", data.retrying_jobs);
    set("#paused", data.parked_jobs);
    offerChart(data.recent_offers_ms);
    set("#latency", data.response_p95_ms == null ? "No samples" : data.response_p95_ms + " ms");
    set("#heartbeat", data.worker_lag_ms + " ms ago");
    set("#overdue", data.oldest_due_ms + " ms");
    set("#errors", data.server_errors + " / " + data.sample_count);
    set(
      "#advisory",
      [
        ...data.alerts,
        {
          disabled: "Remote backups off",
          pending: "Waiting for the first backup",
          saved: "Latest backup saved · Not read back",
          verified: "Latest backup saved and verified",
          error: "Check remote storage",
        }[data.checkpoint_state] || "Backup status unavailable",
        "Last " + data.sample_count + " API responses · " + new Date().toLocaleTimeString("en-GB"),
      ].join(" · "),
    );
  } catch {
    set("#summary", "Unavailable");
    offerChart([]);
    set("#sampleNote", "Dispatch measurements unavailable.");
    ["#latency", "#heartbeat", "#overdue", "#errors", "#queued", "#retrying", "#paused"].forEach((key) =>
      set(key, "—"),
    );
    set("#advisory", "Could not fetch the latest metrics.");
  } finally {
    $("#refresh").disabled = false;
  }
}
$("#monitor").ontoggle = () => {
  if ($("#monitor").open) refresh();
};
$("#refresh").onclick = refresh;

async function timeline(run, n) {
  const r = await api(
    "/api/orders/" + run.orders[n] + "/timeline",
    { signal: run.controller.signal },
    run,
  );
  const data = await r.json();
  if (run === session && data.events.length >= (run.events[n]?.length || 0)) {
    run.events[n] = data.events;
    showLog();
  }
}
async function watch(run, n) {
  for (let retry = 0; ; retry++) {
    try {
      await follow(run, n);
      return;
    } catch (error) {
      if (run.controller.signal.aborted || retry >= 3) throw error;
      set("#state", "Reconnecting…");
      await new Promise((resolve) => setTimeout(resolve, 400 * 2 ** retry));
    }
  }
}
async function follow(run, n) {
  // Bearer headers stay in memory. Never put a JWT in an EventSource URL.
  const response = await api(
    "/api/orders/" + run.orders[n] + "/track?resume=true",
    {
      signal: run.controller.signal,
      headers: run.cursors[n] ? { "Last-Event-ID": run.cursors[n] } : {},
    },
    run,
  );
  let buffer = "";
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    const frames = buffer.split("\n\n");
    buffer = frames.pop();
    for (const frame of frames) {
      const lines = frame.split("\n");
      const body = lines.find((line) => line.startsWith("data:"));
      if (!body) continue;
      const data = JSON.parse(body.slice(5)),
        previous = run.snapshots[n];
      const cursor = lines
        .find((line) => line.startsWith("id:"))
        ?.slice(3)
        .trim();
      if (!cursor || data.truncated) await timeline(run, n);
      else if (data.milestones?.length) {
        run.events[n] = (run.events[n] || []).concat(data.milestones);
        showLog();
      }
      run.cursors[n] = cursor;
      run.snapshots[n] = data;
      if (data.location) {
        const x = Math.round((data.location.lng - 79.06) / 0.0000375),
          y = Math.round((21.16 - data.location.lat) / 0.000035);
        const index = paths.findIndex(([a, b]) => a === x && b === y);
        if (index > position) moveTo(index);
      }
      render(run);
      if (!previous || data.status !== previous.status || data.stops_before !== previous.stops_before) {
        if ($("#monitor").open && n === 1 && data.stops_before != null) refresh();
      }
    }
  }
  if (run.snapshots[n]?.status !== "DELIVERED") throw new Error("The stream closed early");
}
$("#run").onclick = async () => {
  const ctl = new AbortController(),
    timer = setTimeout(() => ctl.abort(), 65000);
  $("#run").disabled = true;
  set("#run span", "Running demo…");
  $("#error").hidden = true;
  session = null;
  moveTo(0);
  render(null);
  promptSupport();
  set("#log", "Creating two test orders…");

  try {
    const resp = await api("/api/demo/start", { method: "POST", signal: ctl.signal });
    const run = { ...(await resp.json()), snapshots: [], events: [], cursors: [], controller: ctl };
    session = run;
    enableAsk(true);
    await Promise.all([watch(run, 0), watch(run, 1)]);
    moveTo(paths.length - 1);
    set("#run span", "Run again");
    if ($("#monitor").open) refresh();
  } catch (e) {
    ctl.abort();
    session = null;
    promptSupport();
    $(".mapstate").classList.remove("running");
    set("#state", "Demo interrupted");
    set(
      "#error",
      (e.name === "AbortError" ? "Demo timed out" : e.message) + ". Try again or open API docs.",
    );
    $("#error").hidden = false;
    set("#run span", "Retry demo");
    health();
  } finally {
    clearTimeout(timer);
    $("#run").disabled = false;
  }
};
