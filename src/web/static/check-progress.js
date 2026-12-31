// The check progress bar under the status strip.
//
// Asks /pipeline/status every second while a check runs and every 15 seconds
// otherwise, so a scheduled check shows up too. When the check this page saw
// running ends, the bar says how it went and offers a reload: the page's own
// data is from before the check.
(function () {
  "use strict";
  const bar = document.getElementById("check-progress");
  if (!bar) return;
  const live = document.getElementById("check-live");
  const button = document.querySelector("[data-run-button]");
  const running = bar.querySelector('[data-part="running"]');
  const done = bar.querySelector('[data-part="done"]');
  const meter = bar.querySelector('[role="progressbar"]');
  const fill = bar.querySelector(".meter-fill");
  const field = (root, name) => root.querySelector(`[data-field="${name}"]`);
  const strip = (name) => document.querySelector(`[data-strip="${name}"]`);

  // The page's texts in the chosen language, with their {name} parts filled in.
  const texts = JSON.parse(document.getElementById("texts").textContent);
  const _ = (text, values = {}) =>
    texts[text].replace(/\{(\w+)\}/g, (_match, name) => values[name]);

  const FAST = 1000;
  const SLOW = 15000;
  let watching = bar.dataset.runId || null; // the check this page has seen running
  let lastLabel = field(running, "label").textContent;
  let timer = null;

  function announce(text) {
    if (live) live.textContent = text;
  }

  function setButton(isRunning) {
    if (!button) return;
    button.disabled = isRunning;
    button.textContent = isRunning ? _("Checking…") : _("Run Check");
  }

  function showProgress(p) {
    if (watching !== p.run_id) {
      watching = p.run_id;
      lastLabel = "";
    }
    bar.hidden = false;
    running.hidden = false;
    done.hidden = true;
    field(running, "label").textContent = p.label;
    field(running, "detail").textContent = p.detail;
    field(running, "percent").textContent = `${p.percent}%`;
    field(running, "step").textContent = p.step_number;
    field(running, "steps").textContent = p.steps;
    field(running, "elapsed").textContent = p.elapsed;
    fill.style.width = `${p.percent}%`;
    meter.setAttribute("aria-valuenow", p.percent);
    meter.setAttribute("aria-valuetext", `${p.percent}%, ${p.label}`);
    if (p.label !== lastLabel) {
      lastLabel = p.label;
      announce(_("Checking: {step}", { step: p.label }));
    }
    setButton(true);
  }

  function showFinished(last) {
    running.hidden = true;
    done.hidden = false;
    const dot = field(done, "level");
    dot.className = `dot dot-${last.level === "note" ? "ok" : last.level}`;
    field(done, "title").textContent = last.title;
    field(done, "duration").textContent = last.duration ? _("in {time}", { time: last.duration }) : "";
    field(done, "summary").textContent = last.summary;
    announce(`${last.title}: ${last.summary}`);
    setButton(false);
  }

  // The status strip above the bar: monitoring state, last run, active count.
  function updateStrip(s) {
    if (!s) return;
    const set = (name, text) => {
      const el = strip(name);
      if (el && el.textContent !== String(text)) el.textContent = text;
    };
    const show = (name, visible) => {
      const el = strip(name);
      if (el) el.hidden = !visible;
    };
    set("monitor", s.monitor);
    const monitorDot = strip("monitor-dot");
    if (monitorDot) monitorDot.className = `dot ${s.monitor_on ? "dot-ok" : "dot-off"}`;
    set("next", s.next_check ? _("· next {time}", { time: s.next_check }) : "");
    show("next", Boolean(s.next_check));
    if (s.last_run) {
      set("last-status", s.last_run.status);
      set("last-when", s.last_run.when);
      set("last-new", s.last_run.new);
      const lastDot = strip("last-dot");
      if (lastDot) lastDot.className = `dot dot-${s.last_run.level}`;
    }
    show("last", Boolean(s.last_run));
    show("no-runs", !s.last_run);
    if (s.active !== null && s.active !== undefined) set("active", s.active);
    show("active-item", s.active !== null && s.active !== undefined);
  }

  async function poll() {
    let next = SLOW;
    try {
      const response = await fetch("/pipeline/status", {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (response.ok) {
        const status = await response.json();
        updateStrip(status.strip);
        if (status.running && status.progress) {
          showProgress(status.progress);
          next = FAST;
        } else if (status.running) {
          next = FAST; // started, no step yet
        } else {
          if (watching && status.last && status.last.run_id === watching) {
            showFinished(status.last);
          } else if (watching) {
            bar.hidden = true; // ended without a result this page can show
          }
          watching = null;
          setButton(false);
        }
      }
    } catch (_) {
      // the server may be restarting: try again later
    }
    schedule(next);
  }

  function schedule(delay) {
    clearTimeout(timer);
    timer = document.hidden ? null : setTimeout(poll, delay);
  }

  bar.querySelector('[data-action="reload"]').addEventListener("click", () => {
    window.location.reload();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) schedule(0);
    else clearTimeout(timer);
  });
  schedule(watching ? FAST : SLOW);
})();
