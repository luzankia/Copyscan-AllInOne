"""
Copyscan-AllInOne - web dashboard (Run page + JSON API).

Browser front-end of the RunController: options form, step progress, live
log, questions as dialogs, Stop button. All state lives in the controller on
the server, so reloading the page (or opening it from another computer)
rebuilds the exact same view.

Two equivalent ways to start it, independent from main.py's console workflow:

    python main.py --serve [--network] [--no-browser] [--port N]
    python dashboard.py    [--network] [--no-browser] [--port N] [--config FILE]

With `main.py --serve`, the usual command line options (--root-dir, --dest-dir,
--local, --skip-step) become the defaults of the Run page's form.

Step 2 (manual review) is served by the dashboard too: when the workflow
reaches it, its internal server (loopback only, started by the step) is
reverse-proxied under the dashboard's own port and PIN, and the page that is
open in the browser switches to /review by itself. So the review shows up on
the machine you are working from, not on the one running the workflow.

API (JSON, all under the PIN gate when network access is enabled):

    GET  /api/snapshot             current run state + form defaults
    GET  /api/events?since=N&timeout=S   long-polling for new events
    POST /api/start   {root_dir?, dest_dir?, local?, steps}
    POST /api/cancel
    POST /api/answer  {id, action}
    POST /api/quit                 stops the server (cancels the active run)
    GET  /api/browse?path=P        sub-folders of P on the server ("" = start)

Folder browsing can be confined with `web_ui_browse_roots` in config.yaml
(see fs_browser.py); the confinement also applies to the folders of a run.
Failed PIN attempts are rate-limited per client address.
"""

import argparse
import html
import http.client
import ipaddress
import logging
import threading
import time
import webbrowser
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

from flask import Blueprint, Flask, Response, abort, jsonify, redirect, render_template, request
from werkzeug.serving import BaseWSGIServer, make_server

import main as copyscan_main
from fs_browser import BrowseError, BrowseRoots
from hash_dashboard import create_hash_blueprint
from run_controller import RunController
from utils import (
    console, find_free_port, get_local_ip, resolve_web_ui_host,
    resolve_web_ui_pin, setup_environment, setup_pin_protection,
)

BaseWSGIServer.allow_reuse_address = False

SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = SCRIPT_DIR / "templates"

# Labels shown in the steps list and the stepper, keyed by step token.
STEP_NAMES = {
    "0": "Extract .cbz",
    "1": "Integrity check",
    "2": "Manual sort",
    "3": "Regex cleanup",
    "4": "Empty folders",
    "5": "Rename leaves",
    "5.1": "Hash suffixes",
    "6": "Renumber",
    "7": "Compress",
    "8": "CSV rename",
    "9": "Final move",
}

# Steps that only make sense in local mode (greyed out otherwise).
LOCAL_ONLY_STEPS = {"0"}

# Longest a long-polling request may wait, in seconds.
MAX_POLL_TIMEOUT = 25.0

ALLOWED_START_KEYS = {"root_dir", "dest_dir", "local", "steps"}

# PIN attempts allowed per client address and time window (see AttemptLimiter).
PIN_MAX_ATTEMPTS = 5
PIN_WINDOW_SECONDS = 60.0


class AttemptLimiter:
    """Sliding-window limit on attempts per key (a client address).

    The delay the PIN gate adds to a wrong PIN only slows the request that
    carries it: a client sending attempts in parallel is not slowed at all.
    Limiting the attempts themselves is what makes a short PIN safe enough.
    """

    def __init__(self, max_attempts: int = PIN_MAX_ATTEMPTS, window: float = PIN_WINDOW_SECONDS,
                 clock=time.monotonic):
        self._max = max_attempts
        self._window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._attempts: Dict[str, Deque[float]] = {}

    def allow(self, key: str) -> bool:
        """Records an attempt and returns whether it is allowed."""
        now = self._clock()
        with self._lock:
            recent = self._attempts.setdefault(key, deque())
            while recent and now - recent[0] >= self._window:
                recent.popleft()
            if len(recent) >= self._max:
                return False
            recent.append(now)
            return True

    def retry_after(self, key: str) -> int:
        """Seconds until the oldest recorded attempt leaves the window."""
        now = self._clock()
        with self._lock:
            recent = self._attempts.get(key)
            if not recent:
                return 0
            return max(1, int(self._window - (now - recent[0])) + 1)


