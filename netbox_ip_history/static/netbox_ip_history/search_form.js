/*
 * Unified search form (inc/search_form.html): switches the placeholder, the optional date/time input, the
 * Filters button and the help text with the selected mode. Progressive: the server renders the same state for
 * the submitted mode, so the page works without this script.
 */
(function () {
  'use strict';
  var form = document.getElementById('ip-history-search');
  if (!form) { return; }
  var radios = form.querySelectorAll('input[name="mode"]');
  if (!radios.length) { return; }
  var q = document.getElementById('ip-history-q');
  var at = document.getElementById('ip-history-at');
  var filters = document.getElementById('ip-history-filters-toggle');
  var helpTimeline = document.getElementById('search-help-timeline');
  var helpRecovery = document.getElementById('search-help-recovery');

  function apply() {
    var recovery = form.querySelector('input[name="mode"]:checked').value === 'recovery';
    q.placeholder = recovery ? form.dataset.placeholderRecovery : form.dataset.placeholderTimeline;
    if (at) { at.disabled = !recovery; at.classList.toggle('d-none', !recovery); }
    if (filters) { filters.classList.toggle('d-none', recovery); }
    if (helpTimeline) { helpTimeline.classList.toggle('d-none', recovery); }
    if (helpRecovery) { helpRecovery.classList.toggle('d-none', !recovery); }
  }

  radios.forEach(function (radio) { radio.addEventListener('change', apply); });
  apply();
})();
