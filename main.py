"""
Copyscan-AllInOne - CLI entry point.

Loads and validates config.yaml, applies CLI overrides, resolves
project-relative paths, checks prerequisites (ImageMagick, 7-Zip), then
runs the workflow defined in workflow.py (Step 0 to Step 9).

All user interaction goes through a WorkflowUI (see ui.py); the CLI uses
ConsoleUI, which behaves like the historical console output.

With --serve the workflow is not run in this console: the web dashboard
(dashboard.py) is started instead and the workflow is launched, followed and
answered from a browser, possibly on another computer.
"""

import argparse
import copy
import yaml
import sys
import time
from pathlib import Path

from utils import setup_environment, console, resolve_project_path
from prerequisites import check_prerequisites
from ui import ConsoleUI, WorkflowAborted, WorkflowCancelled
import workflow

# Valid step tokens accepted by --skip-step and by config.yaml's local_steps
# (includes sub-step 5.1 and Step 0, which only applies in local mode).
VALID_STEP_TOKENS = ["0", "1", "2", "3", "4", "5", "5.1", "6", "7", "8", "9"]

# Resolved next to this script (not the launch cwd), same convention as
# hash_maintenance.py.
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.yaml"

# Required config.yaml keys and their expected Python type.
REQUIRED_CONFIG_KEYS = {
    "root_dir": str,
    "dest_dir": str,
    "csv_1_path": str,
    "csv_2_path": str,
    "log_path": str,
    "log_enabled": bool,
    "supported_extensions": list,
    "sleep_time": (int, float),
    "im_timeout": (int, float),
    "web_port": int,
    "thumb_size": str,
    "steps_active": dict,
    "mask_security_popups": bool,
    "delete_regex": list,
    "rename_regex": list,
    "credit_hashes_path": str,
    "credit_hash_threshold": int,
    "credit_banners_path": str,
    "credit_banner_threshold": int,
    "trash_dir": str,
}

# Keys expected to hold a numeric type: bool must be rejected explicitly
# here, since isinstance(True, int) is True in Python and would otherwise
# silently accept a stray "true"/"false" in config.yaml.
NUMERIC_KEYS = {"sleep_time", "im_timeout", "web_port", "credit_hash_threshold", "credit_banner_threshold"}


def load_config(config_path="config.yaml"):
    """Loads config.yaml and validates it. Exits the process on any read
    or validation failure."""
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        console.print(f"[bold red]Config file not found: {config_path}[/bold red]")
        console.print("[yellow]Copy 'config.example.yaml' to 'config.yaml' and adjust it to your setup.[/yellow]")
        sys.exit(1)
    except Exception as e:
        console.print(f"[bold red]Failed to load {config_path}: {e}[/bold red]")
        sys.exit(1)

    validate_config(config, config_path)
    return config


def validate_config(config, config_path):
    """Checks that config is a mapping, that every required key is present
    with the expected type, and that the optional local_steps list (when
    present) only holds valid step tokens. Exits the process on failure."""
    if not isinstance(config, dict):
        console.print(f"[bold red]Invalid config: {config_path} does not contain a valid YAML mapping.[/bold red]")
        sys.exit(1)

    missing = [key for key in REQUIRED_CONFIG_KEYS if key not in config]
    if missing:
        console.print(f"[bold red]Missing required key(s) in {config_path}: {', '.join(missing)}[/bold red]")
        console.print("[yellow]See 'config.example.yaml' for the full expected structure.[/yellow]")
        sys.exit(1)

    wrong_type = []
    for key, expected_type in REQUIRED_CONFIG_KEYS.items():
        value = config[key]
        if key in NUMERIC_KEYS and isinstance(value, bool):
            wrong_type.append(f"'{key}' (expected {expected_type}, got bool)")
        elif not isinstance(value, expected_type):
            wrong_type.append(f"'{key}' (expected {expected_type})")
    if wrong_type:
        console.print(f"[bold red]Invalid type for key(s) in {config_path}: {', '.join(wrong_type)}[/bold red]")
        sys.exit(1)

    validate_local_steps(config, config_path)


def validate_local_steps(config, config_path):
    """Optional `local_steps` key: when present it must be a list of valid
    step tokens. YAML turns an unquoted 5.1 into a number, which is fine
    here since every token is compared as a string."""
    local_steps = config.get('local_steps')
    if local_steps is None:
        return

    if not isinstance(local_steps, list) or any(isinstance(t, bool) for t in local_steps):
        console.print(f"[bold red]Invalid 'local_steps' in {config_path}: expected a list of step numbers.[/bold red]")
        sys.exit(1)

    invalid = [str(t) for t in local_steps if str(t) not in VALID_STEP_TOKENS]
    if invalid:
        console.print(f"[bold red]Invalid 'local_steps' value(s) in {config_path}: {', '.join(invalid)}[/bold red]")
        console.print(f"[yellow]Valid values are: {', '.join(VALID_STEP_TOKENS)}[/yellow]")
        sys.exit(1)