def _is_loopback(address: Optional[str]) -> bool:
    try:
        return ipaddress.ip_address(address or '').is_loopback
    except ValueError:
        return False

# Navigation of the dashboard pages. Review is only reachable while Step 2 is
# open: the Run page enables the tab by itself, other pages get it enabled (or
# not) when they are rendered (see nav_items_for in create_app).
DEFAULT_NAV_ITEMS = [
    {"id": "run", "label": "Run", "icon": "▶", "href": "/run"},
    {"id": "review", "label": "Review", "icon": "🖼", "href": "/review", "dynamic": True,
     "title": "Available while Step 2 is open"},
    {"id": "hashes", "label": "Hashes", "icon": "🧠", "href": "/hashes"},
]

# Navigation shown on the review pages (served by the Step 2 internal app).
REVIEW_PAGE_NAV_ITEMS = [
    {"id": "run", "label": "Run", "icon": "▶", "href": "/run"},
    {"id": "review", "label": "Review", "icon": "🖼", "href": "/review"},
    {"id": "hashes", "label": "Hashes", "icon": "🧠", "href": "/hashes"},
]

# Largest request body accepted (reference images uploaded in the Hashes tab).
MAX_UPLOAD_BYTES = 64 * 1024 * 1024

# Paths owned by the Step 2 review app (web_ui.py). Anything else that is not
# a dashboard route is a plain 404. Dashboard routes never start with these.
REVIEW_PREFIXES = (
    '/edit/', '/edit_', '/split/', '/thumb/', '/image/', '/trash',
    '/validate', '/mark_credit', '/api_',
)

# Request headers worth forwarding to the review app (it has no sessions).
FORWARDED_REQUEST_HEADERS = (
    'Content-Type', 'Accept', 'If-None-Match', 'If-Modified-Since', 'Range', 'If-Range',
)

# Response headers that describe the upstream connection, not the content.
HOP_BY_HOP_HEADERS = {
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te',
    'trailer', 'transfer-encoding', 'upgrade', 'server', 'date',
}


class ReviewHost:
    """Where the Step 2 internal server currently listens: a loopback port
    while a review is open, None otherwise."""

    def __init__(self, can_quit: bool):
        self._lock = threading.Lock()
        self._port: Optional[int] = None
        self._can_quit = can_quit

    @property
    def port(self) -> Optional[int]:
        with self._lock:
            return self._port

    def set(self, port: Optional[int], review_app) -> None:
        """RunController review hook: (port, app) when Step 2 opens,
        (None, None) when it ends."""
        if review_app is not None:
            configure_review_app(review_app, can_quit=self._can_quit)
        with self._lock:
            self._port = port


def configure_review_app(review_app, *, can_quit: bool) -> None:
    """Tells the Step 2 app (web_ui.py) that it runs inside the dashboard,
    through template globals its pages read: the navigation bar, where to go
    once the review is validated, and whether the quit button exists.
    web_ui.py itself needs no change."""
    review_app.jinja_env.globals.update(
        review_nav_items=REVIEW_PAGE_NAV_ITEMS,
        review_after_url='/run',
        review_can_quit=can_quit,
    )


def same_origin() -> bool:
    """False only when the browser states an Origin that is not this server."""
    origin = request.headers.get('Origin')
    return not origin or urlparse(origin).netloc == request.host


