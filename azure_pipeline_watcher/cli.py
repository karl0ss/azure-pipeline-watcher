"""
Azure Pipeline Watcher - Monitor Azure DevOps pipelines.

This module provides the CLI interface for the pipeline watcher.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from azure.identity import DefaultAzureCredential
from dateutil.parser import isoparse

from . import __version__

AZURE_DEVOPS_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
REQUEST_TIMEOUT = (10, 60)
PAGE_SIZE = 100
MAX_BUILDS = 500
HISTORY_MAX_AGE = timedelta(hours=24)
HISTORY_MAX_ENTRIES = 100

FINISHED_STATES = {"completed"}
FINISHED_STATUSES = {"completed", "cancelled"}


class AuthError(Exception):
    """Raised when the API rejects the access token (401/403)."""


def get_config_dir() -> str:
    """
    Get the user's config directory.

    Returns:
        The path to the configuration directory, which is platform-specific:
        - Windows: %LOCALAPPDATA%\azure-pipeline-watcher
        - Linux/macOS: ~/.config/azure-pipeline-watcher
    """
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        return os.path.join(home, "AppData", "Local", "azure-pipeline-watcher")
    else:
        return os.path.join(home, ".config", "azure-pipeline-watcher")


def get_config_path() -> str:
    """
    Get the path to the configuration file.

    Returns:
        The full path to config.json in the user's config directory.
    """
    return os.path.join(get_config_dir(), "config.json")


def load_config() -> Dict[str, Any]:
    """
    Load configuration from JSON file.

    Returns:
        The configuration dictionary loaded from config.json.

    Raises:
        SystemExit: If the config file is not found or contains invalid JSON.
    """
    config_path = get_config_path()
    try:
        with open(config_path, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"Error: Configuration file '{config_path}' not found.")
        print("Please run 'pipeline-watcher init' to create a config file first.")
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"Error: Invalid JSON in configuration file: {e}")
        sys.exit(1)


def save_config(config: Dict[str, Any]) -> None:
    """
    Save configuration to JSON file.

    Args:
        config: The configuration dictionary to save.

    Prints:
        A confirmation message with the path where configuration was saved.
    """
    config_dir = get_config_dir()
    os.makedirs(config_dir, exist_ok=True)
    config_path = get_config_path()
    with open(config_path, "w") as f:
        json.dump(config, f, indent=4)
    print(f"Configuration saved to {config_path}")


def init_config(organization: Optional[str] = None, project: Optional[str] = None) -> None:
    """
    Initialize configuration file interactively or with provided values.

    Args:
        organization: Azure DevOps organization name. If not provided,
            the user will be prompted to enter it interactively.
        project: Azure DevOps project name. If not provided,
            the user will be prompted to enter it interactively.

    The configuration is saved to config.json with the following structure:
    {
        "azure_devops": {
            "organization": str,
            "project": str
        },
        "polling_interval_minutes": int (default: 10)
    }
    """
    config_dir = get_config_dir()
    os.makedirs(config_dir, exist_ok=True)

    if organization is None:
        organization = input("Enter your Azure DevOps organization name: ").strip()
    if project is None:
        project = input("Enter your Azure DevOps project name: ").strip()

    config = {
        "azure_devops": {
            "organization": organization,
            "project": project,
        },
        "polling_interval_minutes": 10
    }

    save_config(config)


def play_notification() -> None:
    """
    Play a notification sound based on the current platform.

    Platform-specific behavior:
        - Windows: Uses winsound.Beep() to play a 800 Hz beep for 300ms
        - macOS: Uses afplay to play the Glass.aiff system sound
        - Linux: Tries paplay/aplay with common notification sound paths,
            falls back to printing a bell character
    """
    try:
        if sys.platform == 'win32':
            import winsound
            winsound.Beep(800, 300)
        elif sys.platform == 'darwin':
            subprocess.run(
                ["afplay", "/System/Library/Sounds/Glass.aiff"],
                capture_output=True,
                check=False
            )
        else:
            sound_files = [
                "/usr/share/sounds/notifications/basso.ogg",
                "/usr/share/sounds/gnome-default-alert.ogg",
                "/usr/share/sounds/popcorn.wav",
            ]
            for sound_file in sound_files:
                if os.path.exists(sound_file):
                    try:
                        subprocess.run(
                            ["paplay", sound_file],
                            capture_output=True,
                            check=False
                        )
                        return
                    except FileNotFoundError:
                        try:
                            subprocess.run(
                                ["aplay", sound_file],
                                capture_output=True,
                                check=False
                            )
                            return
                        except FileNotFoundError:
                            continue
            print('\a', end='')
    except Exception:
        pass


def get_access_token(credential: Optional[Any] = None, max_retries: int = 3) -> Tuple[str, Any]:
    """
    Get an access token for Azure DevOps, with retries.

    Uses DefaultAzureCredential, which supports multiple authentication methods:
    - Azure CLI login (az login)
    - Managed Identity
    - Service Principal with client secret/cert
    - Environment variables

    The credential caches tokens internally and refreshes them close to
    expiry, so this only needs to be called once at startup and again when
    the API rejects the token.

    Args:
        credential: Optional existing credential. If None, creates a new one.
        max_retries: Maximum number of retry attempts (default: 3).

    Returns:
        A tuple of (access_token_string, credential_instance).
        The credential instance may be newly created if the original failed.

    Raises:
        SystemExit: If no valid credentials are available after all retries.
    """
    for attempt in range(max_retries):
        try:
            if credential is None:
                credential = DefaultAzureCredential()
            token = credential.get_token(f"{AZURE_DEVOPS_RESOURCE}/.default")
            return token.token, credential
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"Warning: Failed to get access token (attempt {attempt + 1}/{max_retries}). Creating fresh credential...")
                print(f"Details: {e}")
                time.sleep(1)
                credential = DefaultAzureCredential()
            else:
                print(f"Error: Failed to get Azure access token after {max_retries} attempts.")
                print("Please run 'az login' to authenticate with Azure.")
                print(f"Details: {e}")
                sys.exit(1)


def get_current_user_info() -> Tuple[str, str, str]:
    """
    Get identity details of the currently logged-in Azure user.

    Tries 'az ad signed-in-user show' first (gives display name and object
    id, which allow exact matching against build requestedFor entries), and
    falls back to 'az account show' (email only).

    Returns:
        A tuple of (email, display_name, object_id). display_name and
        object_id are empty strings when unavailable.

    Raises:
        SystemExit: If the Azure CLI commands fail (e.g., not logged in).
    """
    use_shell = sys.platform == 'win32'
    try:
        result = subprocess.run(
            ["az", "ad", "signed-in-user", "show", "--out", "json"],
            capture_output=True,
            text=True,
            check=True,
            shell=use_shell
        )
        account_info = json.loads(result.stdout)
        email = account_info.get("userPrincipalName") or account_info.get("mail") or "unknown"
        display_name = account_info.get("displayName", "")
        object_id = account_info.get("id", "")
        return (email, display_name, object_id)
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        try:
            result = subprocess.run(
                ["az", "account", "show", "--out", "json"],
                capture_output=True,
                text=True,
                check=True,
                shell=use_shell
            )
            account_info = json.loads(result.stdout)
            email = account_info.get("user", {}).get("name", "unknown")
            return (email, "", "")
        except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
            print("Error: Failed to get Azure account information.")
            stderr = getattr(e, "stderr", None)
            if stderr:
                print(f"Details: {stderr}")
            sys.exit(1)


def parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    """
    Parse an ISO format datetime string, returning None on missing or
    malformed input so a single bad timestamp cannot break a whole fetch.

    Args:
        value: The ISO format datetime string to parse.

    Returns:
        A datetime object if parsing succeeds, None otherwise.
    """
    if not value:
        return None
    try:
        return isoparse(value)
    except (ValueError, TypeError):
        return None


def ensure_utc(dt: datetime) -> datetime:
    """Treat naive datetimes from the API as UTC so comparisons are safe."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def fetch_builds(
    org_name: str,
    project: str,
    access_token: str,
    status_filter: Optional[str] = None,
    min_time: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Fetch builds for a project, paginating until exhausted or capped.

    The unfiltered builds list is not reliable for finding recent or running
    builds (recently started builds can be missing from it), so callers
    should use server-side filters: status_filter for running/queued builds,
    min_time (finish-time bound) for finished builds.

    Args:
        org_name: Azure DevOps organization name.
        project: Project name within the organization.
        access_token: Azure DevOps access token for authentication.
        status_filter: Optional server-side status filter, e.g. "inProgress"
            or "notStarted".
        min_time: Optional server-side finish-time lower bound.

    Returns:
        A list of build dictionaries (up to MAX_BUILDS).

    Raises:
        AuthError: If the API returns 401/403, signalling a token refresh.
        RuntimeError: On other HTTP or connection failures.
    """
    project_name_encoded = urllib.parse.quote(project)
    query = ["api-version=7.1", f"$top={PAGE_SIZE}", "$expand=definition"]
    if status_filter:
        query.append(f"statusFilter={status_filter}")
    if min_time is not None:
        query.append("minTime=" + min_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    base_url = (
        f"https://dev.azure.com/{org_name}/{project_name_encoded}/_apis/build/builds?"
        + "&".join(query)
    )
    headers = {"Authorization": f"Bearer {access_token}"}

    builds: List[Dict[str, Any]] = []
    url: Optional[str] = base_url
    while url:
        try:
            response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as e:
            raise RuntimeError(f"Failed to fetch builds: {e}")

        if response.status_code in (401, 403):
            raise AuthError(f"API returned {response.status_code}; access token may be stale.")
        if response.status_code != 200:
            raise RuntimeError(f"Failed to get builds. Status: {response.status_code}. Response: {response.text}")

        builds_data = response.json()
        builds.extend(builds_data.get('value', []))

        continuation = response.headers.get('x-ms-continuationtoken')
        if not continuation or len(builds) >= MAX_BUILDS:
            break
        url = f"{base_url}&continuationToken={urllib.parse.quote(str(continuation))}"

    return builds


def requested_by_user(build: Dict[str, Any], user: Tuple[str, str, str]) -> bool:
    """
    Check whether a build was requested by the given user, using exact
    matches on unique name (email), object id, or display name.
    """
    email, display_name, object_id = user
    requested_for = build.get('requestedFor') or {}
    if email and (requested_for.get('uniqueName') or '').lower() == email.lower():
        return True
    if object_id and requested_for.get('id') == object_id:
        return True
    if display_name and (requested_for.get('displayName') or '') == display_name:
        return True
    return False


def is_finished_build(build: Dict[str, Any]) -> bool:
    state = build.get('state', '')
    status = build.get('status', '')
    return state in FINISHED_STATES or status in FINISHED_STATUSES


def trim_finished_history(history: Dict[Any, Dict[str, Any]]) -> Dict[Any, Dict[str, Any]]:
    """
    Keep finished-pipeline history bounded: drop entries older than
    HISTORY_MAX_AGE and cap the list at HISTORY_MAX_ENTRIES most recent.
    """
    cutoff = datetime.now(timezone.utc) - HISTORY_MAX_AGE
    kept: List[Tuple[datetime, Dict[str, Any]]] = []
    for pipeline in history.values():
        finish_time = parse_iso_datetime(pipeline.get('finishTime'))
        if finish_time is not None:
            finish_time = ensure_utc(finish_time)
            if finish_time < cutoff:
                continue
        else:
            finish_time = datetime.min.replace(tzinfo=timezone.utc)
        kept.append((finish_time, pipeline))

    kept.sort(key=lambda item: item[0])
    trimmed: Dict[Any, Dict[str, Any]] = {}
    for _, pipeline in kept[-HISTORY_MAX_ENTRIES:]:
        trimmed[pipeline.get('id')] = pipeline
    return trimmed


def format_pipeline_info(run: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extract and format key information from a pipeline/build run.

    Args:
        run: A pipeline/build run dictionary from the Azure DevOps API.

    Returns:
        A formatted dictionary containing extracted information including:
        - id: Pipeline ID
        - name: Pipeline name
        - status: Pipeline status (mapped to user-friendly values)
        - queue_time, start_time, finish_time: Parsed datetime objects
        - url, build_url: URLs for the pipeline
        - requested_for: Display name of the user who requested the build
        - duration: String representation of the build duration
        - finish_time_str: Formatted finish time string
    """
    raw_result = run.get('result', '')
    raw_status = run.get('status', 'N/A')
    friendly_status = raw_result if raw_result else raw_status

    result = {
        "id": run.get('id', 'N/A'),
        "name": run.get('name', 'N/A'),
        "status": friendly_status,
        "queue_time": None,
        "start_time": None,
        "finish_time": None,
        "url": run.get('url', ''),
        "requested_for": "",
        "build_url": "",
        "finish_time_str": ""
    }

    requested_for = run.get('requestedFor') or {}
    if requested_for:
        result["requested_for"] = requested_for.get('displayName', '')

    result["queue_time"] = parse_iso_datetime(run.get('queueTime'))
    result["start_time"] = parse_iso_datetime(run.get('startTime'))
    result["finish_time"] = parse_iso_datetime(run.get('finishTime'))

    definition = run.get('definition') or {}
    if isinstance(definition, dict):
        result["name"] = definition.get('name', run.get('name', 'N/A'))

    if result["url"]:
        match = re.search(r"(.+?)/_apis/build/builds/(\d+)", result["url"], re.IGNORECASE)
        if match:
            result["build_url"] = f"{match.group(1)}/_build/results?buildId={match.group(2)}"

    if result["start_time"] and result["finish_time"]:
        duration = result["finish_time"] - result["start_time"]
        result["duration"] = str(duration).split('.')[0]
        result["finish_time_str"] = result["finish_time"].strftime('%H:%M:%S')
    elif result["start_time"]:
        local_time = result["start_time"].astimezone()
        now = datetime.now(timezone.utc).astimezone()
        duration = now - local_time
        result["duration"] = str(duration).split('.')[0]
    else:
        result["duration"] = "N/A"

    return result


