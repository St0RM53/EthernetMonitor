import os
import sys
import json
import time
import threading
import logging
from logging.handlers import RotatingFileHandler
import ctypes
import webbrowser
import subprocess
from collections import namedtuple
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

import psutil
import winshell
import pythoncom
import win32com.client
import win32event
import win32api
import winerror
from pystray import Icon, MenuItem as item, Menu
from winotify import Notification, audio
from PIL import Image

import tkinter as tk
from tkinter import messagebox   # Alternative messagebox solution that works in W11 24H2


APP_NAME = "EthernetMonitor"
APPDATA_DIR = Path(os.getenv("APPDATA")) / APP_NAME
APPDATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = APPDATA_DIR / "config.json"
LOG_PATH = APPDATA_DIR / "ethernet_monitor.log"


LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB per file
LOG_BACKUP_COUNT = 2               # keep 2 rotated files (~30 MB total on disk, worst case)

_log_handler = RotatingFileHandler(
    filename=str(LOG_PATH),
    maxBytes=LOG_MAX_BYTES,
    backupCount=LOG_BACKUP_COUNT,
    encoding="utf-8"
)
_log_handler.setFormatter(logging.Formatter(
    fmt="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
))
logging.basicConfig(level=logging.DEBUG, handlers=[_log_handler])


print("Script started...")

DEFAULT_CONFIG = {
    "interface_name": "Ethernet",
    "expected_speed_mbps": 1000,
    "check_interval_seconds": 60,
    "notification_interval_seconds": 60,
    "start_with_windows": False,
    "auto_failure_correction": False
}

INTERVAL_OPTIONS = {
    "10 sec": 10,
    "1 min": 60,
    "5 min": 300,
    "10 min": 600,
    "30 min": 1800,
    "1 hour": 3600,
    "12 hours": 43200
}

NOTIFICATION_INTERVAL_OPTIONS = {
    "10 sec": 10,
    "30 sec": 30,
    "1 min": 60,
    "5 min": 300,
    "10 min": 600
}

SPEED_OPTIONS = [100, 1000, 2500, 5000, 10000]
last_notification_time = None
last_speed = None

def resource_path(filename):
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, filename)
    return os.path.abspath(filename)

# --- Startup Management ---

def get_startup_folder():
    return winshell.startup()

def get_shortcut_path():
    return os.path.join(get_startup_folder(), f"{APP_NAME}.lnk")

def add_to_startup():
    shortcut_path = get_shortcut_path()
    target = sys.executable
    shell = win32com.client.Dispatch("WScript.Shell")
    shortcut = shell.CreateShortcut(shortcut_path)
    shortcut.TargetPath = target
    shortcut.Arguments = ""  # Don't pass script path
    shortcut.WorkingDirectory = os.path.dirname(target)  # Proper start dir
    #shortcut.IconLocation = os.path.abspath("ethernet_monitor_icon.ico")  # Breaks icon for the startup shortcut; when you leave it out explorer uses the targeted exe icon, so it's the simplest solution
    shortcut.Save()
    logging.info(f"[Startup] Added to startup: {shortcut_path}")


def remove_from_startup():
    shortcut_path = get_shortcut_path()
    if os.path.exists(shortcut_path):
        try:
            os.remove(shortcut_path)
            logging.info(f"[Startup] Removed from startup: {shortcut_path}")
        except Exception as e:
            logging.error(f"[Startup] Failed to remove shortcut: {e}")

# --- Configuration ---

def save_config(config_data):
    with open(CONFIG_PATH, 'w') as f:
        json.dump(config_data, f, indent=4)


def load_config():
    if not CONFIG_PATH.exists():
        with open(CONFIG_PATH, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=4)
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)


def set_check_interval(seconds):
    config = load_config()
    config["check_interval_seconds"] = seconds
    save_config(config)
    logging.info(f"Check interval set to {seconds} seconds")

# --- Network Interface ---

def list_interfaces():
    return list(psutil.net_if_stats().keys())

def select_interface(interface_name):
    config = load_config()
    config["interface_name"] = interface_name
    save_config(config)
    logging.info(f"Interface changed to: {interface_name}")