def proxy_to_review(review_host: ReviewHost, path: str):
    """Forwards the current request to the Step 2 internal server and
    streams its answer back. With no review open, pages go back to Run and
    actions get a clear error."""
    port = review_host.port
    if port is None:
        if request.method == 'GET':
            return redirect('/run')
        return jsonify(status="error", message="No review is open."), 409
    if request.method == 'POST' and not same_origin():
        return jsonify(status="error", message="Cross-origin request refused."), 403

    target = quote(path)
    if request.query_string:
        target += '?' + request.query_string.decode('latin-1')
    headers = {name: request.headers[name] for name in FORWARDED_REQUEST_HEADERS if name in request.headers}
    body = request.get_data() if request.method == 'POST' else None

    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=120)
    try:
        connection.request(request.method, target, body=body, headers=headers)
        upstream = connection.getresponse()
    except OSError:
        connection.close()
        return Response("The review server is not reachable.", status=502, mimetype='text/plain')

    def stream():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            connection.close()

    response_headers = [(k, v) for k, v in upstream.getheaders() if k.lower() not in HOP_BY_HOP_HEADERS]
    return Response(stream(), status=upstream.status, headers=response_headers)


def build_defaults(config: dict, browse_roots: Optional[BrowseRoots] = None) -> dict:
    """What the Run page needs to build its form: default folders, every
    step with its default state, and the local-mode step profile (None when
    config.yaml defines no `local_steps`)."""
    steps_active = config['steps_active']
    steps = []
    for token in copyscan_main.VALID_STEP_TOKENS:
        key = copyscan_main.step_key_for(token)
        # Same fallback as execute_workflow: step 5.1 follows step 5.
        fallback = steps_active.get('step_5', True) if key == 'step_5_1' else False
        steps.append({
            "token": token,
            "key": key,
            "name": STEP_NAMES.get(token, token),
            "default": bool(steps_active.get(key, fallback)) and (
                token not in LOCAL_ONLY_STEPS or bool(config.get('local_mode', False))),
            "local_only": token in LOCAL_ONLY_STEPS,
        })

    local_steps = config.get('local_steps')
    return {
        "root_dir": config['root_dir'],
        "dest_dir": config['dest_dir'],
        "local": bool(config.get('local_mode', False)),   # set by `main.py --serve --local`
        "steps": steps,
        "local_steps": [str(token) for token in local_steps] if local_steps is not None else None,
        "browse": {
            "restricted": bool(browse_roots and browse_roots.restricted),
            "roots": browse_roots.labels if browse_roots else [],
        },
    }