def build_arg_parser():
    """Builds the CLI argument parser (--config, --root-dir, --dest-dir,
    --log-path, --local, --skip-step, --serve and its companions)."""
    parser = argparse.ArgumentParser(description="Image Processing Workflow CLI")
    parser.add_argument(
        "--config", type=str, default=str(DEFAULT_CONFIG_PATH),
        help=f"Path to config.yaml to use (default: {DEFAULT_CONFIG_PATH})"
    )
    parser.add_argument("--root-dir", type=str, help="Override root_dir")
    parser.add_argument("--dest-dir", type=str, help="Override dest_dir")
    parser.add_argument("--log-path", type=str, help="Override log_path (log file destination)")
    parser.add_argument(
        "--local",
        action="store_true",
        help="Leaf folders sit directly under root_dir instead of the standard "
             "root_dir/Parent1/Parent2/Leaf structure. If config.yaml defines "
             "'local_steps', only those steps run (instead of steps_active)."
    )
    parser.add_argument(
        "--skip-step",
        type=str,
        nargs='+',
        help="Steps to skip, e.g. '2 5.1 6' (valid values: 0, 1, 2, 3, 4, 5, 5.1, 6, 7, 8, 9)",
        default=[]
    )
    parser.add_argument(
        "--serve", "--server", dest="serve", action="store_true",
        help="Start the web dashboard instead of running the workflow in this console. "
             "--root-dir, --dest-dir, --local and --skip-step then set the defaults of its form."
    )
    parser.add_argument("--port", type=int, help="With --serve: preferred port (default: web_port; next free one if busy)")
    parser.add_argument("--no-browser", action="store_true", help="With --serve: don't open a browser tab on this machine")
    parser.add_argument(
        "--network", action="store_true",
        help="With --serve: reachable from other computers (binds 0.0.0.0, needs web_ui_pin), "
             "overriding web_ui_network_access"
    )
    return parser


def step_key_for(token):
    """'5.1' -> 'step_5_1', '2' -> 'step_2' (the keys of steps_active)."""
    return f"step_{token.replace('.', '_')}"


def apply_local_profile(config):
    """Replaces steps_active with the local-mode profile when config.yaml
    defines `local_steps`: listed steps are enabled, every other step is
    disabled. Without `local_steps`, steps_active is left untouched (the
    historical behaviour of --local)."""
    local_steps = config.get('local_steps')
    if local_steps is None:
        return config

    enabled = {str(token) for token in local_steps}
    config['steps_active'] = {
        step_key_for(token): token in enabled for token in VALID_STEP_TOKENS
    }
    return config


def apply_cli_args(config, args):
    """Overlays CLI arguments onto the loaded config (root/dest/log path
    overrides, --local flag and its step profile, --skip-step disabling)."""
    if args.root_dir: config['root_dir'] = args.root_dir
    if args.dest_dir: config['dest_dir'] = args.dest_dir
    if args.log_path: config['log_path'] = args.log_path
    if args.local:
        config['local_mode'] = True
        config = apply_local_profile(config)

    for step in args.skip_step:
        # step_5_1 may be absent from steps_active if undefined in
        # config.yaml: added here so --skip-step 5.1 is always honored.
        config['steps_active'][step_key_for(step)] = False

    return config


def apply_run_options(config, root_dir=None, dest_dir=None, local=False, steps=None):
    """Applies the options of a run launched from a graphical front-end.

    Same effect as the CLI flags, except that `steps` (the exact list of
    step tokens to run, as ticked in the front-end) overrides everything.
    With local=True and no `steps`, the config.yaml local profile applies,
    exactly like --local. Raises ValueError on an unknown step token.
    """
    if root_dir: config['root_dir'] = root_dir
    if dest_dir: config['dest_dir'] = dest_dir
    if local:
        config['local_mode'] = True

    if steps is not None:
        tokens = [str(token) for token in steps]
        invalid = [token for token in tokens if token not in VALID_STEP_TOKENS]
        if invalid:
            raise ValueError(f"Invalid step(s): {', '.join(invalid)}")
        config['steps_active'] = {
            step_key_for(token): token in tokens for token in VALID_STEP_TOKENS
        }
    elif local:
        apply_local_profile(config)

    return config


# Config keys resolved relative to SCRIPT_DIR when given as relative paths
# (unlike root_dir/dest_dir, which point to arbitrary scan folders).
PROJECT_PATH_KEYS = [
    "csv_1_path", "csv_2_path", "log_path",
    "credit_hashes_path", "credit_banners_path", "trash_dir",
]


