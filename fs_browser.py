"""
Copyscan-AllInOne - server-side folder browser for the dashboard.

Lets the Run page pick root_dir / dest_dir on the machine that runs the
workflow, from a browser that may be on another computer. It lists
directories only, never files.

Confinement (config.yaml, optional):

    web_ui_browse_roots: ["D:\\\\Downloads", "E:\\\\Library"]

With it, browsing is limited to those folders (and what they contain) and
the dashboard also refuses to start a run whose root_dir / dest_dir lies
outside them. Without it, every drive (or "/") can be browsed and a run may
target any folder, which is only reasonable on a network you trust.

Confinement compares fully resolved paths (symlinks, "..", mapped drives),
so a symlink inside an allowed folder cannot lead out of it. The paths shown
to the user are NOT resolved: a mapped drive stays "Z:\\..." instead of
turning into its UNC form.
"""

import os
import re
import string
from pathlib import Path
from typing import List, Optional, Sequence

# Most sub-folders returned for one folder (the rest is reported as truncated).
MAX_ENTRIES = 1000


class BrowseError(Exception):
    """A refused or failed browse request, with the HTTP status to answer."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message = message
        self.status = status


def _natural_key(name: str):
    """'Ch.2' < 'Ch.10' (case-insensitive natural ordering)."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r'(\d+)', name)]


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def system_roots() -> List[str]:
    """Drive letters on Windows (read from the OS drive bitmask, so no drive
    is touched: no "insert a disk" prompts), "/" elsewhere."""
    if os.name != 'nt':
        return ["/"]
    import ctypes
    mask = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
    return [f"{letter}:\\" for index, letter in enumerate(string.ascii_uppercase) if mask & (1 << index)]


class BrowseRoots:
    """The locations the folder browser may show and a run may use."""

    def __init__(self, configured: Optional[Sequence[str]] = None):
        """`configured` is config.yaml's web_ui_browse_roots (None or empty =
        unrestricted). Raises ValueError when it is malformed."""
        self._labels: List[str] = []
        self._resolved: List[Path] = []
        if configured is None:
            return
        if not isinstance(configured, list) or not all(isinstance(v, str) and v.strip() for v in configured):
            raise ValueError("'web_ui_browse_roots' must be a list of folder paths.")
        for value in configured:
            path = Path(value.strip())
            if not path.is_absolute():
                raise ValueError(f"'web_ui_browse_roots': not an absolute path: {value}")
            self._labels.append(os.path.normpath(value.strip()))
            self._resolved.append(path.resolve())

    @property
    def restricted(self) -> bool:
        return bool(self._resolved)

    @property
    def labels(self) -> List[str]:
        return list(self._labels)

    def allows(self, path_str: str) -> bool:
        """True when path_str may be browsed / used. Works for folders that
        do not exist yet (a destination created later by Step 9)."""
        if not self.restricted:
            return True
        try:
            resolved = Path(path_str).resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return any(_is_within(resolved, root) for root in self._resolved)

    def roots_listing(self) -> dict:
        """The starting point: the allowed folders, or every drive."""
        if self.restricted:
            entries = [{"name": label, "path": label}
                       for label, resolved in zip(self._labels, self._resolved) if resolved.is_dir()]
        else:
            entries = [{"name": root, "path": root} for root in system_roots()]
        return {"path": None, "parent": None, "entries": entries,
                "truncated": False, "restricted": self.restricted}

    def browse(self, path_str: str) -> dict:
        """Lists the sub-folders of path_str ("" = the starting point).
        Raises BrowseError (400 invalid, 403 refused, 404 missing)."""
        if not path_str:
            return self.roots_listing()
        if '\0' in path_str:
            raise BrowseError("Invalid path.", 400)
        if not Path(path_str).is_absolute():
            raise BrowseError("The path must be absolute.", 400)
        if not self.allows(path_str):
            raise BrowseError("This folder is outside the allowed locations.", 403)

        shown = Path(os.path.normpath(path_str))
        names: List[str] = []
        try:
            if not shown.is_dir():
                raise BrowseError("Not an existing folder.", 404)
            with os.scandir(shown) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir():
                            names.append(entry.name)
                    except OSError:
                        continue          # unreadable entry: just not listed
        except PermissionError:
            raise BrowseError("Permission denied.", 403)
        except BrowseError:
            raise
        except OSError as error:
            raise BrowseError(f"Cannot read this folder: {error.strerror or error}", 404)

        names.sort(key=_natural_key)
        truncated = len(names) > MAX_ENTRIES

        parent: Optional[str] = None
        if shown.parent != shown and self.allows(str(shown.parent)):
            parent = str(shown.parent)

        return {
            "path": str(shown),
            "parent": parent,
            "entries": [{"name": name, "path": str(shown / name)} for name in names[:MAX_ENTRIES]],
            "truncated": truncated,
            "restricted": self.restricted,
        }
