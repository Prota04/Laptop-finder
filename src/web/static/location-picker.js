// The location picker: OLX's location menu, two levels deep.
// Top level: search, the whole country, entity → canton/region.
// A region: "All places in the region", or some of its places and "Done".
(function () {
  'use strict';

  // Lower case, without diacritics, đ as dj: "Banja Luka" matches "banja luka".
  function fold(text) {
    return text.toLowerCase().replace(/đ/g, 'dj')
      .normalize('NFD').replace(/[̀-ͯ]/g, '').replace(/-/g, ' ').replace(/\s+/g, ' ').trim();
  }

  // The page's texts in the chosen language.
  var texts = JSON.parse(document.getElementById('texts').textContent);

  // The same label the server writes (places.selection_label).
  function labelFor(names) {
    if (!names.length) return texts['All of Bosnia and Herzegovina'];
    if (names.length <= 3) return names.join(', ');
    var parts = { first: names[0], second: names[1], n: names.length - 2 };
    return texts['{first}, {second} and {n} more'].replace(/\{(\w+)\}/g, function (_match, name) {
      return parts[name];
    });
  }

  function setUp(picker) {
    var formId = picker.dataset.form;
    var autosave = picker.dataset.autosave === 'true';
    var toggle = picker.querySelector('.loc-toggle');
    var panel = picker.querySelector('.loc-panel');
    var chosen = picker.querySelector('.loc-chosen');
    var top = picker.querySelector('.loc-top');
    var nearby = picker.querySelector('[name="location_nearby"]');
    var radius = picker.querySelector('[name="location_radius_km"]');
    var ticked = JSON.parse(picker.dataset.ticked || '[]');
    var regions = JSON.parse(picker.dataset.regions || '[]');
    var level = top;

    function places() {
      return Array.prototype.map.call(chosen.querySelectorAll('input'), function (i) { return i.value; });
    }

    function form() {
      return formId ? document.getElementById(formId) : picker.closest('form');
    }

    function syncNearby() {
      var any = places().length > 0;
      nearby.disabled = !any;
      radius.disabled = !any || !nearby.checked;
    }

    function show(next) {
      level.hidden = true;
      next.hidden = false;
      level = next;
      var search = next.querySelector('.loc-search');
      search.value = '';
      filter(next, '');
      search.focus({ preventScroll: true });
      panel.scrollIntoView({ block: 'nearest' });  // "Done" too, clear of a sticky footer
    }

    function open() {
      panel.hidden = false;
      toggle.setAttribute('aria-expanded', 'true');
      show(top);
    }

    function close() {
      panel.hidden = true;
      toggle.setAttribute('aria-expanded', 'false');
    }

    function openRegion(name, pick) {
      var view = picker.querySelector('.loc-level[data-region="' + CSS.escape(name) + '"]');
      view.querySelectorAll('.loc-city input').forEach(function (box) {
        box.checked = ticked.indexOf(box.value) >= 0 || box.value === pick;
      });
      count(view);
      show(view);
    }

    function count(view) {
      var n = view.querySelectorAll('.loc-city input:checked').length;
      view.querySelector('.loc-count').textContent = n;
      view.querySelector('.loc-done').disabled = n === 0;
    }

    // Shows what matches the search; at the top, places only while searching.
    function filter(view, query) {
      var q = fold(query);
      var shown = 0;
      view.querySelectorAll('.loc-list > li').forEach(function (li) {
        if (li.classList.contains('loc-none') || li.classList.contains('loc-group')) return;
        var item = li.querySelector('.loc-item');
        var hit = li.classList.contains('loc-hit');
        var name = item.dataset.pick || item.dataset.open || (item.querySelector('input') || {}).value || '';
        var visible = q ? (name && fold(name).indexOf(q) >= 0) : !hit;
        li.hidden = !visible;
        if (visible) shown++;
      });
      // An entity heading shows while one of its regions does.
      var heading = null;
      view.querySelectorAll('.loc-list > li').forEach(function (li) {
        if (li.classList.contains('loc-group')) { heading = li; li.hidden = true; return; }
        if (heading && !li.hidden && li.querySelector('[data-open]')) heading.hidden = false;
      });
      view.querySelector('.loc-none').hidden = shown > 0;
    }

    function choose(names, nowTicked, nowRegions) {
      chosen.innerHTML = '';
      names.forEach(function (name) {
        var input = document.createElement('input');
        input.type = 'hidden';
        input.name = 'location_places';
        input.value = name;
        if (formId) input.setAttribute('form', formId);
        chosen.appendChild(input);
      });
      ticked = nowTicked;
      regions = nowRegions;
      picker.querySelector('.loc-label').textContent = labelFor(names);
      picker.querySelectorAll('.loc-choose').forEach(function (b) {
        b.classList.toggle('is-chosen', b.dataset.choose ? regions.indexOf(b.dataset.choose) >= 0 : !names.length);
      });
      picker.querySelectorAll('.loc-open').forEach(function (b) {
        b.classList.toggle('is-chosen', regions.indexOf(b.dataset.open) >= 0);
      });
      syncNearby();
      close();
      toggle.focus();
      if (autosave) submit();
    }

    function submit() {
      var f = form();
      if (f.requestSubmit) f.requestSubmit(); else f.submit();
    }

    toggle.addEventListener('click', function () {
      if (panel.hidden) open(); else close();
    });

    panel.addEventListener('click', function (e) {
      var item = e.target.closest('button');
      if (!item) return;
      if (item.classList.contains('loc-back')) {
        show(top);
      } else if (item.dataset.open) {
        openRegion(item.dataset.open);
      } else if (item.dataset.pick) {
        openRegion(item.dataset.region, item.dataset.pick);
      } else if (item.hasAttribute('data-choose')) {
        var region = item.dataset.choose;
        choose(region ? [region] : [], [], region ? [region] : []);
      } else if (item.classList.contains('loc-done')) {
        var names = Array.prototype.map.call(level.querySelectorAll('.loc-city input:checked'), function (b) { return b.value; });
        if (names.length) choose(names, names, []);
      }
    });

    panel.addEventListener('change', function (e) {
      if (e.target.closest('.loc-city')) count(level);
      e.stopPropagation();  // the filters form must not see the picker's own boxes
    });

    panel.addEventListener('input', function (e) {
      if (e.target.classList.contains('loc-search')) filter(level, e.target.value);
    });

    panel.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { e.preventDefault(); close(); toggle.focus(); }
      if (e.key === 'Enter' && e.target.classList.contains('loc-search')) {
        e.preventDefault();  // never submit a form from the search box
        var first = Array.prototype.find.call(level.querySelectorAll('.loc-list > li'), function (li) {
          return !li.hidden && li.querySelector('.loc-item');
        });
        if (first) first.querySelector('.loc-item').click();
      }
    });

    document.addEventListener('click', function (e) {
      if (!panel.hidden && !picker.contains(e.target)) close();
    });

    nearby.addEventListener('change', function () {
      syncNearby();
      if (autosave) submit();
    });
    radius.addEventListener('change', function () {
      if (autosave && radius.value !== '') submit();
    });
    window.addEventListener('pageshow', syncNearby);  // coming Back: restored fields
    syncNearby();
  }

  document.querySelectorAll('.loc-picker').forEach(setUp);
})();
