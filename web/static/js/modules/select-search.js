// select-search.js — client-side filter for dynamically populated <select> lists.
//
// Image-tag/PVC/storage-class dropdowns can hold hundreds (vLLM tags: thousands)
// of entries; a native <select> gives no way to find one. Population code calls
// SelectSearch.refresh(filterEl, selectEl, noun) after rebuilding options; the
// filter input re-renders the subset whose text or value contains the query
// (case-insensitive). The blank placeholder row and the current selection are
// always kept; data-* attributes and the disabled flag are preserved.
// Escape clears the filter.
var SelectSearch = (function () {
    function capture(selectEl) {
        var items = [];
        if (!selectEl || !selectEl.options) return items;
        for (var i = 0; i < selectEl.options.length; i++) {
            var o = selectEl.options[i];
            var dataset = {};
            if (o.dataset) {
                for (var k in o.dataset) {
                    if (Object.prototype.hasOwnProperty.call(o.dataset, k)) dataset[k] = o.dataset[k];
                }
            }
            items.push({ value: o.value, text: o.textContent, disabled: !!o.disabled, dataset: dataset });
        }
        return items;
    }

    function render(selectEl, items, query) {
        var q = (query || '').trim().toLowerCase();
        var prev = selectEl.value;
        var placeholders = [];
        var kept = [];
        items.forEach(function (it) {
            if (it.value === '') { placeholders.push(it); return; }
            var hit = !q || (String(it.text) + ' ' + String(it.value)).toLowerCase().indexOf(q) !== -1;
            // Never strand the current selection by filtering it away — the user
            // typed to narrow the list, not to lose what they picked.
            if (hit || (prev && it.value === prev)) kept.push(it);
        });
        selectEl.innerHTML = '';
        placeholders.concat(kept).forEach(function (it) {
            var o = document.createElement('option');
            o.value = it.value;
            o.textContent = it.text;
            o.disabled = !!it.disabled;
            Object.keys(it.dataset || {}).forEach(function (k) { o.dataset[k] = it.dataset[k]; });
            selectEl.appendChild(o);
        });
        selectEl.value = prev || '';
        return kept.length;
    }

    function refresh(filterEl, selectEl, noun) {
        if (!selectEl) return;
        selectEl._selectSearchItems = capture(selectEl);
        var count = 0;
        selectEl._selectSearchItems.forEach(function (it) { if (it.value !== '') count++; });
        if (filterEl) {
            filterEl.value = '';
            filterEl.placeholder = '🔍 Filter ' + count + ' ' + (noun || 'options') + '…';
            filterEl.style.display = '';
        }
        return count;
    }

    function hide(filterEl) {
        if (filterEl) filterEl.style.display = 'none';
    }

    function attach(filterEl, selectEl) {
        if (!filterEl || !selectEl) return;
        filterEl.addEventListener('input', function () {
            var items = selectEl._selectSearchItems || capture(selectEl);
            render(selectEl, items, filterEl.value);
        });
        filterEl.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && filterEl.value) {
                e.stopPropagation();
                filterEl.value = '';
                filterEl.dispatchEvent(new Event('input'));
            }
        });
    }

    return { capture: capture, render: render, refresh: refresh, hide: hide, attach: attach };
})();

// Wire the known fetch-populated dropdowns (all coexist on the page).
(function () {
    if (typeof document === 'undefined') return;
    [['image-tag-filter', 'image-tag-select'],
     ['scheduler-tag-filter', 'scheduler-tag-select'],
     ['sidecar-tag-filter', 'sidecar-tag-select'],
     ['existing-pvc-filter', 'existing-pvc-select'],
     ['storage-class-filter', 'storage-class-select'],
     ['storage-class-modal-filter', 'storage-class-select-modal']].forEach(function (pair) {
        SelectSearch.attach(document.getElementById(pair[0]), document.getElementById(pair[1]));
    });
})();
