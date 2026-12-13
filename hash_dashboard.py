"""
Copyscan-AllInOne - Hash Maintenance inside the dashboard (the "Hashes" tab).

Same features and same pages as the standalone hash_maintenance.py (review,
prune, seed the credit-page and credit-banner hash databases), served by the
dashboard, with two differences that matter once everything shares one process:

  * The databases are read from disk on every request and rewritten at once,
    never cached in memory: two windows cannot overwrite each other with a
    stale list.
  * While a Step 2 review is open the databases are READ-ONLY. That review
    keeps its own in-memory copy and rewrites the files whenever it learns a
    page, which would silently undo edits made here (and vice versa).

The routes keep the paths of hash_maintenance.py (/upload_reference,
/learn/<token>, /learn_whole, /learn_banner, /cancel_reference, /delete) so
the existing templates work unchanged; only the page itself moves to /hashes.
"""

import logging
import re
import tempfile
import threading
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Dict, List, Optional

from flask import Blueprint, current_app, jsonify, render_template, request, send_file

from hash_maintenance import build_section
from utils import (
    DEFAULT_KEYBOARD_SHORTCUTS, compute_banner_slice_hash, compute_phash, is_known_credit_hash,
    load_credit_banners, load_credit_hashes, save_credit_banners, save_credit_hashes,
)

# Pending reference uploads kept at most (the oldest are deleted first).
MAX_PENDING_UPLOADS = 20

# Present in templates/hash_maintenance.html once patch_review_templates.py has
# added the navigation bar to it.
PATCH_MARKER = "dashboard-hash-nav"

# Used only for an UNPATCHED template: same sticky offset and right-aligned
# buttons as the patch gives.
FALLBACK_CSS = (
    "<style>.header{top:var(--nav-h,0px) !important}"
    ".actions-row{justify-content:flex-end !important}</style>"
)

READ_ONLY_MESSAGE = (
    "A Step 2 review is open: the hash databases are read-only until it is validated "
    "(the review would overwrite your changes)."
)


def _template_is_patched() -> bool:
    """Whether templates/hash_maintenance.html already carries the dashboard
    navigation (so the page needs nothing more). When the source cannot be
    read, assume it does and leave the page alone."""
    environment = current_app.jinja_env
    try:
        source = environment.loader.get_source(environment, 'hash_maintenance.html')[0]
    except Exception:
        return True
    return PATCH_MARKER in source


def _inject_navigation(page: str, navigation: str) -> str:
    """Puts the navigation bar right after <body> (or first if there is none)."""
    block = FALLBACK_CSS + navigation
    body = re.search(r'<body[^>]*>', page)
    return page[:body.end()] + block + page[body.end():] if body else block + page


