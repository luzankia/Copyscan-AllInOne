"""
Copyscan-AllInOne - prerequisite checks.

Verifies that the external tools needed by the enabled steps are available
(ImageMagick for Step 1, 7-Zip for Step 7) and, when one is missing, asks
the user -- through the WorkflowUI -- whether to skip/fall back or abort.
"""

import shutil

from ui import WorkflowAborted, WorkflowUI


def _abort_missing(ui: WorkflowUI, tool_label: str, install_name: str) -> None:
    """Reports a missing tool, waits for acknowledgement, then aborts the
    workflow with exit code 1."""
    ui.error("Critical Error: Missing Prerequisites")
    ui.detail(f"- {tool_label}")
    ui.warning(f"\nPlease install {install_name} and ensure it is added to your system PATH.")
    ui.acknowledge("Press Enter to exit...")
    raise WorkflowAborted(exit_code=1)


def check_prerequisites(config: dict, ui: WorkflowUI) -> None:
    """Checks ImageMagick (only if Step 1 is active) and 7-Zip (only if
    Step 7 is active), prompting to skip/fall back or abort when missing.

    May update config in place: steps_active['step_1'] is turned off when
    the user chooses to skip it, and 'use_zipfile_fallback' is set for
    Step 7. Raises WorkflowAborted if the user chooses to abort.
    """
    steps_active = config.get('steps_active', {})

    # ImageMagick is only required when Step 1 (Integrity Check) is active.
    if steps_active.get('step_1', True) and not shutil.which('magick'):
        ui.error("ImageMagick (magick) is required for Step 1 (Integrity Check) but was not found.")
        action = ui.ask_action("ImageMagick", [
            ("Skip Step 1 and continue", "skip"),
            ("Abort", "abort"),
        ])
        if action == "skip":
            steps_active['step_1'] = False
            config['steps_active'] = steps_active
            ui.warning("Step 1 will be skipped for this run.")
        else:
            _abort_missing(ui, "ImageMagick v7+ (magick)", "ImageMagick")

    # 7-Zip stays the preferred compressor; zipfile is only a fallback.
    # Nothing to check when Step 7 (Compression) won't run.
    if not steps_active.get('step_7', False):
        return

    if shutil.which('7z') or shutil.which('7za'):
        config['use_zipfile_fallback'] = False
        return

    ui.error("7-Zip (7z/7za) was not found.")
    ui.warning(
        "7-Zip remains the preferred compressor, but Python's built-in zipfile "
        "module can be used as a fallback for Step 7."
    )
    action = ui.ask_action("7-Zip", [
        ("Use the zipfile fallback", "fallback"),
        ("Abort", "abort"),
    ])
    if action == "fallback":
        config['use_zipfile_fallback'] = True
        ui.warning("Step 7 will use Python's zipfile module instead of 7-Zip.")
    else:
        _abort_missing(ui, "7-Zip (7z)", "7-Zip")