# state is one of: "missing", "disabled", "unplugged", "up"
InterfaceStatus = namedtuple("InterfaceStatus", ["state", "speed"])

# IF_ADMIN_STATUS values (from the Windows SDK / IP Helper API).
IF_ADMIN_STATUS_UP = 1
IF_ADMIN_STATUS_DOWN = 2


def get_interface_admin_state(interface_name):
    """
    Returns the numeric admin status of the given interface
    (IF_ADMIN_STATUS_UP = 1, IF_ADMIN_STATUS_DOWN = 2), or None if it can't
    be determined (the adapter doesn't exist, or the query failed).

    psutil's isup is only an operational (link) status - it can't tell us
    whether an adapter is administratively disabled vs. just unplugged.
    We get that from the MSFT_NetAdapter CIM class via WMI: unlike
    `netsh interface show interface` (whose "Enabled"/"Disabled" strings are
    localized), InterfaceAdminStatus is a numeric enum, so this works the
    same on any Windows display language.
    """
    # WMI is COM-based: the monitor loop runs on a worker thread, which
    # starts with COM uninitialized unless we do it here. CoInitialize is
    # refcounted, so pairing it with CoUninitialize is safe on any thread.
    com_initialized = False
    try:
        pythoncom.CoInitialize()
        com_initialized = True
    except Exception as e:
        logging.debug(f"COM init skipped: {e}")
    try:
        # Kept in a separate function so the COM objects are released when it
        # returns, i.e. *before* CoUninitialize below.
        return _query_admin_state(interface_name)
    except Exception as e:
        logging.error(f"Failed to query adapter admin state: {e}")
    finally:
        if com_initialized:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
    return None


def _query_admin_state(interface_name):
    wmi = win32com.client.GetObject(r"winmgmts:\\.\root\StandardCimv2")
    rows = wmi.ExecQuery(
        "SELECT Name, InterfaceAdminStatus FROM MSFT_NetAdapter"
    )
    for row in rows:
        if row.Name == interface_name:
            return int(row.InterfaceAdminStatus)
    return None

def classify_interface(interface_name):
    """
    Single source of truth for "what's going on with this interface right
    now", used by both the tray menu label and the monitor loop so they
    never disagree.
    """
    stats = psutil.net_if_stats()
    nic = stats.get(interface_name)

    if nic is None:
        # psutil drops disabled adapters from its list entirely, so before
        # calling this "missing" ask Windows whether it still knows the
        # adapter. That keeps "disabled" distinguishable from "removed".
        admin_state = get_interface_admin_state(interface_name)
        if admin_state == IF_ADMIN_STATUS_DOWN:
            return InterfaceStatus("disabled", None)
        if admin_state == IF_ADMIN_STATUS_UP:
            # Present and enabled, but psutil sees no link: no cable.
            return InterfaceStatus("unplugged", None)
        return InterfaceStatus("missing", None)

    if not nic.isup:
        admin_state = get_interface_admin_state(interface_name)
        if admin_state == IF_ADMIN_STATUS_DOWN:
            return InterfaceStatus("disabled", None)
        return InterfaceStatus("unplugged", None)

    return InterfaceStatus("up", nic.speed)

def get_current_link_speed(interface_name):
    status = classify_interface(interface_name)
    if status.state == "missing":
        return "Not Found"
    if status.state == "disabled":
        return "Disabled"
    if status.state == "unplugged":
        return "Unplugged"
    if status.speed and status.speed > 0:
        return f"{status.speed} Mbps"
    return "Unknown"

# --- Notifications ---

def show_toast(title, message):
    """Shows a toast immediately, without any de-duplication."""
    try:
        toast = Notification(
            app_id="Ethernet Monitor",
            title=title,
            msg=message,
            icon=resource_path("ethernet_monitor_icon.ico")
        )
        toast.set_audio(audio.Default, loop=False)
        toast.show()
        logging.info(f"Notification sent: [{title}] {message}")
        return True
    except Exception as e:
        logging.error(f"Failed to show toast: {e}")
        return False


