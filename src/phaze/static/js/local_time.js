// phaze-sms59: THE timestamp localiser. The server renders every `<time data-local-time datetime="…Z">` with its UTC text
// ("2026-12-26 08:31:25 UTC"), so with no script that is what the operator reads. This rewrites the text to the viewer's
// local time WITH its zone name and, when the element carries `data-utc-line`, appends the UTC text as a second visible
// line, so UTC stays reachable by keyboard and touch rather than only through a hover title. It runs on load and after
// every htmx swap (tab, filter, sort, page), converting each element once.
(function () {
    "use strict";

    var SELECTOR = "time[data-local-time]:not([data-local-done])";
    var formatter = null;

    function localFormatter() {
        if (formatter === null) {
            formatter = new Intl.DateTimeFormat("en-CA", {
                year: "numeric", month: "2-digit", day: "2-digit",
                hour: "2-digit", minute: "2-digit", second: "2-digit",
                hourCycle: "h23", timeZoneName: "short",
            });
        }
        return formatter;
    }

    function localText(date) {
        var parts = {};
        localFormatter().formatToParts(date).forEach(function (part) { parts[part.type] = part.value; });
        return parts.year + "-" + parts.month + "-" + parts.day + " " + parts.hour + ":" + parts.minute + ":" + parts.second + " " + parts.timeZoneName;
    }

    function convert(el) {
        var date = new Date(el.getAttribute("datetime"));
        el.setAttribute("data-local-done", "");
        if (isNaN(date.getTime())) return; // keep the server's UTC text: an unparseable stamp is shown as written
        var utc = el.textContent.trim();
        el.textContent = localText(date);
        el.setAttribute("data-utc", utc);
        if (el.hasAttribute("data-utc-line")) {
            var line = document.createElement("span");
            line.className = "block text-xs text-muted";
            line.setAttribute("data-utc-text", "");
            line.textContent = utc;
            el.appendChild(line);
        }
    }

    function run(root) {
        (root || document).querySelectorAll(SELECTOR).forEach(convert);
    }

    window.localiseTimes = run;
    document.addEventListener("DOMContentLoaded", function () { run(document); });
    document.addEventListener("htmx:load", function (event) { run(event.target || document); });
    document.addEventListener("htmx:afterSwap", function () { run(document); });
})();