def parse_start_options(data: Any, browse_roots: Optional[BrowseRoots] = None
                        ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validates the body of POST /api/start. Returns (options, None) ready
    for main.apply_run_options, or (None, error message). With confined
    browsing, root_dir and dest_dir must lie inside the allowed folders."""
    if not isinstance(data, dict):
        return None, "Expected a JSON object."

    unknown = sorted(set(data) - ALLOWED_START_KEYS)
    if unknown:
        return None, f"Unknown option(s): {', '.join(unknown)}."

    options: Dict[str, Any] = {}

    for key in ("root_dir", "dest_dir"):
        if key in data:
            value = data[key]
            if not isinstance(value, str) or not value.strip():
                return None, f"'{key}' must be a non-empty string."
            options[key] = value.strip()
            if browse_roots and not browse_roots.allows(options[key]):
                return None, (f"'{key}' is outside the allowed folders "
                              f"({', '.join(browse_roots.labels)}).")

    if "root_dir" in options and not Path(options["root_dir"]).is_dir():
        return None, f"root_dir is not an existing folder: {options['root_dir']}"

    local = data.get("local", False)
    if not isinstance(local, bool):
        return None, "'local' must be true or false."
    options["local"] = local

    steps = data.get("steps")
    if not isinstance(steps, list) or any(isinstance(t, bool) for t in steps):
        return None, "'steps' must be a list of step numbers."
    tokens = [str(token) for token in steps]
    invalid = [t for t in tokens if t not in copyscan_main.VALID_STEP_TOKENS]
    if invalid:
        return None, f"Invalid step(s): {', '.join(invalid)}."
    if not tokens:
        return None, "Select at least one step."
    options["steps"] = tokens

    return options, None


def create_dashboard_blueprint(controller: RunController, defaults: dict, *,
                               nav_items: List[dict], mask_popups: bool = False,
                               quit_hook=None, browse_roots: Optional[BrowseRoots] = None) -> Blueprint:
    """Routes of the dashboard. `quit_hook` (optional) is called, shortly
    after the response, to stop the server; without it the Quit button and
    /api/quit are unavailable."""
    bp = Blueprint('dashboard', __name__)
    browse_roots = browse_roots or BrowseRoots()

    @bp.before_request
    def _guard_state_changing_requests():
        """POSTs must be JSON (a cross-site <form> cannot send that without
        a CORS preflight) and, when the browser says where they come from,
        must come from this very server."""
        if request.method != 'POST':
            return None
        if not same_origin():
            return jsonify(status="error", message="Cross-origin request refused."), 403
        if not request.is_json:
            return jsonify(status="error", message="JSON body required."), 415
        return None

    def error(message: str, code: int = 400):
        return jsonify(status="error", message=message), code

    @bp.route('/run')
    def run_page():
        return render_template(
            'run.html', nav_items=nav_items, active='run',
            mask_popups=mask_popups, can_quit=quit_hook is not None,
        )

    @bp.route('/api/snapshot')
    def api_snapshot():
        return jsonify(run=controller.snapshot(), defaults=defaults)

    @bp.route('/api/events')
    def api_events():
        # Parsed by hand: request.args.get(type=...) silently falls back to
        # the default when the conversion fails, which would hide a bad client.
        try:
            since = int(request.args.get('since', '0'))
            timeout = float(request.args.get('timeout', '0'))
        except ValueError:
            return error("Invalid 'since' or 'timeout'.")
        timeout = max(0.0, min(timeout, MAX_POLL_TIMEOUT))
        return jsonify(controller.events_since(max(since, 0), timeout))

    @bp.route('/api/browse')
    def api_browse():
        try:
            return jsonify(status="ok", **browse_roots.browse(request.args.get('path', '')))
        except BrowseError as refusal:
            return error(refusal.message, refusal.status)

    @bp.route('/api/start', methods=['POST'])
    def api_start():
        options, problem = parse_start_options(request.get_json(silent=True), browse_roots)
        if problem:
            return error(problem)
        started, message = controller.start(options)
        if not started:
            return error(message, 409)
        return jsonify(status="ok")

    @bp.route('/api/cancel', methods=['POST'])
    def api_cancel():
        return jsonify(status="ok", cancelled=controller.cancel())

    @bp.route('/api/answer', methods=['POST'])
    def api_answer():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('id'), str) \
                or not isinstance(data.get('action'), str):
            return error("Expected {id, action}.")
        refusal = controller.answer(data['id'], data['action'])
        if refusal:
            return error(refusal, 409)
        return jsonify(status="ok")

    @bp.route('/api/quit', methods=['POST'])
    def api_quit():
        if quit_hook is None:
            return error("Quit is not available.", 404)
        if controller.cancel():
            controller.join(10)
        threading.Timer(0.3, quit_hook).start()
        return jsonify(status="ok")

    return bp


def create_app(config: dict, *, runner=None, quit_hook=None, nav_items=None,
               web_pin: Optional[str] = None) -> Tuple[Flask, RunController]:
    """Builds the dashboard Flask app and its RunController. `runner`
    defaults to main.make_runner(config) and is only replaced in tests."""
    app = Flask(__name__, template_folder=str(TEMPLATES_DIR))
    app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_BYTES
    browse_roots = BrowseRoots(config.get('web_ui_browse_roots'))   # ValueError if malformed

    # PIN gate for network-access mode: only ever triggers for clients
    # connecting from outside this machine (see setup_pin_protection).
    if web_pin:
        setup_pin_protection(app, web_pin)

        limiter = AttemptLimiter()
        app.extensions['pin_limiter'] = limiter

        @app.before_request
        def _limit_pin_attempts():
            # Only the PIN form is limited; the machine itself is never throttled.
            if request.endpoint == '_pin_verify' and not _is_loopback(request.remote_addr):
                if not limiter.allow(request.remote_addr or '?'):
                    return Response(
                        "Too many PIN attempts: wait a moment before trying again.",
                        status=429, mimetype='text/plain',
                        headers={'Retry-After': str(limiter.retry_after(request.remote_addr or '?'))})
            return None

    review_host = ReviewHost(can_quit=quit_hook is not None)
    controller = RunController(runner or copyscan_main.make_runner(config),
                               review_hook=review_host.set)
    items = nav_items or DEFAULT_NAV_ITEMS
    mask_popups = bool(config.get('mask_security_popups', False))

    def nav_items_for(active: str) -> List[dict]:
        """Navigation of a server-rendered page: the Review tab is enabled
        only while a review is open."""
        return [dict(item, enabled=review_host.port is not None) if item.get('dynamic') else dict(item)
                for item in items]

    app.register_blueprint(create_dashboard_blueprint(
        controller, build_defaults(config, browse_roots),
        nav_items=items, mask_popups=mask_popups, quit_hook=quit_hook,
        browse_roots=browse_roots,
    ))
    # The Hashes tab needs the hash database paths (always present in a real config).
    if config.get('credit_hashes_path') and config.get('credit_banners_path'):
        app.register_blueprint(create_hash_blueprint(
            config, review_open=lambda: review_host.port is not None,
            nav_items_for=nav_items_for, can_quit=quit_hook is not None,
            mask_popups=mask_popups, origin_ok=same_origin,
        ))

    @app.route('/')
    def index():
        # Same URL as the classic Step 2 gallery: during a review "/" is the
        # gallery (the review pages link back to it), otherwise the Run page.
        if review_host.port is not None:
            return proxy_to_review(review_host, '/')
        # The reference-image page of the Hashes tab (split.html, maintenance
        # mode) goes back to "/" when it is done or cancelled: send it to the
        # Hashes tab, whether or not that template has been patched.
        if urlparse(request.referrer or '').path.startswith('/learn/'):
            return redirect('/hashes')
        return redirect('/run')

    # "/review/" works too (no redirect, no 404).
    @app.route('/review', strict_slashes=False)
    def review_home():
        return proxy_to_review(review_host, '/')

    @app.route('/<path:rest>', methods=['GET', 'POST'])
    def review_proxy(rest):
        # "/Review", "/REVIEW/"...: same page, whatever the capitalisation.
        if rest.strip('/').lower() == 'review':
            return proxy_to_review(review_host, '/')
        path = '/' + rest
        if not path.startswith(REVIEW_PREFIXES):
            abort(404)
        return proxy_to_review(review_host, path)

    @app.after_request
    def _identify(response):
        # Lets anyone check which program answers on a port (browser dev tools,
        # curl -I): the dashboard, as opposed to a leftover Step 2 server.
        response.headers.setdefault('X-Copyscan', 'dashboard')
        return response

    @app.errorhandler(404)
    def not_found(_error):
        # Says exactly what was requested, so a wrong URL is obvious at a glance
        # (answers proxied from the review server are not affected: they are
        # responses, not exceptions).
        logging.warning("404 for %s %s (review open: %s)", request.method, request.path,
                        review_host.port is not None)
        page = (
            "<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><title>Not found</title></head>"
            "<body style=\"font-family:'Segoe UI',Arial,sans-serif;background:#121212;color:#fff;padding:40px;\">"
            f"<h2>404 — nothing at <code>{html.escape(request.path)}</code></h2>"
            "<p>Dashboard pages: <a style='color:#38bdf8' href='/run'>/run</a>, "
            "<a style='color:#38bdf8' href='/review'>/review</a> (only while Step 2 is open), "
            "<a style='color:#38bdf8' href='/hashes'>/hashes</a>.</p>"
            f"<p style='color:#aaa'>Step 2 review open right now: <b>{'yes' if review_host.port is not None else 'no'}</b>.</p>"
            "</body></html>"
        )
        return Response(page, status=404, mimetype='text/html')

    return app, controller


def run_server(config: dict, *, port: Optional[int] = None, open_browser: bool = True,
               network: bool = False) -> None:
    """Starts the dashboard for an already loaded and resolved config and
    blocks until it is stopped (Ctrl+C or the quit button).

    `network` forces network access (bind to 0.0.0.0, PIN mandatory),
    otherwise config.yaml's web_ui_network_access decides. Logging and the
    console encoding are configured once here, for the whole server lifetime,
    never per run.
    """
    setup_environment(config['log_path'], config['log_enabled'])

    pin = resolve_web_ui_pin(config)
    network = network or bool(config.get('web_ui_network_access', False))
    host = resolve_web_ui_host({'web_ui_network_access': network, 'web_ui_pin': pin})

    preferred_port = port or config['web_port']
    port = find_free_port(preferred_port, host=host)
    if port != preferred_port:
        console.print(f"[yellow]Port {preferred_port} is busy, using {port} instead.[/yellow]")

    # The workflow must know which port the dashboard really got (it may differ
    # from web_port when that one was busy): the Step 2 internal server avoids it.
    config['dashboard_port'] = port

    server_holder: Dict[str, Any] = {}
    try:
        app, controller = create_app(
            config, quit_hook=lambda: server_holder['server'].shutdown(), web_pin=pin
        )
    except ValueError as problem:
        console.print(f"[bold red]Invalid configuration: {problem}[/bold red]")
        raise SystemExit(1)
    server = make_server(host, port, app, threaded=True)
    server_holder['server'] = server

    url = f"http://127.0.0.1:{port}"
    console.print(f"[bold green]Copyscan dashboard running at {url}[/bold green]")
    if host == '0.0.0.0':
        console.print(f"[bold green]Also reachable on your network at: http://{get_local_ip()}:{port}[/bold green]")
        console.print("[yellow]Closing your RDP session is fine; logging off Windows would stop the server.[/yellow]")
    console.print("[yellow]Press Ctrl+C (or use the ⏻ button in the page) to stop.[/yellow]")

    if open_browser:
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("\n[blue]Shutting down.[/blue]")
        if controller.cancel():
            controller.join(10)
    console.print("[blue]Dashboard stopped.[/blue]")


def main():
    parser = argparse.ArgumentParser(
        description="Copyscan-AllInOne web dashboard: launch and follow the workflow from a browser."
    )
    parser.add_argument('--config', type=str, default=str(copyscan_main.DEFAULT_CONFIG_PATH),
                        help=f"Path to config.yaml (default: {copyscan_main.DEFAULT_CONFIG_PATH})")
    parser.add_argument('--port', type=int, default=None,
                        help="Preferred port (default: web_port in config.yaml). "
                             "If busy, the next free port is used automatically.")
    parser.add_argument('--no-browser', action='store_true', help="Don't auto-open a browser tab")
    parser.add_argument('--network', action='store_true',
                        help="Force network access (bind to 0.0.0.0), overriding "
                             "config.yaml's web_ui_network_access setting.")
    args = parser.parse_args()

    config = copyscan_main.load_config(args.config)
    config = copyscan_main.resolve_project_paths(config)
    run_server(config, port=args.port, open_browser=not args.no_browser, network=args.network)


if __name__ == '__main__':
    main()
