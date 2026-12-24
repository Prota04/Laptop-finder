/* "Help me choose": what is ticked as a use sets how much each thing matters,
   except where the visitor has said so. The server does the same for answers
   that are left out (profile_builder.starting_step). */
(function () {
  "use strict";
  var form = document.getElementById("profile-helper");
  if (!form) return;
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

  needs.forEach(function (need) {
    said[need] = form.elements["step_" + need].value !== start(need);
  });
  form.addEventListener("change", function (event) {
    var name = event.target.name || "";
    if (name.indexOf("step_") === 0) said[name.slice(5)] = true;
    if (name === "use") update();
  });
  update();
})();