def notify_once_every_limited_interval(message, dedupe_key):
    """
    dedupe_key identifies "what kind of alert is this" (e.g. a speed value,
    or a state string like "disabled"/"unplugged"/"missing") so a change in
    condition always notifies immediately, while the same condition repeats
    only once per notification_interval_seconds.
    """
    global last_notification_time, last_speed
    now = datetime.now()
    config = load_config()
    interval_seconds = config.get("notification_interval_seconds", 60)

    if (last_speed != dedupe_key) or not last_notification_time or (now - last_notification_time) > timedelta(seconds=interval_seconds):
        last_notification_time = now
        last_speed = dedupe_key
        show_toast("Ethernet Speed Alert", message)

# --- Automatic Failure Correction ---

# Wait before each retry, after the first (immediate) attempt. The user's
# "Check Interval" setting is never modified - this schedule only paces the
# retries while the app is in recovery mode.
RECOVERY_DELAYS = [60, 120, 300, 600, 1800, 3600, 7200, 14400]

RECOVERY_SETTLE_SECONDS = 15  # time allowed for the link to renegotiate after a reset

RECOVERY_TOAST_TITLE = "Ethernet Monitor - Automatic correction"


def is_admin():
    """True if this process has administrator rights (needed to reset adapters)."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_elevated():
    """
    Restarts the app with administrator rights (UAC prompt) and returns True
    if the elevated process was launched. The single-instance mutex is
    released first so the new copy can start; if the user cancels the UAC
    prompt, the lock is reacquired so this instance keeps running normally.
    """
    global _instance_mutex

    if _instance_mutex is not None:
        try:
            win32api.CloseHandle(_instance_mutex)
        except Exception as e:
            logging.error(f"Failed to release single-instance lock: {e}")
        _instance_mutex = None

    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = " ".join(f'"{a}"' for a in sys.argv[1:])
    else:
        exe = sys.executable
        params = " ".join(f'"{a}"' for a in sys.argv)

    try:
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe, params, os.getcwd(), 1
        )
    except Exception as e:
        logging.error(f"Failed to relaunch as administrator: {e}")
        rc = 0

    if rc <= 32:
        # UAC declined/cancelled or the launch failed - keep this instance.
        logging.warning(f"Elevated relaunch was not started (code {rc})")
        _instance_mutex = acquire_single_instance_lock()
        return False

    logging.info("Relaunched with administrator rights")
    return True


def format_duration(seconds):
    if seconds < 60:
        return f"{seconds} sec"
    if seconds < 3600:
        minutes = seconds // 60
        return f"{minutes} min"
    hours = seconds // 3600
    return f"{hours} hour" + ("" if hours == 1 else "s")


def set_adapter_enabled(interface_name, enable):
    """
    Enables or disables a network adapter through netsh.

    netsh's *command syntax* is not localized (only its output is), so this
    works on any Windows display language. Requires administrator rights.
    """
    action = "enable" if enable else "disable"
    try:
        result = subprocess.run(
            ["netsh", "interface", "set", "interface",
             f"name={interface_name}", f"admin={action}"],
            capture_output=True, text=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW
        )
    except Exception as e:
        logging.error(f"Failed to {action} adapter '{interface_name}': {e}")
        return False
    if result.returncode != 0:
        logging.error(
            f"Failed to {action} adapter '{interface_name}' (exit "
            f"{result.returncode}): {result.stdout.strip()} {result.stderr.strip()}"
        )
        return False
    logging.info(f"Adapter '{interface_name}' {action}d")
    return True


def wait_for_admin_state(interface_name, expected_state, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if get_interface_admin_state(interface_name) == expected_state:
            return True
        time.sleep(1)
    return False


def reset_adapter(interface_name):
    """
    Disable -> confirm disabled -> enable -> confirm enabled.
    Returns (success, detail).
    """
    if not set_adapter_enabled(interface_name, False):
        return False, "could not disable the adapter"
    if not wait_for_admin_state(interface_name, IF_ADMIN_STATUS_DOWN):
        return False, "the adapter did not report as disabled"
    if not set_adapter_enabled(interface_name, True):
        return False, "could not re-enable the adapter"
    if not wait_for_admin_state(interface_name, IF_ADMIN_STATUS_UP):
        return False, "the adapter did not report as enabled"
    return True, "adapter reset"


def is_healthy(status, expected_speed):
    return status.state == "up" and status.speed >= expected_speed


def describe_status(status, expected_speed):
    """Human-readable description of a non-healthy status (for toasts)."""
    if status.state == "missing":
        return "the adapter was not found"
    if status.state == "disabled":
        return "the adapter is disabled"
    if status.state == "unplugged":
        return "there is still no cable link"
    return f"the speed is still {status.speed} Mbps (expected {expected_speed} Mbps)"


def wait_for_link(interface_name, expected_speed, timeout=RECOVERY_SETTLE_SECONDS):
    """Gives the link a few seconds to negotiate after a reset."""
    deadline = time.time() + timeout
    status = classify_interface(interface_name)
    while not is_healthy(status, expected_speed) and time.time() < deadline:
        time.sleep(2)
        status = classify_interface(interface_name)
    return status


def interruptible_wait(seconds, should_abort):
    """
    Sleeps in short chunks so a long recovery wait can be abandoned promptly
    if the user disables the feature or switches interface.
    Returns False if aborted, True if the full wait elapsed.
    """
    end = time.time() + seconds
    while True:
        remaining = end - time.time()
        if remaining <= 0:
            return True
        if should_abort():
            return False
        time.sleep(min(5, remaining))


def run_recovery(icon, interface_name, expected_speed,
                 icon_normal, icon_warning, icon_auto, should_abort):
    """
    Runs the automatic failure correction schedule: reset the adapter now,
    then retry after 1m, 2m, 5m, 10m, 30m, 1h, 2h and 4h.

    Returns "success", "failed" or "aborted".
    """
    total_attempts = len(RECOVERY_DELAYS) + 1
    logging.info(f"[Recovery] Entering automatic correction for '{interface_name}'")
    show_toast(
        RECOVERY_TOAST_TITLE,
        f"Entering automatic correction for '{interface_name}'. "
        f"Trying to force a reconnection."
    )
    icon.icon = icon_auto
    try:
        icon.update_menu()
    except Exception:
        pass

    for attempt in range(1, total_attempts + 1):
        if should_abort():
            logging.info("[Recovery] Aborted (feature disabled or interface changed)")
            return "aborted"

        reset_ok, detail = reset_adapter(interface_name)
        status = wait_for_link(interface_name, expected_speed)
        logging.info(
            f"[Recovery] Attempt {attempt}/{total_attempts}: reset_ok={reset_ok} "
            f"({detail}), state={status.state}, speed={status.speed}"
        )

        if is_healthy(status, expected_speed):
            show_toast(
                RECOVERY_TOAST_TITLE,
                f"Attempt {attempt}/{total_attempts}: connection restored at "
                f"{status.speed} Mbps."
            )
            icon.icon = icon_normal
            return "success"

        problem = describe_status(status, expected_speed)
        if reset_ok:
            message = f"Attempt {attempt}/{total_attempts}: adapter reset, but {problem}."
        else:
            message = f"Attempt {attempt}/{total_attempts}: {detail}; {problem}."

        if attempt == total_attempts:
            show_toast(
                RECOVERY_TOAST_TITLE,
                f"{message} Automatic correction gave up and will stay off "
                f"until a healthy connection is detected again."
            )
            icon.icon = icon_warning
            return "failed"

        delay = RECOVERY_DELAYS[attempt - 1]
        show_toast(
            RECOVERY_TOAST_TITLE,
            f"{message} Next attempt in {format_duration(delay)}."
        )
        if not interruptible_wait(delay, should_abort):
            logging.info("[Recovery] Aborted (feature disabled or interface changed)")
            return "aborted"

    return "failed"  # unreachable, kept for safety


def show_message_async(title, message):
    """Shows a modal info box without blocking the tray."""
    def show():
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            messagebox.showinfo(title, message)
            root.destroy()
        except Exception as e:
            logging.error(f"Failed to show message box: {e}")

    threading.Thread(target=show, daemon=True).start()


def prompt_reenable_adapter(interface_name, expected_speed, on_finished):
    """
    Asks whether to re-enable an adapter that was disabled while the app was
    running (the user probably disabled it on purpose), and does so if the
    answer is yes. on_finished(answer) is called when the dialog is done.
    """
    def ask():
        answer = False
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            answer = messagebox.askyesno(
                "Ethernet Monitor",
                f"'{interface_name}' is disabled.\n\n"
                "Automatic failure correction is enabled. Do you want to "
                "re-enable the adapter now?"
            )
            root.destroy()
        except Exception as e:
            logging.error(f"Failed to show re-enable prompt: {e}")

        if answer:
            if set_adapter_enabled(interface_name, True) and \
                    wait_for_admin_state(interface_name, IF_ADMIN_STATUS_UP):
                status = wait_for_link(interface_name, expected_speed)
                if is_healthy(status, expected_speed):
                    message = (f"'{interface_name}' re-enabled; link is up at "
                               f"{status.speed} Mbps.")
                else:
                    message = (f"'{interface_name}' re-enabled, but "
                               f"{describe_status(status, expected_speed)}.")
            else:
                message = f"Could not re-enable '{interface_name}' (administrator rights required?)."
            show_toast(RECOVERY_TOAST_TITLE, message)
        on_finished(answer)

    threading.Thread(target=ask, daemon=True).start()


# --- Tray Menu Actions ---

def set_expected_speed(icon, item):
    label = str(item)
    try:
        speed = int(label.split()[0])
        config = load_config()
        config["expected_speed_mbps"] = speed
        save_config(config)
        icon.menu = build_menu(icon)
        print(f"[Info] Expected speed set to {speed} Mbps")
    except Exception as e:
        print(f"[ERROR] Failed to parse expected speed: {e}")

def set_interval_and_refresh(icon=None, item=None, val=60):
    set_check_interval(val)
    if icon:
        icon.menu = build_menu(icon)

def set_notification_interval_and_refresh(icon=None, item=None, val=60):
    config = load_config()
    config["notification_interval_seconds"] = val
    save_config(config)
    if icon:
        icon.menu = build_menu(icon)

def change_interface(icon, interface_name, *_):
    select_interface(interface_name)
    icon.menu = build_menu(icon)

def toggle_startup(icon, item):
    config = load_config()
    config["start_with_windows"] = not config.get("start_with_windows", False)
    save_config(config)
    if config["start_with_windows"]:
        add_to_startup()
    else:
        remove_from_startup()

def auto_correction_label(item):
    if load_config().get("auto_failure_correction", False) and not is_admin():
        return "Automatic failure correction (requires administrator)"
    return "Automatic failure correction"


def toggle_auto_correction(icon, item):
    config = load_config()
    enable = not config.get("auto_failure_correction", False)
    if enable and not is_admin():
        # Enabling needs an elevated token; offer to restart the app elevated.
        def ask():
            answer = False
            try:
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                answer = messagebox.askyesno(
                    "Administrator rights required",
                    "Automatic failure correction resets the network adapter, "
                    "which requires administrator privileges.\n\n"
                    "Restart EthernetMonitor as administrator now?"
                )
                root.destroy()
            except Exception as e:
                logging.error(f"Failed to show elevation prompt: {e}")

            if not answer:
                return
            previous = config.get("auto_failure_correction", False)
            config["auto_failure_correction"] = True
            save_config(config)
            if relaunch_elevated():
                try:
                    icon.visible = False
                    icon.stop()
                except Exception as e:
                    logging.error(f"Failed to stop after relaunch: {e}")
            else:
                config["auto_failure_correction"] = previous
                save_config(config)

        threading.Thread(target=ask, daemon=True).start()
        return
    config["auto_failure_correction"] = enable
    save_config(config)
    logging.info(f"Automatic failure correction {'enabled' if enable else 'disabled'}")
    try:
        icon.update_menu()
    except Exception as e:
        logging.debug(f"Menu refresh skipped: {e}")

def quit_action(icon, item):
    icon.visible = False
    icon.stop()

def show_about(icon=None, item=None):
    def show():
        root = tk.Tk()
        root.withdraw()  # Hide main window
        messagebox.showinfo(
            "About Ethernet Monitor",
            "Ethernet Monitor\n"
            "Version: 1.2.0\n"
            "Date: 29/11/26\n"
            "Author: St0RM53\n"
            "GitHub: https://github.com/St0RM53/EthernetMonitor\n"
            "License: GNU AGPLv3\n"
            "\n"
            "This tool monitors Ethernet speed and alerts you\n"
            "if it drops below the expected value."
        )
        root.destroy()

    # Run it in a new thread to avoid blocking the tray
    threading.Thread(target=show).start()

def open_network_adapters(icon=None, item=None):
    try:
        subprocess.Popen(["control.exe", "ncpa.cpl"])
    except Exception as e:
        logging.error(f"Failed to open Network Adapters: {e}")

def open_github(icon, item):
    webbrowser.open("https://github.com/St0RM53/EthernetMonitor")

# --- Tray Menu ---

def build_menu(icon):
    config = load_config()

    interface_items = [
        item(
            interface,
            partial(change_interface, icon, interface),
            checked=lambda i, name=interface: load_config()["interface_name"] == name
        ) for interface in list_interfaces()
    ]

    interval_items = [
        item(
            label,
            partial(set_interval_and_refresh, val=secs),
            checked=lambda item, val=secs: load_config()["check_interval_seconds"] == val
        ) for label, secs in INTERVAL_OPTIONS.items()
    ]

    notification_interval_items = [
        item(
            label,
            partial(set_notification_interval_and_refresh, val=secs),
            checked=lambda item, val=secs: load_config().get("notification_interval_seconds") == val
        ) for label, secs in NOTIFICATION_INTERVAL_OPTIONS.items()
    ]

    speed_menu = Menu(*[
        item(
            f"{speed} Mbps",
            set_expected_speed,
            checked=lambda item, s=speed: load_config().get("expected_speed_mbps") == s
        ) for speed in SPEED_OPTIONS
    ])

    return Menu(
        item("Open Network Adapters (double-click)", open_network_adapters, default=True, visible=False),
        item(lambda item: f"Current: {load_config()['interface_name']}", None, enabled=False),
        item("Select Interface", Menu(*interface_items)),
        item("Expected Speed", speed_menu),
        item(lambda item: f"Expected: {load_config()['expected_speed_mbps']} Mbps", None, enabled=False),
        item(lambda item: f"Current Link Speed: {get_current_link_speed(load_config()['interface_name'])}", None, enabled=False),
        item("Check Interval", Menu(*interval_items)),
        item("Notification Interval", Menu(*notification_interval_items)),
        item(
            auto_correction_label,
            toggle_auto_correction,
            checked=lambda item: load_config().get("auto_failure_correction", False)
        ),
        item("Open Config Folder", lambda i: webbrowser.open(str(CONFIG_PATH.resolve().parent))),
        item("Open Network Adapters Folder", open_network_adapters),
        item("Start with Windows", toggle_startup, checked=lambda item: load_config()["start_with_windows"]),
        item("About", show_about),
        item("GitHub Repository", open_github),
        item("Quit", quit_action)
    )

# --- Monitoring Logic ---

def monitor_loop(icon, config, icon_normal, icon_warning, icon_auto):
    last_state_warning = False
    recovery_blocked = False   # set after a failed recovery run
    disabled_prompt_open = False
    disabled_prompt_suppressed = False

    while True:
        config = load_config()
        interface_name = config.get("interface_name")
        expected_speed = int(config.get("expected_speed_mbps", 1000))
        interval = config.get("check_interval_seconds", 60)
        auto_enabled = bool(config.get("auto_failure_correction", False))

        status = classify_interface(interface_name)
        healthy = is_healthy(status, expected_speed)

        # A healthy connection resets the "gave up" state, so the next speed
        # drop will trigger a fresh round of automatic correction.
        if healthy:
            recovery_blocked = False

        # A disabled adapter is probably intentional (the user disabled it),
        # so ask before touching it. Never prompt on the first check at
        # startup, and don't nag once the user has answered for this episode.
        if status.state == "disabled":
            if auto_enabled and not disabled_prompt_open \
                    and not disabled_prompt_suppressed:
                if is_admin():
                    disabled_prompt_open = True

                    def _on_prompt_done(_answer):
                        nonlocal disabled_prompt_open, disabled_prompt_suppressed
                        disabled_prompt_open = False
                        disabled_prompt_suppressed = True

                    prompt_reenable_adapter(
                        interface_name, expected_speed, _on_prompt_done
                    )
                else:
                    notify_once_every_limited_interval(
                        "Automatic failure correction is enabled, but EthernetMonitor "
                        "is not running as administrator, so it cannot reset the adapter.",
                        "auto_no_admin"
                    )
        else:
            disabled_prompt_suppressed = False

        # Decide whether this condition should start automatic correction.
        can_recover = (
            auto_enabled
            and status.state in ("unplugged", "up")
            and not healthy
            and not recovery_blocked
        )

        if can_recover and not is_admin():
            notify_once_every_limited_interval(
                "Automatic failure correction is enabled, but EthernetMonitor "
                "is not running as administrator, so it cannot reset the adapter.",
                "auto_no_admin"
            )
            if not last_state_warning:
                icon.icon = icon_warning
                last_state_warning = True

        elif can_recover:
            def _should_abort(_name=interface_name):
                current = load_config()
                return (not current.get("auto_failure_correction", False)) or \
                    current.get("interface_name") != _name

            result = run_recovery(
                icon, interface_name, expected_speed,
                icon_normal, icon_warning, icon_auto, _should_abort
            )
            if result == "success":
                last_state_warning = False
            elif result == "failed":
                recovery_blocked = True
                last_state_warning = True
            else:  # aborted - leave the icon alone; the loop re-evaluates next pass
                last_state_warning = True

        elif status.state == "missing":
            notify_once_every_limited_interval(
                f"'{interface_name}' was not found. It may have been removed, disabled, "
                f"or renamed. Pick another interface from the tray menu if needed.",
                "missing"
            )
            if not last_state_warning:
                icon.icon = icon_warning
                last_state_warning = True

        elif status.state == "disabled":
            notify_once_every_limited_interval(
                f"'{interface_name}' is disabled.",
                "disabled"
            )
            if not last_state_warning:
                icon.icon = icon_warning
                last_state_warning = True

        elif status.state == "unplugged":
            notify_once_every_limited_interval(
                f"'{interface_name}' appears to be unplugged (no link detected).",
                "unplugged"
            )
            if not last_state_warning:
                icon.icon = icon_warning
                last_state_warning = True

        else:  # "up" but below the expected speed
            if status.speed < expected_speed:
                notify_once_every_limited_interval(
                    f"{interface_name} speed is {status.speed} Mbps (expected {expected_speed} Mbps)",
                    status.speed
                )
                if not last_state_warning:
                    icon.icon = icon_warning
                    last_state_warning = True
            else:
                if last_state_warning:
                    icon.icon = icon_normal
                    last_state_warning = False

        # Refresh the tray menu so "Current Link Speed" is accurate at the
        # end of every check interval, same as before - just via the
        # lightweight update_menu() (re-renders the existing menu/lambdas)
        # instead of rebuilding the whole Menu/interface list from scratch.
        try:
            icon.update_menu()
        except Exception as e:
            logging.debug(f"Menu refresh skipped: {e}")

        time.sleep(interval)

try:
    from pystray._util import win32 as _pystray_win32
except ImportError:
    _pystray_win32 = None


def hook_right_click_menu_refresh(icon):
    """
    Makes the tray menu refresh itself the instant the user right-clicks,
    without any background polling.

    pystray's win32 backend caches the native context menu (built by
    icon.update_menu()) and only redraws it when update_menu() is called -
    it does NOT re-run the "Current Link Speed" / "Current: <iface>" /
    "checked" lambdas in build_menu() just because the menu is being shown.
    There is no public pystray API to hook "right before the menu opens",
    so this taps the internal handler pystray itself uses to detect a
    right-click (WM_NOTIFY -> WM_RBUTTONUP) and calls update_menu() a
    moment before pystray displays the popup.

    This depends on pystray's private internals (_message_handlers,
    _util.win32) and could break on a pystray update; it fails safe with a
    log warning rather than crashing the app if that happens.
    """
    if _pystray_win32 is None or not hasattr(icon, "_message_handlers"):
        logging.warning("Could not hook right-click menu refresh; pystray internals unavailable")
        return

    original_on_notify = icon._message_handlers.get(_pystray_win32.WM_NOTIFY)
    if original_on_notify is None:
        logging.warning("Could not hook right-click menu refresh; WM_NOTIFY handler not found")
        return

    def on_notify_with_refresh(wparam, lparam):
        if lparam == _pystray_win32.WM_RBUTTONUP:
            try:
                icon.update_menu()
            except Exception as e:
                logging.debug(f"Right-click menu refresh failed: {e}")
        return original_on_notify(wparam, lparam)

    icon._message_handlers[_pystray_win32.WM_NOTIFY] = on_notify_with_refresh


def start_monitoring(icon, icon_normal, icon_warning, icon_auto):
    config = load_config()
    if config.get("start_with_windows"):
        add_to_startup()
    else:
        remove_from_startup()

    if config.get("auto_failure_correction") and not is_admin():
        show_toast(
            RECOVERY_TOAST_TITLE,
            "Automatic failure correction is enabled but EthernetMonitor is not "
            "running as administrator, so it is inactive. Restart the app as "
            "administrator to use it."
        )

    def safe_monitor():
        try:
            monitor_loop(icon, config, icon_normal, icon_warning, icon_auto)
        except Exception as e:
            logging.error("Exception in monitor loop", exc_info=True)

    threading.Thread(target=safe_monitor, daemon=True).start()

# --- Single Instance Guard ---

# Kept as a module-level reference so the handle stays alive (and the lock
# held) for the process's lifetime; Windows releases it automatically on
# process exit either way.
_instance_mutex = None

def acquire_single_instance_lock():
    """
    Returns a mutex handle if this is the only running instance, or None if
    another instance already holds the lock (in which case this process
    should exit without starting the tray icon/monitor).
    """
    mutex_name = f"Global\\{APP_NAME}_SingleInstanceMutex"
    mutex = win32event.CreateMutex(None, False, mutex_name)
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        return None
    return mutex

# --- Main Entry Point ---

def main():
    global _instance_mutex
    _instance_mutex = acquire_single_instance_lock()
    if _instance_mutex is None:
        logging.warning(f"{APP_NAME} is already running; exiting this instance.")
        print(f"{APP_NAME} is already running.")
        return

    config = load_config()
    try:
        icon_normal = Image.open(resource_path("icon.png")).convert("RGBA")
        icon_warning = Image.open(resource_path("icon_warning.png")).convert("RGBA")
    except Exception as e:
        logging.error(f"Error loading icon: {e}")
        return

    try:
        icon_auto = Image.open(resource_path("icon_auto.png")).convert("RGBA")
    except Exception as e:
        logging.error(f"Error loading auto-correction icon: {e}")
        icon_auto = icon_warning

    # Start with the icon that reflects the adapter's real state right now,
    # so a bad state at launch doesn't depend on a race with pystray's native
    # icon being created.
    initial_status = classify_interface(config.get("interface_name"))
    initial_icon = icon_normal if is_healthy(
        initial_status, int(config.get("expected_speed_mbps", 1000))
    ) else icon_warning

    icon = Icon(APP_NAME, initial_icon, APP_NAME)
    icon.menu = build_menu(icon)
    hook_right_click_menu_refresh(icon)

    def after_icon_starts():
        start_monitoring(icon, icon_normal, icon_warning, icon_auto)

    icon.run_detached()
    after_icon_starts()

    try:
        while icon.visible:
            time.sleep(1)
    except KeyboardInterrupt:
        icon.stop()

if __name__ == "__main__":
    main()