def resolve_project_paths(config):
    """Resolves every path in PROJECT_PATH_KEYS against SCRIPT_DIR, so
    relative values in config.yaml work regardless of the launch cwd."""
    for key in PROJECT_PATH_KEYS:
        config[key] = resolve_project_path(config[key], SCRIPT_DIR)
    return config


# Step functions in execution order. This dict is the single source of
# truth for both step order and dispatch -- execute_workflow() iterates
# its keys directly instead of keeping a separate ordered list in sync.
STEPS_MAP = {
    'step_0': workflow.step_0_extract,
    'step_1': workflow.step_1_integrity,
    'step_2': workflow.step_2_web_ui,
    'step_3': workflow.step_3_regex_clean,
    'step_4': workflow.step_4_delete_empty,
    'step_5': workflow.step_5_rename_leaf,
    'step_5_1': workflow.step_5_1_clean_hash_suffix,
    'step_6': workflow.step_6_renumber_leaf,
    'step_7': workflow.step_7_compress,
    'step_8': workflow.step_8_csv_rename,
    'step_9': workflow.step_9_final_move,
}


def execute_workflow(config, ui):
    """Runs every step in STEPS_MAP in order, skipping disabled ones and
    pausing between steps (except after Step 2, the Web UI).

    Raises WorkflowAborted when a step asks to quit."""
    ui.title("=== Starting Image Processing Workflow ===")

    for step_key, step_func in STEPS_MAP.items():
        ui.check_cancelled()

        # step_5_1 defaults to step_5's activation status when not
        # explicitly set in config.yaml.
        is_active = config['steps_active'].get(
            step_key,
            config['steps_active'].get('step_5', True) if step_key == 'step_5_1' else False
        )

        if not is_active:
            ui.warning(f"Skipping {step_key.replace('_', ' ').title()} (Disabled)")
            ui.step_status(step_key, "skipped")
            continue

        ui.step_status(step_key, "running")
        try:
            status = step_func(config, ui)
        except WorkflowCancelled:
            ui.step_status(step_key, "cancelled")
            raise
        except BaseException:
            ui.step_status(step_key, "error")
            raise

        if status == "quit":
            ui.step_status(step_key, "error")
            raise WorkflowAborted("Workflow aborted by user.", exit_code=0)
        ui.step_status(step_key, "done")

        if step_key != 'step_2':
            sleep_t = config['sleep_time']
            ui.dim(f"Pausing for {sleep_t} seconds...")
            time.sleep(sleep_t)


def run_workflow(config, ui):
    """Checks the prerequisites, then runs every enabled step. Shared by
    the CLI (main) and by graphical runs (make_runner). Raises
    WorkflowAborted when the run is stopped."""
    check_prerequisites(config, ui)
    execute_workflow(config, ui)


def make_runner(base_config):
    """Returns the callable a RunController uses to execute one run.

    Every run works on its own deep copy of base_config, so a run's
    changes (options, a skipped Step 1, the zipfile fallback...) never leak
    into the next one. Note that setup_environment() (logging, Windows
    console encoding) is deliberately NOT called here: do it once when the
    server starts.
    """
    def runner(ui, options):
        config = copy.deepcopy(base_config)
        apply_run_options(config, **options)
        resolve_project_paths(config)
        run_workflow(config, ui)

    return runner


def main():
    parser = build_arg_parser()
    args = parser.parse_args()

    if not args.serve and (args.port or args.no_browser or args.network):
        parser.error("--port, --no-browser and --network can only be used with --serve.")

    invalid = [s for s in args.skip_step if s not in VALID_STEP_TOKENS]
    if invalid:
        console.print(f"[bold red]Invalid --skip-step value(s): {', '.join(invalid)}[/bold red]")
        console.print(f"[yellow]Valid values are: {', '.join(VALID_STEP_TOKENS)}[/yellow]")
        sys.exit(1)

    config = load_config(args.config)
    config = apply_cli_args(config, args)
    config = resolve_project_paths(config)

    if args.serve:
        # Imported here only: Flask and the dashboard are not needed by the console workflow.
        import dashboard
        dashboard.run_server(config, port=args.port, open_browser=not args.no_browser,
                             network=args.network)
        return

    ui = ConsoleUI()
    try:
        setup_environment(config['log_path'], config['log_enabled'])
        run_workflow(config, ui)
    except WorkflowAborted as aborted:
        if aborted.message:
            ui.error(aborted.message)
        sys.exit(aborted.exit_code)

    ui.title("\n===================================================")
    ui.success("✓ The workflow has been completed successfully!")
    ui.acknowledge("Press ENTER to close this window...")


if __name__ == "__main__":
    main()
