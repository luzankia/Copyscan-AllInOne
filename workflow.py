"""
Copyscan-AllInOne - main workflow steps (Step 0 through Step 9).

Each step function takes the resolved config dict and a WorkflowUI, and
returns "next" or "quit" to tell main.py's execute_workflow() how to
proceed. Steps never print or prompt directly: everything user-facing goes
through the WorkflowUI (see ui.py).
"""

import subprocess
import time
import re
import csv
import os
import logging
import shutil
import socket
import webbrowser
import zipfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from utils import (
    get_leaf_dirs, get_parent2_dirs, merge_directories, resolve_conflict,
    find_free_port, resolve_keyboard_shortcuts, resolve_web_ui_host, get_local_ip,
    resolve_web_ui_pin, purge_trash, resolve_preload_settings,
    resolve_banner_dedup_threshold
)
from web_ui import start_web_ui


def _report_step_errors(step_name, errors, ui, groups=None):
    """Shows a step's error list through the UI and mirrors it in the log.

    Also publishes it as a persistent list (ui.report_issues), optionally
    `groups` = [(heading, lines), ...] to organise it, so that a graphical
    front-end can keep it readable while the user chooses what to do."""
    ui.error(f"✗ Errors occurred during {step_name}:")
    for err in errors:
        logging.warning(f"[{step_name}] {err}")
        ui.detail(f"  - {err}")
    ui.report_issues(step_name, groups if groups is not None else [("", list(errors))])


def handle_step_error(errors, step_name, ui) -> str:
    """Standardized error handler for steps 0 and 3 to 9.

    Returns "next" when there is nothing to report, otherwise asks the user
    whether to continue or quit.
    """
    if not errors:
        ui.report_issues(step_name, [])
        ui.success(f"✓ {step_name} completed successfully.")
        return "next"

    _report_step_errors(step_name, errors, ui)
    return ui.ask_action(step_name, [
        ("Next step", "next"),
        ("Quit", "quit"),
    ])

def _dir_stats(directory):
    """Returns (file_count, total_bytes) of every file under directory."""
    count, total = 0, 0
    for file in directory.rglob('*'):
        if file.is_file():
            count += 1
            total += file.stat().st_size
    return count, total


def _archive_stats(archive_path):
    """Returns (file_count, total_uncompressed_bytes) of a zip archive,
    directory entries excluded."""
    with zipfile.ZipFile(archive_path, 'r') as zf:
        entries = [i for i in zf.infolist() if not i.is_dir()]
    return len(entries), sum(i.file_size for i in entries)


def _has_single_root_folder(zip_ref):
    """Checks whether the archive's content sits under one single root folder."""
    namelist = zip_ref.namelist()
    root_items = set(path.split('/')[0] for path in namelist if path.strip('/'))

    if len(root_items) == 1:
        root_item = next(iter(root_items))
        for path in namelist:
            if '/' in path and path.startswith(root_item + '/'):
                return True

    return False


def _extract_cbz(cbz_path, root_dir):
    """Extracts one .cbz archive into root_dir: directly there when the
    archive's content already sits under a single root folder (that folder
    becomes the chapter folder), otherwise into a folder named after the
    archive."""
    with zipfile.ZipFile(cbz_path, 'r') as zip_ref:
        if _has_single_root_folder(zip_ref):
            zip_ref.extractall(path=root_dir)
        else:
            extract_path = root_dir / cbz_path.stem
            extract_path.mkdir(exist_ok=True)
            zip_ref.extractall(path=extract_path)


def _list_cbz(root_dir):
    """The .cbz archives sitting directly in root_dir, sorted by name."""
    return sorted(
        p for p in root_dir.iterdir() if p.is_file() and p.suffix.lower() == '.cbz'
    )