class HashStore:
    """The three databases (credit pages, top banners, bottom banners).
    Every operation reloads the files first and saves right after, under one
    lock, so nothing is ever kept in memory between two requests."""

    BUCKETS = ('credit_hashes', 'banner_top', 'banner_bottom')

    def __init__(self, hashes_path: Path, banners_path: Path, page_threshold: int, banner_threshold: int):
        self._hashes_path = Path(hashes_path)
        self._banners_path = Path(banners_path)
        self._page_threshold = page_threshold
        self._banner_threshold = banner_threshold
        self._lock = threading.Lock()

    def sections(self) -> List[dict]:
        with self._lock:
            hashes = load_credit_hashes(self._hashes_path)
            banners = load_credit_banners(self._banners_path)
        return [
            build_section("Credit Pages (whole-page duplicates)", 'credit_hashes', hashes, self._page_threshold),
            build_section("Credit Banners — Top", 'banner_top', banners['top'], self._banner_threshold),
            build_section("Credit Banners — Bottom", 'banner_bottom', banners['bottom'], self._banner_threshold),
        ]

    def add_page(self, page_hash: str) -> bool:
        """Stores a whole-page hash unless a similar one is known. Returns
        whether it was learned."""
        with self._lock:
            hashes = load_credit_hashes(self._hashes_path)
            if is_known_credit_hash(page_hash, hashes, self._page_threshold):
                return False
            hashes.append(page_hash)
            save_credit_hashes(self._hashes_path, hashes)
            return True

    def add_banner(self, side: str, banner_hash: str) -> bool:
        """Stores a banner-slice hash for 'top' or 'bottom' unless a similar
        one is known. Returns whether it was learned."""
        with self._lock:
            banners = load_credit_banners(self._banners_path)
            if is_known_credit_hash(banner_hash, banners[side], self._banner_threshold):
                return False
            banners[side].append(banner_hash)
            if not save_credit_banners(self._banners_path, banners):
                raise OSError("Could not write the banner database (see the log file).")
            return True

    def delete(self, bucket: str, to_delete: set) -> int:
        """Removes hashes from one database. Returns how many were removed;
        raises KeyError for an unknown bucket."""
        if bucket not in self.BUCKETS:
            raise KeyError(bucket)
        with self._lock:
            if bucket == 'credit_hashes':
                hashes = load_credit_hashes(self._hashes_path)
                kept = [h for h in hashes if h not in to_delete]
                save_credit_hashes(self._hashes_path, kept)
                return len(hashes) - len(kept)
            side = 'top' if bucket == 'banner_top' else 'bottom'
            banners = load_credit_banners(self._banners_path)
            before = len(banners[side])
            banners[side] = [h for h in banners[side] if h not in to_delete]
            if not save_credit_banners(self._banners_path, banners):
                raise OSError("Could not write the banner database (see the log file).")
            return before - len(banners[side])


class ReferenceUploads:
    """Temporary reference images waiting for the user's decision
    (token -> temp file), bounded so abandoned uploads cannot pile up."""

    def __init__(self, limit: int = MAX_PENDING_UPLOADS):
        self._limit = limit
        self._lock = threading.Lock()
        self._files: "OrderedDict[str, Path]" = OrderedDict()

    def add(self, upload, suffix: str) -> str:
        fd, name = tempfile.mkstemp(suffix=suffix)
        path = Path(name)
        with open(fd, 'wb') as handle:
            upload.save(handle)
        token = uuid.uuid4().hex
        with self._lock:
            self._files[token] = path
            while len(self._files) > self._limit:
                _, oldest = self._files.popitem(last=False)
                oldest.unlink(missing_ok=True)
        return token

    def get(self, token: str) -> Optional[Path]:
        with self._lock:
            path = self._files.get(token)
        return path if path is not None and path.exists() else None

    def discard(self, token: str) -> None:
        with self._lock:
            path = self._files.pop(token, None)
        if path is not None:
            path.unlink(missing_ok=True)


