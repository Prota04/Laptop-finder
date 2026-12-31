/* "Help me choose": shows what the answers find after every one of them, and
   lets what is ticked as a use set how much each thing matters, except where
   the visitor has said so (as profile_builder.starting_step does for answers
   that are left out). Without this script the button does the first part. */
(function () {
  "use strict";
  var form = document.getElementById("profile-helper");
  var result = document.getElementById("profile-result");
  if (!form || !result) return;
  var ORDER = ["little", "normal", "lot"];
  var uses = Array.from(form.querySelectorAll('input[name="use"]'));
  var needs = Object.keys(JSON.parse(uses[0].dataset.steps));
  var said = {};

  function start(need) {
    var ticked = uses.filter(function (u) { return u.checked; });
    if (ticked.length > 1) ticked = ticked.filter(function (u) { return u.value !== "any"; });
    if (!ticked.length) return "normal";
    return ORDER[Math.max.apply(null, ticked.map(function (u) {
      return ORDER.indexOf(JSON.parse(u.dataset.steps)[need]);
    }))];
  }

  function update() {
    needs.forEach(function (need) {
      if (!said[need]) form.elements["step_" + need].value = start(need);
    });
    uses.forEach(function (use) {  // how demanding: only of a ticked use
      form.querySelectorAll('input[name="kind_' + use.value + '"]').forEach(function (kind) {
        kind.disabled = !use.checked;
      });
    });
  }

  /* ---- the results ---- */
  var waiting = null, asking = null, broken = false;
  var count = document.getElementById("fit-count");
  var usual = document.getElementById("budget-usual");
  form.classList.add("live");

  function answered() {
    return uses.some(function (u) { return u.checked; }) && form.elements.budget.value !== "" && form.checkValidity();
  }

  function query() {
    var fields = new URLSearchParams();
    new FormData(form).forEach(function (value, name) { if (value !== "") fields.append(name, value); });
    return fields.toString();
  }

  function show(html) {
    // A minimum is changed inside the part being replaced: stay on it.
    var focused = result.contains(document.activeElement) ? document.activeElement.id : "";
    var name = result.querySelector('.add-form input[name="name"]');
    var typed = name && name.value !== name.defaultValue ? name.value : null;
    result.innerHTML = html;
    if (focused && document.getElementById(focused)) document.getElementById(focused).focus({ preventScroll: true });
    name = result.querySelector('.add-form input[name="name"]');
    if (name && typed !== null) name.value = typed;
    var fits = document.getElementById("fit-text"), panel = result.querySelector("[data-usual]");
    count.textContent = fits ? fits.textContent : "";
    if (panel) usual.textContent = panel.dataset.usual;
  }

  function ask() {
    var asked = query(), mine = asking = new AbortController();
    result.setAttribute("aria-busy", "true");
    fetch("/profiles/choose/result?" + asked, { signal: mine.signal }).then(function (response) {
      if (!response.ok && response.status !== 422) throw new Error(response.status);
      return response.text();
    }).then(function (html) {
      if (mine !== asking) return;
      show(html);
      history.replaceState(null, "", "/profiles/choose?" + asked);
      done(mine);
    }).catch(function (error) {
      if (error.name === "AbortError") return;
      broken = true;  // then the button opens the page anew
      done(mine);
    });
  }

  function done(mine) {
    if (mine !== asking) return;
    asking = null;
    result.removeAttribute("aria-busy");
  }

  function renew(delay) {
    clearTimeout(waiting);
    if (asking) asking.abort();
    asking = null;
    result.removeAttribute("aria-busy");
    var ready = answered();
    result.classList.toggle("stale", !ready && !!document.getElementById("fit-text"));
    if (ready) waiting = setTimeout(ask, delay);
  }

  needs.forEach(function (need) {
    said[need] = form.elements["step_" + need].value !== start(need);
  });
  // The minimums belong to the form but stand in the results, outside it.
  document.addEventListener("change", function (event) {
    if (event.target.form !== form) return;
    var name = event.target.name || "";
    if (name.indexOf("step_") === 0) said[name.slice(5)] = true;
    if (name === "use") update();
    renew(150);
  });
  form.addEventListener("input", function (event) {
    if (event.target.type === "number") renew(700);  // still typing
  });
  form.addEventListener("submit", function (event) {
    if (broken) return;
    event.preventDefault();
    clearTimeout(waiting);
    if (asking) asking.abort();
    ask();
    result.scrollIntoView({ behavior: "smooth" });
  });
  update();
})();