def step_0_extract(config, ui):
    """Step 0 (local mode only): extracts the .cbz archives sitting directly
    in root_dir, then removes them.

    All-or-nothing: no archive is removed unless every extraction succeeded.
    On failure the user can retry the failed archives or quit (continuing
    on half-extracted folders is deliberately not offered). When there is
    no archive at all, the step only reports what it found and moves on.
    Replaces the extraction part of the former local.py.
    """
    step_name = "Step 0 (Archive Extraction)"

    if not config.get('local_mode', False):
        ui.info("Step 0: Skipped (archive extraction only applies with --local).")
        return "next"

    root_dir = Path(config['root_dir'])
    if not root_dir.is_dir():
        return handle_step_error([f"root_dir not found: {root_dir}"], step_name, ui)

    cbz_files = _list_cbz(root_dir)

    if not cbz_files:
        exts = {str(ext).lower() for ext in config['supported_extensions']}
        image_dirs = [
            leaf for leaf in get_leaf_dirs(root_dir, local_mode=True)
            if any(f.is_file() and f.suffix.lower() in exts for f in leaf.rglob('*'))
        ]
        if image_dirs:
            ui.info(
                f"Step 0: no .cbz archive found, but {len(image_dirs)} subfolder(s) "
                f"with images were detected. Nothing to extract."
            )
        else:
            ui.warning("Step 0: no .cbz archive and no subfolder containing images was found.")
        return "next"

    ui.step(f"Step 0: found {len(cbz_files)} .cbz archive(s).")

    extracted = []
    pending = cbz_files
    while True:
        errors = []
        with ui.progress("Step 0: Extracting .cbz archives...", total=len(pending)) as bar:
            for cbz_path in pending:
                try:
                    _extract_cbz(cbz_path, root_dir)
                    extracted.append(cbz_path)
                    logging.info(f"Extracted archive: {cbz_path}")
                except Exception as e:
                    errors.append(f"Extraction failed for {cbz_path.name}: {e}")
                    logging.error(f"Extraction failed for {cbz_path}: {e}")
                bar.advance()

        if not errors:
            break

        _report_step_errors(step_name, errors, ui)
        ui.warning("For safety, no archive was removed.")
        action = ui.ask_action(step_name, [
            ("Retry the failed archive(s)", "retry"),
            ("Quit", "quit"),
        ])
        if action == "quit":
            return "quit"

        # Rescan instead of reusing the old list: meanwhile the user may
        # have replaced, repaired or removed the failing archive(s).
        pending = [p for p in _list_cbz(root_dir) if p not in extracted]
        if not pending:
            break

    ui.success("Extraction completed successfully. Cleaning up archives...")
    cleanup_errors = []
    for cbz_path in extracted:
        try:
            cbz_path.unlink()
            logging.info(f"Removed extracted archive: {cbz_path}")
        except FileNotFoundError:
            pass  # already gone, nothing to clean up
        except Exception as e:
            cleanup_errors.append(f"Could not remove {cbz_path.name}: {e}")
            logging.error(f"Could not remove {cbz_path}: {e}")

    return handle_step_error(cleanup_errors, step_name, ui)


def _prompt_integrity_action(errors_by_leaf, ui):
    """Reports Step 1's results and asks what to do next.

    errors_by_leaf maps each Leaf folder that contains corrupted files to its
    list of error messages (folders without errors must not be in it).

    Returns one of: "next", "rescan_corrupted", "rescan_all", "quit".
    """
    step_name = "Step 1 (Integrity Check)"
    all_errors = [err for errors in errors_by_leaf.values() for err in errors]

    if not all_errors:
        ui.report_issues(step_name, [])
        ui.success(f"✓ {step_name} completed successfully.")
        return "next"

    # One group per chapter folder, file names relative to it.
    groups = [
        (str(leaf), [err.replace(f"{leaf}{os.sep}", "") for err in leaf_errors])
        for leaf, leaf_errors in errors_by_leaf.items()
    ]
    _report_step_errors(step_name, all_errors, ui, groups)
    return ui.ask_action(step_name, [
        ("Next step", "next"),
        (f"Rescan only the {len(errors_by_leaf)} folder(s) with corrupted files", "rescan_corrupted"),
        ("Rescan everything", "rescan_all"),
        ("Quit", "quit"),
    ])