OSC8_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;]*[A-Za-z]")


def visible_width(text: str) -> int:
    """Length of text as rendered by the terminal, ignoring escape sequences."""
    return len(OSC8_RE.sub("", text))


def render_table(headers: List[str], rows: List[List[str]]) -> str:
    """
    Render a pipe-style table, padding cells by visible width so cells
    containing OSC 8 hyperlinks stay aligned.
    """
    widths = [
        max(visible_width(h), *(visible_width(row[i]) for row in rows))
        for i, h in enumerate(headers)
    ]

    def format_row(cells: List[str]) -> str:
        return "| " + " | ".join(
            cell + " " * (width - visible_width(cell))
            for cell, width in zip(cells, widths)
        ) + " |"

    separator = "|" + "|".join("-" * (width + 2) for width in widths) + "|"
    return "\n".join([format_row(headers), separator] + [format_row(row) for row in rows])


def terminal_supports_hyperlinks() -> bool:
    """
    Detect whether the terminal renders OSC 8 hyperlinks.

    On Windows, legacy cmd.exe/conhost does not support them; Windows
    Terminal sets WT_SESSION and the VS Code terminal sets
    TERM_PROGRAM=vscode. Other platforms are assumed to use a modern
    terminal.
    """
    if sys.platform == "win32":
        return bool(os.environ.get("WT_SESSION")) or os.environ.get("TERM_PROGRAM") == "vscode"
    return True


