// select-search.js — searchable combobox for dynamically populated lists.
//
// Image-tag / PVC / storage-class dropdowns can hold hundreds (vLLM tags:
// thousands) of entries. Native <select> offers no find-as-you-type, so each
// registered select is upgraded to a combobox: the native element stays in
// the DOM (hidden) as the value holder — every existing listener, inline
// onchange handler, dataset option and `.value` read keeps working unchanged —
// and a toggle button opens a panel with a pinned search input on top of the
// option list.
//
// The panel is position:fixed (viewport coordinates, flips above the toggle
// when there is not enough room below) so it is never clipped by ancestors
// with overflow:hidden (cards, modals). Open panels re-anchor on scroll/resize.
//
// The current selection and the blank placeholder row are always kept visible;
// data-* attributes and disabled options survive; Escape clears the search
// first, then closes; ArrowUp/ArrowDown + Enter give keyboard selection.
var SelectSearch = (function () {
    var combos = [];

    function copyDataset(o) {
        var dataset = {};
        if (o.dataset) {
            for (var k in o.dataset) {
                if (Object.prototype.hasOwnProperty.call(o.dataset, k)) dataset[k] = o.dataset[k];
            }
        }
        return dataset;
    }

    function captureItems(selectEl) {
        var items = [];
        if (!selectEl || !selectEl.options) return items;
        for (var i = 0; i < selectEl.options.length; i++) {
            var o = selectEl.options[i];
            items.push({ value: o.value, text: o.textContent, disabled: !!o.disabled, dataset: copyDataset(o) });
        }
        return items;
    }

    // Pure filter — exported for tests. keepValue (the current selection) is
    // always kept visible even when it does not match the query.
    function filterItems(items, query, keepValue) {
        var q = (query || '').trim().toLowerCase();
        return items.filter(function (it) {
            if (keepValue && it.value === keepValue) return true;
            if (!q) return true;
            return (String(it.text) + ' ' + String(it.value)).toLowerCase().indexOf(q) !== -1;
        });
    }

    function currentLabel(selectEl, items) {
        var i = selectEl.selectedIndex;
        if (selectEl.options && i >= 0 && selectEl.options[i]) return selectEl.options[i].textContent;
        var ph = items.filter(function (it) { return it.value === ''; })[0];
        return ph ? ph.textContent : 'Select…';
    }

    function rows(combo) {
        return Array.prototype.slice.call(combo.list.querySelectorAll('.select-combo-option'));
    }

    function visibleRows(combo) {
        return rows(combo).filter(function (r) { return r.style.display !== 'none'; });
    }

    function applyFilter(combo) {
        var items = filterItems(
            rows(combo).map(function (r) { return { value: r.getAttribute('data-value'), text: r.textContent, row: r }; }),
            combo.search.value, combo.select.value);
        var keep = {};
        items.forEach(function (it) { keep[it.value] = true; });
        var any = 0;
        rows(combo).forEach(function (r) {
            var hit = !!keep[r.getAttribute('data-value')];
            r.style.display = hit ? '' : 'none';
            if (hit) any++;
        });
        combo.empty.style.display = any ? 'none' : 'block';
        combo.active = -1;
    }

    function renderRows(combo, items) {
        combo.list.innerHTML = '';
        items.forEach(function (it) {
            var row = document.createElement('div');
            row.className = 'select-combo-option' + (it.value === '' ? ' placeholder' : '') + (it.disabled ? ' disabled' : '');
            row.setAttribute('role', 'option');
            row.setAttribute('data-value', it.value);
            row.setAttribute('aria-disabled', it.disabled ? 'true' : 'false');
            row.textContent = it.text;
            combo.list.appendChild(row);
        });
        combo.active = -1;
    }

    function positionPanel(combo) {
        var rect = combo.toggle.getBoundingClientRect();
        var maxPanel = 300; // search bar + list cap (see CSS max-height)
        var spaceBelow = window.innerHeight - rect.bottom - 8;
        var spaceAbove = rect.top - 8;
        combo.panel.style.width = rect.width + 'px';
        combo.panel.style.left = rect.left + 'px';
        if (spaceBelow < maxPanel && spaceAbove > spaceBelow) {
            // Flip above the toggle
            combo.panel.style.top = 'auto';
            combo.panel.style.bottom = (window.innerHeight - rect.top + 4) + 'px';
        } else {
            combo.panel.style.bottom = 'auto';
            combo.panel.style.top = (rect.bottom + 4) + 'px';
        }
    }

    function openPanel(combo) {
        if (combo.toggle.disabled) return;
        positionPanel(combo);
        combo.panel.style.display = 'block';
        combo.toggle.setAttribute('aria-expanded', 'true');
        combo.search.focus();
        if (combo.search.value) applyFilter(combo);
    }

    function closePanel(combo, clearSearch) {
        combo.panel.style.display = 'none';
        combo.toggle.setAttribute('aria-expanded', 'false');
        if (clearSearch !== false && combo.search.value) {
            combo.search.value = '';
            applyFilter(combo);
        }
    }

    function togglePanel(combo) {
        if (combo.panel.style.display === 'none') openPanel(combo);
        else closePanel(combo);
    }

    function setActive(combo, idx) {
        var vis = visibleRows(combo);
        if (!vis.length) return;
        idx = ((idx % vis.length) + vis.length) % vis.length;
        combo.active = idx;
        rows(combo).forEach(function (r) { r.classList.remove('active'); });
        vis[idx].classList.add('active');
        if (vis[idx].scrollIntoView) vis[idx].scrollIntoView({ block: 'nearest' });
    }

    function pickRow(combo, row) {
        var value = row.getAttribute('data-value');
        combo.select.value = value;
        combo.label.textContent = (combo.select.options && combo.select.selectedIndex >= 0 && combo.select.options[combo.select.selectedIndex])
            ? combo.select.options[combo.select.selectedIndex].textContent
            : row.textContent;
        // Fire the native change event so existing listeners (inline onchange,
        // settings.js/navigation.js handlers) run exactly as with <select>.
        var evt;
        try { evt = new Event('change'); } catch (e) { evt = document.createEvent('Event'); evt.initEvent('change', false, false); }
        combo.select.dispatchEvent(evt);
        closePanel(combo);
        combo.toggle.focus();
    }

    function buildCombo(selectEl) {
        if (!selectEl || selectEl._combo) return selectEl && selectEl._combo;
        var wrapper = document.createElement('div');
        wrapper.className = 'select-combo' + (((selectEl.style && selectEl.style.fontFamily) || '').indexOf('monospace') !== -1 ? ' select-combo-mono' : '');
        wrapper.innerHTML =
            '<button type="button" class="select-combo-toggle" aria-haspopup="listbox" aria-expanded="false">' +
                '<span class="select-combo-label"></span><span class="select-combo-caret">▾</span>' +
            '</button>' +
            '<div class="select-combo-panel" style="display:none">' +
                '<div class="select-combo-search-wrap"><input type="text" class="select-combo-search" autocomplete="off" spellcheck="false" placeholder="🔍 Search…" aria-label="Search options"></div>' +
                '<div class="select-combo-list" role="listbox"></div>' +
                '<div class="select-combo-empty" style="display:none">No matches</div>' +
            '</div>';
        selectEl.parentNode.insertBefore(wrapper, selectEl.nextSibling);
        // The native element is the hidden value holder from here on; the
        // combo (visible by default) is what the user interacts with.
        // Preserve any top margin the select carried so layout is unchanged.
        wrapper.style.marginTop = selectEl.style.marginTop || '';
        selectEl.style.display = 'none';

        var combo = {
            select: selectEl, wrapper: wrapper, active: -1,
            toggle: wrapper.querySelector('.select-combo-toggle'),
            label: wrapper.querySelector('.select-combo-label'),
            panel: wrapper.querySelector('.select-combo-panel'),
            search: wrapper.querySelector('.select-combo-search'),
            list: wrapper.querySelector('.select-combo-list'),
            empty: wrapper.querySelector('.select-combo-empty'),
        };
        // Native selects that were visible at build time keep the combo visible;
        // the three tag dropdowns are concealed at page load and revealed by
        // refresh() once tags arrive.
        selectEl._combo = combo;
        combos.push(combo);

        combo.toggle.addEventListener('click', function () { togglePanel(combo); });
        combo.toggle.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' || e.key === ' ' || e.key === 'ArrowDown') {
                e.preventDefault();
                openPanel(combo);
            }
        });
        combo.search.addEventListener('input', function () { applyFilter(combo); });
        combo.search.addEventListener('keydown', function (e) {
            if (e.key === 'ArrowDown') { e.preventDefault(); setActive(combo, (combo.active < 0 ? -1 : combo.active) + 1); }
            else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(combo, (combo.active < 0 ? visibleRows(combo).length : combo.active) - 1); }
            else if (e.key === 'Enter') {
                e.preventDefault();
                var vis = visibleRows(combo);
                if (combo.active >= 0 && vis[combo.active]) pickRow(combo, vis[combo.active]);
                else if (vis.length === 1) pickRow(combo, vis[0]);
            } else if (e.key === 'Escape') {
                e.stopPropagation();
                if (combo.search.value) { combo.search.value = ''; applyFilter(combo); }
                else { closePanel(combo, false); combo.toggle.focus(); }
            } else if (e.key === 'Tab') {
                closePanel(combo);
            }
        });
        combo.list.addEventListener('click', function (e) {
            var row = e.target;
            while (row && row !== combo.list && !(row.classList && row.classList.contains('select-combo-option'))) {
                row = row.parentNode;
            }
            if (row && row !== combo.list && !row.classList.contains('disabled')) pickRow(combo, row);
        });
        combo.list.addEventListener('mousemove', function (e) {
            var row = e.target;
            while (row && row !== combo.list && !(row.classList && row.classList.contains('select-combo-option'))) {
                row = row.parentNode;
            }
            if (!row || row === combo.list) return;
            var vis = visibleRows(combo);
            var idx = vis.indexOf(row);
            if (idx >= 0 && idx !== combo.active) setActive(combo, idx);
        });

        var items = captureItems(selectEl);
        renderRows(combo, items);
        combo.label.textContent = currentLabel(selectEl, items);
        return combo;
    }

    // Called by population code after rebuilding the select's options.
    function refresh(selectEl, noun) {
        var combo = buildCombo(selectEl);
        var items = captureItems(selectEl);
        renderRows(combo, items);
        var count = items.filter(function (it) { return it.value !== ''; }).length;
        combo.search.placeholder = '🔍 Search ' + count + ' ' + (noun || 'options') + '…';
        combo.label.textContent = currentLabel(selectEl, items);
        combo.toggle.disabled = false;
        selectEl._comboHidden = false;
        combo.wrapper.style.display = '';
        applyFilter(combo);
        return count;
    }

    // Disable the combo and show a message (e.g. "No PVCs found").
    function hide(selectEl, msg) {
        var combo = buildCombo(selectEl);
        combo.label.textContent = msg || '—';
        combo.toggle.disabled = true;
        combo.wrapper.style.display = '';
        closePanel(combo, false);
    }

    // Hide the whole combo (e.g. before tags are fetched).
    function conceal(selectEl) {
        var combo = buildCombo(selectEl);
        selectEl._comboHidden = true;
        combo.wrapper.style.display = 'none';
        closePanel(combo, false);
    }

    // Click outside closes any open panel; scroll/resize re-anchors it.
    if (typeof document !== 'undefined') {
        document.addEventListener('mousedown', function (e) {
            combos.forEach(function (combo) {
                if (combo.panel.style.display !== 'none'
                    && !combo.wrapper.contains(e.target)
                    && !combo.panel.contains(e.target)) {
                    closePanel(combo);
                }
            });
        });
        window.addEventListener('resize', function () {
            combos.forEach(function (combo) {
                if (combo.panel.style.display !== 'none') positionPanel(combo);
            });
        });
        window.addEventListener('scroll', function () {
            combos.forEach(function (combo) {
                if (combo.panel.style.display !== 'none') positionPanel(combo);
            });
        }, true);
    }

    // Auto-upgrade the known fetch-populated selects on page load.
    (function () {
        if (typeof document === 'undefined') return;
        ['image-tag-select', 'scheduler-tag-select', 'sidecar-tag-select'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) { buildCombo(el); conceal(el); }
        });
        ['existing-pvc-select', 'storage-class-select', 'storage-class-select-modal'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) buildCombo(el);
        });
    })();

    return { refresh: refresh, hide: hide, conceal: conceal, captureItems: captureItems, filterItems: filterItems };
})();