def step_1_integrity(config, ui):
    """Step 1: checks image integrity via ImageMagick, one worker thread per chapter folder.

    When corrupted files are found, the user can continue, rescan only the
    folders that had errors, rescan everything, or quit.
    """
    root_dir = Path(config['root_dir'])
    timeout = config['im_timeout']
    exts = set(config['supported_extensions'])
    local_mode = config.get('local_mode', False)

    # None = scan every Leaf folder; otherwise only the Leaf folders in this
    # set are (re)checked (used by "rescan only corrupted folders").
    scope = None

    while True:
        # Group files per chapter so one thread handles a whole chapter sequentially.
        leaf_files = {}
        for leaf in get_leaf_dirs(root_dir, local_mode):
            if scope is not None and leaf not in scope:
                continue
            files = [
                f for f in leaf.iterdir()
                if f.is_file() and f.suffix.lower() in exts
            ]
            if files:
                leaf_files[leaf] = files

        total_files = sum(len(files) for files in leaf_files.values())
        if total_files == 0:
            if scope is None:
                ui.info("Step 1: No image files found to check.")
            else:
                ui.info("Step 1: No image files left in the folders to rescan.")
            return "next"

        def check_single_file(file_path):
            """Runs magick identify on one file; returns an error string, or None if OK."""
            try:
                res = subprocess.run(
                    ["magick", "identify", "-verbose", "-regard-warnings", str(file_path)],
                    capture_output=True,
                    timeout=timeout
                )
                if res.returncode != 0:
                    logging.warning(f"Corrupted image: {file_path}")
                    return f"Corrupted: {file_path}"
            except subprocess.TimeoutExpired:
                logging.warning(f"ImageMagick timeout: {file_path}")
                return f"Timeout: {file_path}"
            except Exception as e:
                return f"Error {file_path}: {e}"
            return None

        # Leaf folder -> its error messages (only folders with at least one error).
        errors_by_leaf = {}

        with ui.progress(
            "Step 1: Checking image integrity (one thread per chapter)...",
            total=total_files
        ) as bar:

            def check_chapter(files):
                """Runs in a single worker thread: checks every image of one
                chapter sequentially, so a whole chapter's pages are handled
                without spawning a separate thread per file."""
                chapter_errors = []
                for f in files:
                    result = check_single_file(f)
                    if result:
                        chapter_errors.append(result)
                    bar.advance()
                return chapter_errors

            with ThreadPoolExecutor(max_workers=os.cpu_count()) as executor:
                futures = {
                    leaf: executor.submit(check_chapter, files)
                    for leaf, files in leaf_files.items()
                }
                try:
                    for leaf, future in futures.items():
                        chapter_errors = future.result()
                        if chapter_errors:
                            errors_by_leaf[leaf] = chapter_errors
                except BaseException:
                    # Cancellation (or Ctrl+C): don't start the chapters
                    # still waiting in the queue.
                    for pending in futures.values():
                        pending.cancel()
                    raise

        action = _prompt_integrity_action(errors_by_leaf, ui)

        if action == "rescan_corrupted":
            scope = set(errors_by_leaf)
            continue
        if action == "rescan_all":
            scope = None
            continue

        # "next" or "quit": main.py's execute_workflow() handles both.
        return action

def _pick_loopback_port(avoid):
    """A free port on 127.0.0.1 chosen by the OS (high range), never one of `avoid`.

    The embedded review server must never share a port with the dashboard: on
    Windows a server bound to 127.0.0.1:P takes over the connections that
    arrive on 127.0.0.1:P even when another one listens on 0.0.0.0:P, so the
    page opened on that address would suddenly be answered by the review
    server alone (its own pages, 404 for everything else)."""
    avoid = {port for port in avoid if port}
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        if port not in avoid:
            return port
    raise RuntimeError("Could not find a free local port for the review server.")