def create_hash_blueprint(config: dict, *, review_open: Callable[[], bool],
                          nav_items_for: Callable[[str], List[dict]], can_quit: bool,
                          mask_popups: bool, origin_ok: Callable[[], bool]) -> Blueprint:
    """Routes of the Hashes tab.

    review_open  -> True while a Step 2 review is open (writes are refused)
    nav_items_for(active) -> navigation items of the dashboard for that page
    origin_ok    -> the dashboard's same-origin check, applied to every POST
    """
    bp = Blueprint('hashes', __name__)
    store = HashStore(
        config['credit_hashes_path'], config['credit_banners_path'],
        config.get('credit_hash_threshold', 8), config.get('credit_banner_threshold', 16),
    )
    uploads = ReferenceUploads()

    @bp.record_once
    def _expose_uploads(state):
        state.app.extensions['hash_uploads'] = uploads

    allowed_suffixes = {str(ext).lower() for ext in config.get('supported_extensions', [])}

    def error(message: str, code: int = 400):
        return jsonify(status="error", message=message), code

    @bp.before_request
    def _guard():
        # These POSTs are JSON or multipart (the templates are not changed to
        # add a header), so the same-origin check is what protects them.
        if request.method == 'POST':
            if not origin_ok():
                return error("Cross-origin request refused.", 403)
            if review_open():
                return error(READ_ONLY_MESSAGE, 409)
        return None

    @bp.route('/hashes')
    def hashes_page():
        context = dict(
            nav_items=nav_items_for('hashes'), active='hashes', can_quit=can_quit,
            mask_popups=mask_popups, pill_text='Maintenance',
        )
        page = render_template('hash_maintenance.html', sections=store.sections(), **context)
        if not _template_is_patched():
            # The template has not been patched yet: the page would have no way
            # back to the dashboard. Add the same bar here, whatever the template.
            logging.warning(
                "templates/hash_maintenance.html is not patched: using the built-in navigation bar. "
                "Run patch_review_templates.py for the permanent version."
            )
            page = _inject_navigation(page, render_template('_nav.html', nav_bleed=True, **context))
        return page

    @bp.route('/upload_reference', methods=['POST'])
    def upload_reference():
        upload = request.files.get('image')
        if not upload or not upload.filename:
            return error("No image provided.")
        suffix = Path(upload.filename).suffix.lower() or '.jpg'
        if allowed_suffixes and suffix not in allowed_suffixes:
            return error(f"Unsupported image type '{suffix}'. Allowed: {', '.join(sorted(allowed_suffixes))}")
        return jsonify(status="ok", token=uploads.add(upload, suffix))

    @bp.route('/reference_image/<token>')
    def reference_image(token):
        path = uploads.get(token)
        if path is None:
            return "Reference image not found (it may have already been processed).", 404
        return send_file(path)

    @bp.route('/learn/<token>')
    def learn_page(token):
        if uploads.get(token) is None:
            return "Reference image not found (it may have already been processed).", 404
        return render_template(
            'split.html', b64='', return_to='', mask_popups=mask_popups,
            suggest_pct=None, suggest_side='', suggest_hash='',
            context='maintenance', token=token, image_url=f'/reference_image/{token}',
            progress_pct=None, shortcuts=DEFAULT_KEYBOARD_SHORTCUTS,
            maintenance_home='/hashes',
        )

    @bp.route('/learn_whole', methods=['POST'])
    def learn_whole():
        token = (request.get_json(silent=True) or {}).get('token')
        path = uploads.get(token) if isinstance(token, str) else None
        if path is None:
            return error("Reference image not found.")
        page_hash = compute_phash(path)
        if page_hash is None:
            return error("Could not read this image.")
        learned = store.add_page(page_hash)
        uploads.discard(token)
        return jsonify(status="ok", learned=learned)

    @bp.route('/learn_banner', methods=['POST'])
    def learn_banner():
        data = request.get_json(silent=True) or {}
        token, side = data.get('token'), data.get('side')
        path = uploads.get(token) if isinstance(token, str) else None
        if path is None:
            return error("Reference image not found.")
        if side not in ('top', 'bottom'):
            return error("Invalid side.")
        try:
            cut_percent = float(data.get('cut_percent'))
        except (TypeError, ValueError):
            return error("Invalid cut position.")
        if not (0 < cut_percent < 100):
            return error("Cut position out of range.")
        banner_hash = compute_banner_slice_hash(path, cut_percent, side)
        if banner_hash is None:
            return error("Could not process this image.")
        learned = store.add_banner(side, banner_hash)
        uploads.discard(token)
        return jsonify(status="ok", learned=learned)

    @bp.route('/cancel_reference', methods=['POST'])
    def cancel_reference():
        token = (request.get_json(silent=True) or {}).get('token', '')
        uploads.discard(token if isinstance(token, str) else '')
        return jsonify(status="ok")

    @bp.route('/delete', methods=['POST'])
    def delete_hashes():
        data = request.get_json(silent=True) or {}
        hashes = data.get('hashes', [])
        if not isinstance(hashes, list) or not all(isinstance(h, str) for h in hashes):
            return error("'hashes' must be a list of strings.")
        try:
            removed = store.delete(data.get('bucket'), set(hashes))
        except KeyError:
            return error("Invalid bucket.")
        return jsonify(status="ok", removed=removed)

    return bp
