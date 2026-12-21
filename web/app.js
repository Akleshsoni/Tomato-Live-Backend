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
  const response = await fetch(path, { headers, cache: "no-store", ...options });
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
function promptSupport() {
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
all(".chips button").forEach(
  (btn) =>
    (btn.onclick = async () => {
      const run = session,
        index = selected;
      if (!run) return;
      set("#answer", "Checking the order…");
      try {
        const response = await api(
          "/api/support/ask",
          {
            method: "POST",
            body: JSON.stringify({ order_id: run.orders[index], question: btn.textContent }),
          },
          run,
        );
        const data = await response.json();
        if (run === session && index === selected) set("#answer", data.answer);
      } catch (e) {
        set("#answer", e.message + ". Start another run for a fresh session.");
      }
    }),
);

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
  // Bearer headers stay in memory. Never put a JWT in an EventSource URL.
  const response = await api(
    "/api/orders/" + run.orders[n] + "/track",
    { signal: run.controller.signal },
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
      if (!frame.startsWith("data:")) continue;
      const data = JSON.parse(frame.slice(5)),
        previous = run.snapshots[n];
      run.snapshots[n] = data;
      if (data.location) {
        const x = Math.round((data.location.lng - 79.06) / 0.0000375),
          y = Math.round((21.16 - data.location.lat) / 0.000035);
        const index = paths.findIndex(([a, b]) => a === x && b === y);
        if (index > position) moveTo(index);
      }
      render(run);
      if (!previous || data.status !== previous.status || data.stops_before !== previous.stops_before) {
        await timeline(run, n);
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
  all(".chips button").forEach((b) => (b.disabled = true));
  try {
    const resp = await api("/api/demo/start", { method: "POST", signal: ctl.signal });
    const run = { ...(await resp.json()), snapshots: [], events: [], controller: ctl };
    session = run;
    all(".chips button").forEach((b) => (b.disabled = false));
    await Promise.all([watch(run, 0), watch(run, 1)]);
    moveTo(paths.length - 1);
    set("#run span", "Run again");
  } catch (e) {
    ctl.abort();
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