def step_2_web_ui(config, ui):
    """Step 2: launches the Flask Web UI for manual review/editing, and blocks until validated."""
    root_dir = Path(config['root_dir'])
    # A front-end that serves the review pages itself (the dashboard) gets
    # the internal server on loopback only, without PIN of its own, and no
    # browser is opened on this machine: the front-end proxies it to whoever
    # is using the dashboard, wherever that is.
    embedded = ui.embedded_review
    # Host must be resolved BEFORE testing port availability.
    host = '127.0.0.1' if embedded else resolve_web_ui_host(config)
    if embedded:
        # Never web_port nor the dashboard's own port (see _pick_loopback_port).
        port = _pick_loopback_port({config['web_port'], config.get('dashboard_port')})
    else:
        port = find_free_port(config['web_port'], host=host)
        if port != config['web_port']:
            ui.warning(f"Port {config['web_port']} is busy, using {port} instead.")
    exts = set(config['supported_extensions'])
    local_mode = config.get('local_mode', False)

    first_images = []
    for leaf in get_leaf_dirs(root_dir, local_mode):
        files = sorted([
            f for f in leaf.iterdir() 
            if f.is_file() and f.suffix.lower() in exts
        ], key=lambda x: x.name)

        if files:
            first_images.append(files[0])

    if not first_images:
        ui.info("Step 2: No images found for Web UI.")
        return "next"

    trash_dir = Path(config['trash_dir'])
    purged_count = purge_trash(trash_dir)
    if purged_count:
        ui.warning(f"Trash purged before Step 2: {purged_count} file(s) from the previous session permanently removed.")

    ui.step("Step 2: Starting Web Server")

    mask_popups = config.get('mask_security_popups', False)
    credit_hashes_path = Path(config['credit_hashes_path'])
    credit_hash_threshold = config['credit_hash_threshold']
    credit_banners_path = Path(config['credit_banners_path'])
    credit_banner_threshold = config['credit_banner_threshold']
    shortcuts = resolve_keyboard_shortcuts(config)
    mobile_mini_mode = bool(config.get('mobile_mini_mode', False))
    web_pin = None if embedded else resolve_web_ui_pin(config)
    preload_chapters_ahead, preload_workers = resolve_preload_settings(config)
    credit_banner_dedup_threshold = resolve_banner_dedup_threshold(config)
    server_thread, completion_event = start_web_ui(
        first_images, host, port, config['thumb_size'], exts, mask_popups,
        credit_hashes_path, credit_hash_threshold,
        credit_banners_path, credit_banner_threshold,
        shortcuts, trash_dir, mobile_mini_mode, web_pin,
        preload_chapters_ahead, preload_workers,
        credit_banner_dedup_threshold=credit_banner_dedup_threshold
    )
    
    if embedded:
        ui.step(f"Step 2: the review is open in the dashboard (internal port {port}).")
        ui.review_started(port, server_thread.server.app)
    else:
        url = f"http://127.0.0.1:{port}"
        webbrowser.open(url)
        ui.success(f"Web UI ready. Open {url} if your browser didn't launch.")
        if host == '0.0.0.0':
            ui.success(f"Also reachable on your network at: http://{get_local_ip()}:{port}")
            ui.warning("Waiting for validation from Web UI...")

    try:
        # Wake up regularly so that a cancellation also ends this wait.
        while not completion_event.wait(0.25):
            ui.check_cancelled()
    finally:
        if embedded:
            ui.review_finished()
        server_thread.shutdown()
        server_thread.join()
    
    ui.success("✓ Web UI manual sort completed.")
    return "next"