def display_pipelines_tabular(pipelines: List[Dict[str, Any]], title: str = "Running", print_header: bool = True, polling_interval_minutes: int = 10) -> None:
    """
    Display pipelines in a tabular format.

    Args:
        pipelines: A list of pipeline dictionaries to display.
        title: The title to display above the table (default: "Running").
        print_header: Whether to print the next poll timestamp header (default: True).
        polling_interval_minutes: The polling interval for calculating next poll time (default: 10).

    Note:
        When title is "Finished", the table includes a "Finish Time" column.
        Otherwise, it shows a simplified table with just ID, Name, Status, and Duration.
        Build IDs are clickable hyperlinks in terminals that support them; where
        they are not (e.g. legacy cmd.exe), plain URLs are printed below the table.
    """
    if print_header:
        now = datetime.now(timezone.utc).astimezone()
        next_poll = now + timedelta(minutes=polling_interval_minutes)
        print(f"Next poll: {next_poll.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"--- {title} Pipelines ---")

    if not pipelines:
        print(f"No {title.lower()} pipelines found.\n")
        return

    supports_links = terminal_supports_hyperlinks()
    show_finish_time = title == "Finished"
    headers = ["#", "ID", "Name", "Status"]
    if show_finish_time:
        headers.append("Finish Time")
    headers.append("Duration")

    data = []
    links: List[Tuple[str, str]] = []
    for i, run in enumerate(pipelines, 1):
        info = format_pipeline_info(run)
        build_id = str(info["id"])
        if supports_links and info["build_url"]:
            id_cell = f"\033]8;;{info['build_url']}\033\\{build_id}\033]8;;\033\\"
        else:
            id_cell = build_id
            if info["build_url"]:
                links.append((build_id, info["build_url"]))
        row = [str(i), id_cell, info["name"], info["status"]]
        if show_finish_time:
            row.append(info["finish_time_str"])
        row.append(info["duration"])
        data.append(row)

    print(f"\n{render_table(headers, data)}")
    if links:
        print("Build links (paste into a browser):")
        for build_id, url in links:
            print(f"  {build_id}: {url}")
    print()


def clear_screen() -> None:
    """
    Clear the terminal screen.

    Platform-specific behavior:
        - Windows: Uses 'cls' command
        - Linux/macOS: Uses 'clear' command
    """
    os.system('cls' if sys.platform == 'win32' else 'clear')


def main() -> None:
    """
    Main entry point for the pipeline watcher CLI.

    This function sets up the argument parser, handles command-line arguments,
    and routes execution to the appropriate subcommand handler (init or run).
    """
    parser = argparse.ArgumentParser(
        description="Monitor Azure DevOps pipelines for the currently logged-in user"
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    init_parser = subparsers.add_parser("init", help="Initialize configuration")
    init_parser.add_argument("--org", "-o", help="Azure DevOps organization name")
    init_parser.add_argument("--project", "-p", help="Azure DevOps project name")

    subparsers.add_parser("run", help="Run pipeline watcher (default)")

    args = parser.parse_args()

    if args.command == "init":
        init_config(organization=args.org, project=args.project)
    else:
        run_watcher()


def run_watcher() -> None:
    """
    Run the pipeline watcher.

    This function is the main execution loop of the pipeline watcher. It:
    1. Loads configuration from config.json
    2. Gets Azure DevOps organization and project settings
    3. Gets the current user's access token
    4. Fetches builds once per poll and displays running and finished pipelines
    5. Enters an infinite polling loop to monitor for new pipelines

    The watcher continuously monitors for:
    - Running pipelines (displayed at each poll interval)
    - New finished pipelines (triggers notification sound)

    Note:
        This function runs indefinitely until interrupted by Ctrl+C.
    """
    config = load_config()

    azure_config = config.get("azure_devops", {})
    org_name = azure_config.get("organization")
    project_name = azure_config.get("project")

    polling_interval_minutes = config.get("polling_interval_minutes", 10)

    if not org_name or not project_name:
        print("Error: Organization and project must be specified in config.json")
        print("Please run 'pipeline-watcher init' first.")
        sys.exit(1)

    org_url = f"https://dev.azure.com/{org_name}"

    print(f"Azure DevOps Pipeline Watcher v{__version__}")
    print(f"Organization: {org_url}")
    print(f"Project: {project_name}")
    print(f"Polling Interval: {polling_interval_minutes} minutes")
    print("-" * 50)

    user = get_current_user_info()
    print(f"Current User: {user[0]}")
    print("-" * 50)

    credential = DefaultAzureCredential()
    access_token, credential = get_access_token(credential)

    def fetch_with_auth(
        status_filter: Optional[str] = None,
        min_time: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        nonlocal credential, access_token
        try:
            return fetch_builds(org_name, project_name, access_token, status_filter, min_time)
        except AuthError:
            access_token, credential = get_access_token(None)
            return fetch_builds(org_name, project_name, access_token, status_filter, min_time)

    def get_builds_or_warn(
        status_filter: Optional[str] = None,
        min_time: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        try:
            return fetch_with_auth(status_filter, min_time)
        except Exception as e:
            print(f"Error: Failed to fetch builds: {e}")
            return []

    def fetch_running() -> List[Dict[str, Any]]:
        running: List[Dict[str, Any]] = []
        seen_ids = set()
        for status_filter in ("inProgress", "notStarted"):
            for build in get_builds_or_warn(status_filter=status_filter):
                if build.get("id") not in seen_ids:
                    seen_ids.add(build.get("id"))
                    running.append(build)
        return running

    def fetch_finished() -> List[Dict[str, Any]]:
        return get_builds_or_warn(min_time=datetime.now(timezone.utc) - HISTORY_MAX_AGE)

    finished_pipelines_history: Dict[Any, Dict[str, Any]] = {}
    script_start_time = datetime.now(timezone.utc)
    notification_floor = script_start_time

    running_builds = fetch_running()
    finished_builds = fetch_finished()

    for pipeline in finished_builds:
        if not is_finished_build(pipeline) or not requested_by_user(pipeline, user):
            continue
        finish_time = parse_iso_datetime(pipeline.get('finishTime'))
        if finish_time is None or ensure_utc(finish_time) < script_start_time:
            continue
        finished_pipelines_history[pipeline.get('id')] = pipeline

    running_pipelines = [b for b in running_builds if requested_by_user(b, user)]
    display_pipelines_tabular(running_pipelines, title="Running", print_header=True, polling_interval_minutes=polling_interval_minutes)
    display_pipelines_tabular(list(finished_pipelines_history.values()), title="Finished", print_header=False, polling_interval_minutes=polling_interval_minutes)

    print(f"\nStarting poll loop (every {polling_interval_minutes} minutes). Press Ctrl+C to exit.\n")

    while True:
        time.sleep(polling_interval_minutes * 60)
        clear_screen()

        running_builds = fetch_running()
        finished_builds = fetch_finished()

        new_finished_pipelines = []
        for pipeline in finished_builds:
            if not is_finished_build(pipeline) or not requested_by_user(pipeline, user):
                continue
            finish_time = parse_iso_datetime(pipeline.get('finishTime'))
            if finish_time is None:
                continue
            finish_time = ensure_utc(finish_time)
            if finish_time < notification_floor:
                continue
            pipeline_id = pipeline.get('id')
            if pipeline_id not in finished_pipelines_history:
                new_finished_pipelines.append(pipeline)
                finished_pipelines_history[pipeline_id] = pipeline
            if finish_time > notification_floor:
                notification_floor = finish_time
        finished_pipelines_history = trim_finished_history(finished_pipelines_history)

        if new_finished_pipelines:
            print(f"\n{'=' * 50}")
            print(f"NOTIFICATION: New pipeline(s) finished!")
            print(f"{'=' * 50}")
            for pipeline in new_finished_pipelines:
                info = format_pipeline_info(pipeline)
                print(f"  - [{info['status'].upper()}] {info['name']} (ID: {info['id']})")
            print(f"{'=' * 50}\n")
            play_notification()

        running_pipelines = [b for b in running_builds if requested_by_user(b, user)]
        display_pipelines_tabular(running_pipelines, title="Running", polling_interval_minutes=polling_interval_minutes)
        display_pipelines_tabular(list(finished_pipelines_history.values()), title="Finished", print_header=False, polling_interval_minutes=polling_interval_minutes)


if __name__ == "__main__":
    main()