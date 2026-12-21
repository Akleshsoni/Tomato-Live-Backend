"use strict";
// Each attempt goes through the public endpoint. Keep the disposable JWT in memory.
(() => {
  const dialog = $("#race");
  let report;
  $("#raceClose").onclick = () => dialog.close();
  $("#downloadRace").onclick = () => {
    if (!report) return;
    const file = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
    const anchor = document.createElement("a");
    anchor.href = URL.createObjectURL(file);
    anchor.download = "tomato-check-" + report.order_id.slice(-8) + ".json";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(anchor.href), 1000);
  };
  function message(note, kind = "") {
    set("#raceMessage", note);
    $("#raceMessage").className = kind;
  }
  function reset() {
    report = null;
    $("#downloadRace").disabled = true;
    all("#race dd, .race-totals b").forEach((node) => (node.textContent = "—"));
    set("#raceOrder", "Isolated test · No real charges");
    const cells = Array.from({ length: 20 }, (_, n) => {
      const cell = document.createElement("span");
      cell.textContent = String(n + 1).padStart(2, "0");
      return cell;
    });
    $("#raceGrid").replaceChildren(...cells);
    message("Preparing the order…");
    return cells;
  }
  async function check() {
    const cells = reset();
    const signal = AbortSignal.timeout(50000);
    const start = await (await api("/api/demo/race", { method: "POST", signal })).json();
    const { token, ...setup } = start;
    set("#raceOrder", "Test order · " + start.order_id.slice(-8).toUpperCase());
    set("#raceDuplicate", start.same_order ? "Same order" : "Different order");
    set("#raceUnpaid", "HTTP " + start.unpaid_status);
    set("#raceInvalid", "HTTP " + start.invalid_signature_status);
    set("#raceReplay", "HTTP " + start.replay_status);
    message("Waiting for the dispatch worker…");
    const prefix = "/api/riders/" + start.rider_id + "/offers";
    let offer;
    for (let n = 0; n < 20 && !offer; n++) {
      const result = await (await api(prefix, { signal }, start)).json();
      offer = result.offers.find((row) => row.order_id === start.order_id);
      if (!offer) await new Promise((resolve) => setTimeout(resolve, 250));
    }
    if (!offer) throw new Error("No matching offer arrived");
    message("Waiting for all 20 responses…");
    const endpoint = prefix + "/" + offer.offer_id + "/accept";
    const begin = performance.now();
    const attempts = await Promise.all(
      cells.map(async (cell, n) => {
        let code = 0,
          requestId = null,
          matched = false;
        try {
          const response = await fetch(endpoint, {
            method: "POST",
            signal,
            headers: { Authorization: "Bearer " + token },
          });
          code = response.status;
          requestId = response.headers.get("X-Request-ID");
          const body = await response.json();
          matched =
            code === 200
              ? body.id === start.order_id && body.rider_id === start.rider_id
              : code === 409 && body.error?.code === 409;
        } catch {
          /* Leave failures visible and count them separately. */
        }
        cell.className = !matched ? "other" : code === 200 ? "won" : "conflict";
        cell.textContent = code || "ERR";
        cell.title = "Attempt " + (n + 1) + " · " + (code ? "HTTP " + code : "Network error");
        return {
          attempt: n + 1,
          http_status: code || null,
          expected_body: matched,
          request_id: requestId,
          elapsed_ms: Math.round(performance.now() - begin),
        };
      }),
    );
    const ok = attempts.filter((a) => a.http_status === 200 && a.expected_body).length;
    const conflicts = attempts.filter((a) => a.http_status === 409 && a.expected_body).length;
    set("#raceOk", ok);
    set("#raceConflict", conflicts);
    set("#raceOther", attempts.length - ok - conflicts);
    message("Reading committed assignments…");
    const audit = await (await api("/api/demo/race/result", { signal }, start)).json();
    set("#raceRecords", audit.assignments);
    set("#raceOffers", audit.accepted_offers);
    set("#racePayments", audit.payments);
    const passed =
      ok === 1 &&
      conflicts === 19 &&
      audit.order_id === start.order_id &&
      audit.assignments === 1 &&
      audit.accepted_offers === 1 &&
      audit.payments === 1 &&
      audit.claimed &&
      !audit.queued &&
      start.same_order &&
      start.unpaid_status === 409 &&
      start.invalid_signature_status === 401 &&
      start.replay_status === 409;
    report = { ...setup, checked_at: new Date().toISOString(), passed, attempts, audit };
    $("#downloadRace").disabled = false;
    message(
      passed ? "Verified · One assignment committed" : "Unexpected result · Inspect the JSON report",
      passed ? "success" : "failed",
    );
  }
  let running = false;
  $("#raceOpen").onclick = async () => {
    dialog.showModal();
    if (running) return;
    running = true;
    try {
      await check();
    } catch (error) {
      message(error.message + ". Close and retry shortly.", "failed");
    } finally {
      running = false;
      if ($("#monitor").open) refresh();
    }
  };
})();