def step_3_regex_clean(config, ui):
    """Step 3: deletes files matching any pattern in delete_regex."""
    root_dir = Path(config['root_dir'])
    patterns = [re.compile(p) for p in config['delete_regex']]
    local_mode = config.get('local_mode', False)
    errors = []
    
    files = []
    for leaf in get_leaf_dirs(root_dir, local_mode):
        files.extend([f for f in leaf.iterdir() if f.is_file()])
        
    with ui.progress("Step 3: Regex file cleanup...", total=len(files)) as bar:
        for f in files:
            for pattern in patterns:
                if pattern.match(f.name):
                    try:
                        f.unlink()
                        logging.info(f"Regex deleted: {f}")
                    except Exception as e:
                        errors.append(str(f))
                        logging.error(f"Regex delete failed {f}: {e}")
                    break
            bar.advance()
            
    return handle_step_error(errors, "Step 3 (Regex Cleanup)", ui)

def step_4_delete_empty(config, ui):
    """Step 4: recursively removes empty directories under root_dir."""
    root_dir = str(Path(config['root_dir']).resolve())
    errors = []

    dirs_to_check = [
        d for d, _, _ in os.walk(root_dir, topdown=False)
        if d != root_dir
    ]

    with ui.progress("Step 4: Deleting empty folders...", total=len(dirs_to_check)) as bar:
        for dirpath in dirs_to_check:
            try:
                if not os.listdir(dirpath):
                    os.rmdir(dirpath)
            except Exception as e:
                errors.append(dirpath)
                logging.error(f"Could not remove empty dir {dirpath}: {e}")
            bar.advance()

    return handle_step_error(errors, "Step 4 (Empty Folder Deletion)", ui)

def step_5_rename_leaf(config, ui):
    """Step 5: renames Leaf folders using the first matching rule in rename_regex."""
    root_dir = Path(config['root_dir'])
    rename_rules = config['rename_regex']
    local_mode = config.get('local_mode', False)
    errors = []
    
    leafs = list(get_leaf_dirs(root_dir, local_mode))
    
    with ui.progress("Step 5: Renaming Leaf folders...", total=len(leafs)) as bar:
        for leaf in leafs:
            matched = False
            for rule in rename_rules:
                pattern = re.compile(rule['pattern'])
                if pattern.match(leaf.name):
                    new_name = pattern.sub(rule['replacement'], leaf.name)
                    new_path = leaf.parent / new_name
                    
                    if new_path != leaf:
                        new_path = resolve_conflict(new_path, is_file=False)
                        try:
                            leaf.rename(new_path)
                            logging.info(f"Renamed leaf: {leaf.name} -> {new_path.name}")
                        except Exception as e:
                            errors.append(str(leaf))
                            logging.error(f"Rename failed {leaf} -> {new_path}: {e}")
                    matched = True
                    break
            if not matched:
                ui.info(f"Info: No regex match for Leaf -> {leaf.parent.name}/{leaf.name}")
            bar.advance()
            
    return handle_step_error(errors, "Step 5 (Rename Leaf)", ui)

def step_5_1_clean_hash_suffix(config, ui):
    """Step 5.1: strips trailing hash suffixes (e.g. '_a1b2c3d4') from Leaf folder names."""
    root_dir = Path(config['root_dir'])
    local_mode = config.get('local_mode', False)
    errors = []
    
    pattern = re.compile(r'^(.+)_[A-Za-z0-9]+$')
    leafs = list(get_leaf_dirs(root_dir, local_mode))
    
    with ui.progress("Step 5.1: Cleaning hash suffixes from Leaf folders...", total=len(leafs)) as bar:
        for leaf in leafs:
            match = pattern.match(leaf.name)
            if match:
                # The first group contains the cleaned folder name.
                new_name = match.group(1).strip()
                new_path = leaf.parent / new_name
                
                if new_path != leaf:
                    # Native conflict resolution (handles duplicates ' (1)', ' (2)', etc.).
                    new_path = resolve_conflict(new_path, is_file=False)
                    try:
                        leaf.rename(new_path)
                        logging.info(f"Cleaned hash suffix: {leaf.name} -> {new_path.name}")
                    except Exception as e:
                        errors.append(str(leaf))
                        logging.error(f"Hash cleanup failed {leaf} -> {new_path}: {e}")
            bar.advance()
            
    return handle_step_error(errors, "Step 5.1 (Clean Hash Suffix)", ui)

