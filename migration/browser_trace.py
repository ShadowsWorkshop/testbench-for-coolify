"""Public browser evidence for MIG-01. Keep raw browser messages and page data private."""
import re
import time
from collections import Counter
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError

from tests.bench import BASE


# Use route templates even for same-origin requests. Paths, queries and titles can contain secrets.
ROUTES = (
    "/", "/login", "/logout", "/onboarding", "/projects", "/team", "/team/members", "/storages",
    "/security/private-key", "/shell/deployments", "/shell/whats-new/announcement/dismiss",
    "/broadcasting/auth", "/livewire/update", "/livewire/livewire.js", "/api/health", "/api/v1/version",
    "/project/{id}/edit", "/project/{id}/environment/{id}/edit", "/server/{id}",
    "/project/{id}", "/project/{id}/environment/{id}", "/build/assets/{id}.js", "/build/assets/{id}.css",
    "/build/assets/{id}", "/shell/{id}", "/livewire/{id}/update", "/livewire/{id}/livewire.js",
)
TITLES = ("Dashboard | Coolify", "Login | Coolify", "Projects | Coolify", "Coolify",
          "Page Expired", "Server Error", "Not Found")
DIALOGS = ("release", "upgrade", "welcome", "refresh", "login", "search", "other")
HITS = ("input", "outside", "dialog", "iframe", "fixed", "header", "sidebar", "overlay", "other", "missing")
ERRORS = ("dynamically imported module", "Failed to fetch", "ResizeObserver", "WebSocket",
          "Content Security Policy", "CORS", "TypeError", "ReferenceError", "SyntaxError", "RangeError",
          "Failed to load resource", "Failed to load module script", "ChunkLoadError", "Mixed Content")


def route(url):
    if not url.startswith(BASE + "/"):
        return "<other origin>"
    try:
        path = urlsplit(url).path
    except ValueError:
        return "<unknown>"
    for template in ROUTES:
        if re.fullmatch(re.escape(template).replace(r"\{id\}", "[^/]+"), path):
            return template
    return "/<redacted>"


def title(text):
    if text in TITLES:
        return text
    for suffix in (" > Edit | Coolify", " | Server | Coolify", " | Coolify"):
        if text.endswith(suffix):
            return "<redacted>" + suffix
    return "<redacted>" if text else "<empty>"


# Track the actual node through the click. A locator would silently find its replacement.
# Only inspect the DOM. Never dismiss an HTML dialog, force a click or read form values.
DOM = r"""(target) => {
    if (target) {
        const state = window.__migFocus = {node: target, detached: false, disabled: false};
        state.observer = new MutationObserver(records => {
            for (const r of records) {
                if ([...r.removedNodes].some(n => n === target || n.contains(target))) state.detached = true;
                if (r.target === target && r.attributeName === 'disabled') state.disabled = true;
            }
        });
        state.observer.observe(document.documentElement,
            {childList: true, subtree: true, attributes: true, attributeFilter: ['disabled']});
    }
    const state = window.__migFocus;
    if (!target && state) state.observer.disconnect();
    const node = state?.node;
    const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
    const dialogs = 'dialog[open],[role="dialog"],[role="alertdialog"],[aria-modal="true"]';
    const kinds = [...document.querySelectorAll(dialogs)].filter(visible).map(d => {
        if (d.querySelector('#release-title') || /what.s new|changelog/i.test(d.textContent)) return 'release';
        if (/refresh|reload|page expired/i.test(d.textContent)) return 'refresh';
        if (/upgrade|updating/i.test(d.textContent)) return 'upgrade';
        if (/welcome|setup/i.test(d.textContent)) return 'welcome';
        if (/log in|login|sign in/i.test(d.textContent)) return 'login';
        if (d.querySelector('[role="searchbox"]')) return 'search';
        return 'other';
    });
    const input = node?.isConnected ? node :
        document.querySelector('main [id^="description-"]:is(input,textarea),main [name="description"]');
    const result = {
        dialogs: kinds, frames: [...document.querySelectorAll('iframe')].filter(visible).length,
        serviceWorker: !!navigator.serviceWorker?.controller, livewire: !!window.Livewire,
        shell: !!document.querySelector('main.app-main'), original: !!node, exists: !!input,
        detached: !!node && (state.detached || !node.isConnected), disabled: !!state?.disabled, hit: 'missing',
    };
    if (!input) return result;
    const r = input.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    const kind = !hit ? 'outside' : input.contains(hit) ? 'input' :
        hit.closest(dialogs) ? 'dialog' : hit.closest('iframe') ? 'iframe' :
        hit.closest('.app-topbar') ? 'header' : hit.closest('.app-sidebar') ? 'sidebar' :
        hit.closest('[class*="backdrop"],[class*="overlay"]') ? 'overlay' :
        hit.closest('.fixed') || getComputedStyle(hit).position === 'fixed' ? 'fixed' : 'other';
    return {...result, hit: kind, tag: hit?.localName, visible: visible(input), focused: document.activeElement === input,
        disabled: !!state?.disabled || input.matches(':disabled,[aria-disabled=true]'),
        readonly: !!input.readOnly, inert: !!input.closest('[inert]'),
        pointerOff: getComputedStyle(input).pointerEvents === 'none'};
}"""


