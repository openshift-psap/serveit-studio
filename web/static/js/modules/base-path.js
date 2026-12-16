// Prefix instance-local URLs when the UI is served through the Launcher.
window.SERVEIT_BASE_PATH = document.querySelector('meta[name="serveit-base-path"]').content || '';
(function() {
    var base = window.SERVEIT_BASE_PATH;
    if (!base) return;
    function prefix(url) {
        return typeof url === 'string' && /^\/(api|static)(\/|\?|$)/.test(url) ? base + url : url;
    }
    var nativeFetch = window.fetch;
    window.fetch = function(url, options) { return nativeFetch.call(this, prefix(url), options); };
    var nativeOpen = window.open;
    window.open = function(url) { arguments[0] = prefix(url); return nativeOpen.apply(this, arguments); };
    document.addEventListener('click', function(event) {
        var link = event.target.closest('a[href^="/api/"]');
        if (link) link.setAttribute('href', prefix(link.getAttribute('href')));
    }, true);
})();