def step_6_renumber_leaf(config, ui):
    """Step 6: renumbers purely-numeric filenames in each Leaf folder to close sequence gaps."""
    root_dir = Path(config['root_dir'])
    exts = set(config['supported_extensions'])
    local_mode = config.get('local_mode', False)
    errors = []

    leafs = list(get_leaf_dirs(root_dir, local_mode))
    numeric_pattern = re.compile(r'^(\d+)$')

    with ui.progress("Step 6: Renumbering Leaf folder files...", total=len(leafs)) as bar:
        for leaf in leafs:
            # Collect files whose stem is purely numeric (e.g. "002").
            numbered_files = []
            for f in leaf.iterdir():
                if f.is_file() and f.suffix.lower() in exts:
                    match = numeric_pattern.match(f.stem)
                    if match:
                        numbered_files.append((int(match.group(1)), f))

            if not numbered_files:
                bar.advance()
                continue

            # Sort by numeric value, ties broken by filename, to preserve reading order.
            numbered_files.sort(key=lambda item: (item[0], item[1].name))

            expected_sequence = list(range(1, len(numbered_files) + 1))
            current_sequence = [num for num, _ in numbered_files]

            if current_sequence == expected_sequence:
                # Already contiguous starting at 1: nothing to realign.
                bar.advance()
                continue

            # Preserve the widest zero-padding found among the folder's files.
            width = max(len(f.stem) for _, f in numbered_files)

            # Phase 1: move every file to a unique temp name to avoid collisions.
            temp_entries = []
            phase1_failed = False
            for num, f in numbered_files:
                temp_path = f.with_name(f"{f.stem}.__renumber_tmp__{f.suffix}")
                temp_path = resolve_conflict(temp_path, is_file=True)
                try:
                    f.rename(temp_path)
                    temp_entries.append(temp_path)
                except Exception as e:
                    errors.append(f"Renumber (temp phase) failed for {f}: {e}")
                    logging.error(f"Renumber temp phase failed for {f}: {e}")
                    phase1_failed = True

            if phase1_failed:
                bar.advance()
                continue

            # Phase 2: rename temp files to their final gap-free numbering.
            for idx, temp_path in enumerate(temp_entries, start=1):
                new_name = f"{str(idx).zfill(width)}{temp_path.suffix}"
                new_path = temp_path.parent / new_name
                if new_path.exists():
                    new_path = resolve_conflict(new_path, is_file=True)
                try:
                    temp_path.rename(new_path)
                    logging.info(f"Renumbered: {temp_path.name} -> {new_path.name} in {leaf}")
                except Exception as e:
                    errors.append(f"Renumber (final phase) failed for {temp_path}: {e}")
                    logging.error(f"Renumber final phase failed for {temp_path}: {e}")

            bar.advance()

    return handle_step_error(errors, "Step 6 (Renumber Leaf Files)", ui)