def describe(data):
    if not data:
        return "document unavailable"
    kinds = Counter(d if d in DIALOGS else "other" for d in data["dialogs"])
    dialogs = " ".join(f"{d} {n}" for d, n in sorted(kinds.items())) or "none"
    hit = data["hit"] if data["hit"] in HITS else "unknown"
    if data.get("tag") in ("div", "dialog", "iframe", "label", "button", "svg", "header", "main", "body", "html"):
        hit += " " + data["tag"]
    fields = ("shell", "serviceWorker", "livewire", "original", "exists", "detached", "visible",
              "focused", "disabled", "readonly", "inert", "pointerOff")
    flags = " ".join(f"{k} {int(bool(data[k]))}" for k in fields if k in data)
    return f"{flags} hit {hit} dialogs {dialogs} visible frames {int(data['frames'])}"


class FormTrace:
    """Listen before navigation. Count only the top frame in a ten-second focus window."""

    def __init__(self, page, replay=False):
        self.page = page
        self.replay = replay
        self.tracked = False
        self.published = False
        self.errors = Counter()
        self.requests = Counter()
        self.dialogs = Counter()
        self.navigation = []
        self.loads = []
        self.samples = []
        self.click_status = "not attempted"
        self.events = {
            "framenavigated": lambda f: self.navigation.append(time.monotonic()) if f == page.main_frame else None,
            "load": lambda _: self.loads.append(time.monotonic()),
            "response": lambda r: self.failed(r.request, r.status) if r.status >= 400 else None,
            "requestfailed": lambda r: self.failed(r, None),
            "console": lambda m: self.error("console", m.text) if m.type == "error" else None,
            "pageerror": lambda e: self.error("uncaught", str(e)),
            "dialog": self.dialog,
        }

    def __enter__(self):
        self.start = time.monotonic()
        for event, handler in self.events.items():
            self.page.on(event, handler)
        return self

    def __exit__(self, *args):
        for event, handler in self.events.items():
            self.page.remove_listener(event, handler)

    def dialog(self, dialog):
        kind = dialog.type if dialog.type in ("alert", "confirm", "prompt", "beforeunload") else "other"
        self.dialogs[kind] += 1
        dialog.dismiss()  # Playwright's default when there is no listener.

    def failed(self, request, status):
        kind = request.resource_type
        method = request.method if request.method in ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS") else "other"
        if kind not in ("document", "script", "stylesheet", "image", "font", "xhr", "fetch", "websocket"):
            kind = "other"
        if status:
            answer = f"HTTP {int(status)}"
        else:
            codes = ("ERR_ABORTED", "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_RESET",
                     "ERR_NETWORK_CHANGED", "ERR_BLOCKED_BY_CLIENT", "ERR_FAILED")
            answer = next((code for code in codes if code in (request.failure or "")), "no response")
        self.requests[f"{method} {route(request.url)} {kind} {answer}"] += 1

    def error(self, source, text):
        reason = next((name for name in ERRORS if name.lower() in text.lower()), "other")
        self.errors[source + " " + reason] += 1

    def sample(self, stage, control=None):
        try:
            data = control.evaluate(DOM, timeout=1000) if control is not None else self.page.evaluate(DOM)
            if control is not None:
                self.tracked = data["original"]
            elif self.tracked and not data["original"]:
                # A full reload discards the original document and its observer.
                data["detached"] = True
            self.samples.append((stage, f"URL {route(self.page.url)} {describe(data)}"))
        except BrowserError:
            self.samples.append((stage, "document unavailable"))

    def focus(self, control):
        self.sample("before click", control)
        self.start = time.monotonic()
        try:
            control.click(timeout=5000)
            self.click_status = "clicked"
        except BrowserError as exc:
            # The full Playwright call log includes HTML, URLs and input values.
            reasons = ("intercepts pointer events", "not stable", "not visible", "not enabled",
                       "detached", "not attached", "outside of the viewport", "context was destroyed")
            self.click_status = next((r for r in reasons if r in str(exc)), "other click failure")
            raise
        finally:
            self.sample("after click")

    def publish(self, report, label):
        self.published = True
        end = self.start + 10
        remaining = end - time.monotonic()
        if remaining > 0 and not self.page.is_closed():
            self.page.wait_for_timeout(remaining * 1000)
        self.sample("end")
        try:
            heading = title(self.page.title())
        except BrowserError:
            heading = "<unavailable>"

        def line(message):
            report.line(f"browser {label} {message}")

        def count(times):
            return sum(self.start <= t < end for t in times)

        line(f"URL {route(self.page.url)} title {heading}")
        line(f"10s main navigations {count(self.navigation)} full loads {count(self.loads)} "
             f"before window navigations {sum(t < self.start for t in self.navigation)} "
             f"full loads {sum(t < self.start for t in self.loads)} click {self.click_status}")
        for stage, sample in self.samples:
            line(f"{stage} {sample}")
        for name, counts in (("native dialog", self.dialogs), ("failed request", self.requests), ("error", self.errors)):
            if not counts:
                line(name + " count 0")
            for key, n in sorted(counts.items()):
                line(f"{name} {key} count {n}")