def step_7_compress(config, ui):
    """Step 7: compresses each Leaf folder into a .cbz archive, in parallel.

    7-Zip exit code 1 (non-fatal warning, typically a file briefly locked by
    an antivirus/indexer) is retried, and only tolerated when the archive is
    proven complete (same file count and total size as the source folder).
    The source folder is never removed unless that check passes.
    """
    root_dir = Path(config['root_dir'])
    local_mode = config.get('local_mode', False)
    errors = []

    leafs = list(get_leaf_dirs(root_dir, local_mode))
    use_zipfile_fallback = config.get('use_zipfile_fallback', False)
    executable = "7za" if shutil.which("7za") else "7z"

    max_attempts = 3
    retry_delay = 2  # seconds, lets a transient file lock go away

    def compress_with_zipfile(leaf, archive_path):
        """Fallback compressor using Python's built-in zipfile module."""
        with zipfile.ZipFile(archive_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for file in leaf.rglob('*'):
                if file.is_file():
                    zf.write(file, arcname=file.relative_to(leaf))

        with zipfile.ZipFile(archive_path, 'r') as zf:
            bad_file = zf.testzip()
            if bad_file is not None:
                raise RuntimeError(f"Corrupted entry in archive: {bad_file}")

    def run_7z(cmd):
        """Runs 7-Zip, returns (returncode, combined decoded output)."""
        res = subprocess.run(
            cmd, capture_output=True, stdin=subprocess.DEVNULL
        )
        output = (
            res.stdout.decode(errors='replace')
            + res.stderr.decode(errors='replace')
        ).strip()
        return res.returncode, output

    def compress_with_7z(leaf, archive_path):
        """Preferred compressor: 7-Zip, with retries and a completeness
        check so that a warning (exit code 1) never hides a missing file."""
        expected = _dir_stats(leaf)
        reason = "unknown"

        for attempt in range(1, max_attempts + 1):
            # Discard any partial archive left by the previous attempt.
            if archive_path.exists():
                archive_path.unlink()

            # Force 7z to 2 threads so one archive doesn't hog every core.
            cmd_add = [
                executable, "a", "-tzip", "-r", "-mmt=2",
                str(archive_path), str(leaf) + os.sep
            ]
            code, output = run_7z(cmd_add)

            if code in (0, 1):
                if code == 1:
                    logging.warning(
                        f"7z warning (exit 1) on {leaf}, attempt "
                        f"{attempt}/{max_attempts}: {output}"
                    )

                code_test, output_test = run_7z(
                    [executable, "t", str(archive_path)]
                )
                if code_test != 0:
                    reason = f"archive test failed: {output_test}"
                else:
                    actual = _archive_stats(archive_path)
                    if actual == expected:
                        return
                    reason = (
                        f"archive incomplete: expected {expected} "
                        f"(files, bytes), got {actual}"
                    )
            else:
                reason = f"7z exit code {code}: {output}"

            logging.warning(
                f"Compression attempt {attempt}/{max_attempts} failed "
                f"for {leaf}: {reason}"
            )
            if attempt < max_attempts:
                time.sleep(retry_delay)

        # Out of attempts: do not leave a doubtful archive lying around.
        if archive_path.exists():
            archive_path.unlink()
        raise RuntimeError(
            f"Compression failed after {max_attempts} attempts: {reason}"
        )

    def compress_single_leaf(leaf):
        """Compresses one Leaf folder and removes it on success."""
        archive_path = leaf.parent / f"{leaf.name}.cbz"
        archive_path = resolve_conflict(archive_path, is_file=True)

        try:
            if use_zipfile_fallback:
                compress_with_zipfile(leaf, archive_path)
            else:
                compress_with_7z(leaf, archive_path)

            shutil.rmtree(leaf)
            logging.info(f"Compressed and removed: {leaf}")
        except Exception as e:
            return f"Compression error on {leaf}: {e}"
        return None

    with ui.progress("Step 7: Compressing Leaf folders (Parallel)...", total=len(leafs)) as bar:
        # Limit concurrent threads to avoid overwhelming disk I/O.
        max_compress_threads = min(4, os.cpu_count() or 1)
        with ThreadPoolExecutor(max_workers=max_compress_threads) as executor:
            futures = [
                executor.submit(compress_single_leaf, leaf) for leaf in leafs
            ]

            try:
                for future in futures:
                    result = future.result()
                    if result:
                        errors.append(result)
                    bar.advance()
            except BaseException:
                # Cancellation (or Ctrl+C): the folders already being
                # compressed finish cleanly, the others are never started.
                for pending in futures:
                    pending.cancel()
                raise

    return handle_step_error(errors, "Step 7 (Compression)", ui)

def step_8_csv_rename(config, ui):
    """Step 8: batch-renames/merges Parent2 folders based on csv_1_path and csv_2_path mappings."""
    root_dir = Path(config['root_dir'])
    csv_1 = Path(config['csv_1_path'])
    csv_2 = Path(config['csv_2_path'])
    errors = []

    if config.get('local_mode', False):
        # Step 8 relies on the root_dir/Parent1/Parent2 hierarchy, which doesn't
        # exist in local mode (Leaf folders sit directly under root_dir).
        ui.info("Step 8: Skipped (incompatible with --local, no Parent1/Parent2 hierarchy).")
        return "next"

    # Step 8.1: Rename
    if csv_1.exists():
        # utf-8-sig strips a leading BOM (e.g. from Windows Notepad).
        with open(csv_1, 'r', encoding='utf-8-sig') as f:
            reader = csv.reader(f, delimiter=';')
            for row_num, row in enumerate(reader, start=1):
                if len(row) >= 3:
                    # Skip the header line if present (see exception.example.txt).
                    if row_num == 1 and [v.strip().lower() for v in row[:3]] == ['folder', 'name', 'rename']:
                        continue
                    p1, p2, new_p2 = row[0].strip(), row[1].strip(), row[2].strip()
                    src_dir = root_dir / p1 / p2
                    dest_dir = root_dir / p1 / new_p2
                    
                    if src_dir.exists():
                        merge_directories(src_dir, dest_dir, errors)
                    else:
                        logging.info(f"CSV rename (row {row_num}): source not found -> {src_dir}")

    # Step 8.2: Suffix
    if csv_2.exists():
        with open(csv_2, 'r', encoding='utf-8-sig') as f:
            reader = csv.reader(f, delimiter=';')
            for row_num, row in enumerate(reader, start=1):
                if len(row) >= 2:
                    # Skip the header line if present (see batchexception.example.txt).
                    if row_num == 1 and [v.strip().lower() for v in row[:2]] == ['folder name', 'added element']:
                        continue
                    p1, suffix = row[0].strip(), row[1].strip()
                    p1_dir = root_dir / p1
                    if p1_dir.exists():
                        for p2 in list(p1_dir.iterdir()):
                            if p2.is_dir():
                                dest_dir = p1_dir / f"{p2.name} {suffix}"
                                merge_directories(p2, dest_dir, errors)
                    else:
                        logging.info(f"CSV suffix (row {row_num}): Parent1 folder not found -> {p1_dir}")

    return handle_step_error(errors, "Step 8 (CSV Operations)", ui)

def step_9_final_move(config, ui):
    """Step 9: moves processed folders to dest_dir and cleans up empty source directories."""
    root_dir = Path(config['root_dir'])
    dest_dir = Path(config['dest_dir'])
    local_mode = config.get('local_mode', False)
    errors = []
    
    dest_dir.mkdir(parents=True, exist_ok=True)

    if local_mode:
        # Local layout: Leaf folders sit directly under root_dir, move them straight to dest_dir.
        items_to_move = list(get_leaf_dirs(root_dir, local_mode=True))
    else:
        items_to_move = list(get_parent2_dirs(root_dir))
    
    with ui.progress("Step 9: Moving and final cleanup...", total=len(items_to_move)) as bar:
        # Move Phase
        if local_mode:
            for leaf in items_to_move:
                target = dest_dir / leaf.name
                merge_directories(leaf, target, errors)
                bar.advance()
        else:
            for p1, p2 in items_to_move:
                target_p2 = dest_dir / p2.name
                merge_directories(p2, target_p2, errors)
                bar.advance()
            
    # Cleanup Phase (Delete empty folders in root)
    for dirpath, dirnames, filenames in os.walk(str(root_dir), topdown=False):
        if dirpath == str(root_dir):
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
                logging.info(f"Removed empty dir: {dirpath}")
        except Exception as e:
            logging.warning(f"Cleanup: could not remove {dirpath}: {e}")
            pass  # Silent ignore for cleanup
            
    return handle_step_error(errors, "Step 9 (Final Move)", ui)
