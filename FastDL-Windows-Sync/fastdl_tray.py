import contextlib
import ctypes
import http.client
import json
import msvcrt
import os
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import urllib.error
import winreg

from PIL import Image
import pystray

from fastdl_windows_sync import HOME, FOLDER_CONFIG, Router, Sync, SyncStopped, name_part, pair_windows, protect
from fastdl_version import APP_CHANNEL, APP_VERSION
from fastdl_app_update import UpdateError, check_latest_release, download_update, start_replacement, update_preference, watch_release_events
from fastdl_diagnostics import describe_sync_failure, watch_diagnostics


PROFILE = HOME / "windows-client.dpapi"
STOP_SIGNAL = HOME / "stop.signal"
APP_MUTEX_NAME = "FastDLWindowsSyncRunning"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "FastDL Sync"
APP_TITLE = f"{APP_NAME} · v{APP_VERSION}"
ICON = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "fastdl-icon.png"
WORKER_ERRORS = (OSError, ValueError, http.client.HTTPException, sqlite3.Error)


def icon_image():
    with Image.open(ICON) as image:
        return image.convert("RGBA")


def startup_command():
    if getattr(sys, "frozen", False):
        args = [sys.executable, "--startup"]
    else:
        args = [str(Path(sys.executable).with_name("pythonw.exe")), str(Path(__file__).resolve()), "--startup"]
    return subprocess.list2cmdline(args)


def startup_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, APP_NAME)[0] == startup_command()
    except FileNotFoundError:
        return False


def set_startup(enabled):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
        else:
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteValue(key, APP_NAME)


def repair_stale_startup():
    """Update a broken autostart path left behind by an older portable FastDL EXE."""
    if not getattr(sys, "frozen", False):
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            existing = winreg.QueryValueEx(key, APP_NAME)[0]
    except OSError:
        return
    if not isinstance(existing, str) or existing == startup_command():
        return
    match = re.match(r'^\s*(?:"([^"]+)"|(\S+))', existing)
    executable = (match.group(1) or match.group(2)) if match else ""
    name = Path(executable).name.lower() if executable else ""
    if executable and not Path(executable).exists() and (name == "fastdl sync.exe" or name.startswith("fastdl-sync-")):
        with contextlib.suppress(OSError):
            set_startup(True)


def save_profile(profile):
    temporary = PROFILE.with_suffix(".tmp")
    temporary.write_bytes(protect(json.dumps(profile).encode("utf-8")))
    temporary.replace(PROFILE)


def read_profile():
    if PROFILE.is_file():
        return json.loads(protect(PROFILE.read_bytes(), decrypt=True))
    return None


def local_folder(text):
    path = Path(text)
    if not path.is_absolute() or str(path).startswith("\\\\"):
        raise ValueError("Choose a folder on a local Windows drive.")
    folder = path.resolve(strict=True)
    if str(folder).startswith("\\\\") or not folder.is_dir():
        raise ValueError("Choose a folder on a local Windows drive.")
    return folder


def check_share(path):
    path = path.strip()
    if path and (not path.startswith("\\\\") or not Path(path).drive.startswith("\\\\") or not Path(path).is_absolute()):
        raise ValueError(r"Enter an SMB path such as \\router\Downloads.")
    return path


def merge_shares(profile, paths):
    return {
        "primary_share": profile.get("primary_override") or paths.get("primary_share", ""),
        "primary_override": bool(profile.get("primary_override")),
        "primary_path_prefix": [] if profile.get("primary_override") else paths.get("primary_path_prefix", []),
        "archive_shares": {**paths.get("archive_shares", {}), **profile.get("archive_overrides", {})},
    }


def pairing_id(profile):
    profile = profile or {}
    return profile.get("host"), profile.get("port"), profile.get("client")


def worker(profile, stop, events):
    def report(progress):
        percent = int(100 * progress["bytes"] / progress["total"]) if progress["total"] else 100
        speed = progress["speed"] / 1_000_000
        message = f"SMB · Waiting for share · {percent}%" if progress["stage"] == "waiting" else f"SMB · Copying · {percent}% · {speed:.1f} MB/s"
        events.put(("status", message, "active"))

    def report_wait(name):
        events.put(("status", f"SMB · Waiting for the share to respond for {name}", "active"))

    router = Router(profile)
    folder = Path(profile["folder"])
    with contextlib.closing(sqlite3.connect(HOME / "sync.sqlite3")) as db:
        sync = Sync(router, merge_shares(profile, profile), folder, db, stop.is_set, report, report_wait)
        next_discovery = 0
        try:
            while not stop.is_set():
                delay = 4
                try:
                    now = time.monotonic()
                    if now >= next_discovery:
                        paths = router.request("status")
                        sync.update_sources(merge_shares(profile, paths))
                        events.put(("share_paths", pairing_id(profile), paths))
                        next_discovery = now + 60
                    result = sync.run_once()
                    if result.startswith("Synced "):
                        delay = 0
                    events.put(("status", result, "idle"))
                except SyncStopped:
                    sync.release()
                    delay = 2
                except WORKER_ERRORS as error:
                    events.put(("sync_failure", pairing_id(profile), (time.monotonic(), describe_sync_failure(error))))
                    sync.release()
                    next_discovery = 0
                    events.put(("status", str(error), "error"))
                    delay = 12
                stop.wait(delay)
        finally:
            sync.release()


class TrayApplication:
    def __init__(self, root, profile, launched_at_logon):
        self.root = root
        self.profile = profile
        self.draft = profile
        self.events = queue.Queue()
        self.worker_thread = None
        self.stop_worker = None
        self.settings_open = False
        self.exiting = False
        self.pairing = False
        self.local_pause = bool(profile and profile.get("paused"))
        self.status = ("Paused on this PC." if self.local_pause else
                       "Connecting to FastDL…" if profile else "Choose Settings to get started.")
        self.status_kind = "idle"
        self.archive_entries = {}
        self.update_channel = update_preference(HOME)
        self.update_installing = False
        self.update_checking = False
        self.update_check_pending = False
        self.update_available = None
        self.update_label = "Check for updates"
        self.update_watcher_stop = threading.Event()
        self.diagnostics_requests = queue.Queue(maxsize=1)
        self.diagnostics_window = None
        self.diagnostics_running = False
        self.last_sync_failure = None
        self.last_update_failure = None
        self.live_share_paths = None
        self.root.title(APP_TITLE)
        self.root.minsize(480, 310)
        self.photo = tk.PhotoImage(file=str(ICON))
        self.root.iconphoto(True, self.photo)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_settings)
        self.root.withdraw()
        self.tray = pystray.Icon(
            "FastDLWindowsSync", icon_image(), APP_NAME,
            pystray.Menu(
                pystray.MenuItem(lambda _: self.status[:96], None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(lambda _: self.update_label, self.action("update"), enabled=lambda _: not self.update_checking),
                pystray.MenuItem("Settings", self.action("settings"), default=True),
                pystray.MenuItem(lambda _: "Resume SMB on this PC" if self.local_pause else "Pause SMB on this PC",
                                 self.action("pause"), enabled=lambda _: self.profile is not None),
                pystray.MenuItem("Open sync folder", self.action("open"), enabled=lambda _: self.profile is not None),
                pystray.MenuItem("Exit", self.action("exit")),
            ),
        )
        self.tray.run_detached()
        self.root.after(150, self.poll)
        if not profile or not launched_at_logon:
            self.open_settings()
        self.refresh_worker()
        self.check_for_updates()
        for channel in ("stable", "beta"):
            threading.Thread(
                target=watch_release_events,
                args=(self.update_watcher_stop,
                      lambda channel=channel: self.events.put(("update_signal", channel)), channel),
                daemon=True,
            ).start()
        threading.Thread(
            target=watch_diagnostics,
            args=(self.update_watcher_stop, self.diagnostics_requests, self.events,
                  lambda: self.profile, APP_VERSION, self.recent_sync_failure, self.recent_update_failure),
            daemon=True,
        ).start()

    def action(self, command):
        return lambda _icon, _item: self.events.put((command,))

    def check_for_updates(self, manual=False):
        if self.update_installing:
            return
        if self.update_checking:
            self.update_check_pending = True
            return
        self.update_checking = True
        self.update_label = "Checking for updates…"
        self.tray.update_menu()

        channel = self.update_channel

        def check():
            try:
                result = check_latest_release(APP_VERSION, channel=channel, installed_channel=APP_CHANNEL)
                self.events.put(("update_checked", channel, manual, result, None, None))
            except urllib.error.HTTPError as error:
                diag = f"Update check / HTTP {error.code}" if 100 <= error.code <= 999 else "Update check / unreachable or invalid manifest"
                self.events.put(("update_checked", channel, manual, None, str(error), diag))
            except Exception as error:
                self.events.put(("update_checked", channel, manual, None, str(error), "Update check / unreachable or invalid manifest"))

        threading.Thread(target=check, daemon=True).start()

    def install_update(self, release):
        if not getattr(sys, "frozen", False):
            messagebox.showerror(APP_NAME, "Automatic updates are available in the installed EXE.", parent=self.root)
            return
        self.update_installing = True
        self.update_label = f"Downloading v{release['version']}…"
        self.tray.update_menu()

        def install():
            try:
                downloaded = download_update(release)
                self.events.put(("update_downloaded", release, downloaded, None, None))
            except UpdateError as error:
                self.events.put(("update_downloaded", release, None, str(error), str(error)))
            except Exception as error:
                self.events.put(("update_downloaded", release, None, str(error), "Update package / download package"))

        threading.Thread(target=install, daemon=True).start()

    def finish_update_check(self, channel, manual, result, error, diag=None):
        self.update_checking = False
        if channel != self.update_channel:
            self.update_check_pending = False
            self.check_for_updates()
            return
        if error:
            self.last_update_failure = (time.monotonic(), diag or "Update check / unreachable or invalid manifest")
            self.update_label = "Check for updates"
            if manual:
                messagebox.showerror(APP_NAME, f"Could not check for updates.\n{error}", parent=self.root)
        elif result:
            if self.last_update_failure and self.last_update_failure[1].startswith("Update check / "):
                self.last_update_failure = None
            already_notified = self.update_available and self.update_available["version"] == result["version"]
            self.update_available = result
            action = "Return to Stable" if result["rollback"] else "Install update"
            self.update_label = f"{action} · v{result['version']}"
            if manual:
                if messagebox.askyesno(APP_NAME, f"{action} v{result['version']} ({channel})? The app will restart.", parent=self.root):
                    self.install_update(result)
            elif not already_notified:
                self.tray.notify(f"FastDL Sync v{result['version']} is ready to install.", APP_TITLE)
        else:
            if self.last_update_failure and self.last_update_failure[1].startswith("Update check / "):
                self.last_update_failure = None
            self.update_available = None
            self.update_label = f"FastDL Sync v{APP_VERSION} · up to date"
            if manual:
                messagebox.showinfo(APP_NAME, "FastDL Sync is up to date.", parent=self.root)
        self.tray.update_menu()
        if self.update_check_pending and not self.exiting:
            self.update_check_pending = False
            self.root.after(1500, self.check_for_updates)

    def finish_update_download(self, release, downloaded, error, diag=None):
        self.update_installing = False
        if error:
            self.last_update_failure = (time.monotonic(), diag or "Update package / download package")
            self.update_label = f"Update available · v{release['version']}"
            self.tray.update_menu()
            messagebox.showerror(APP_NAME, f"Update download failed. The current version is unchanged.\n{error}", parent=self.root)
            return
        try:
            start_replacement(downloaded, Path(sys.executable), os.getpid())
        except UpdateError as error:
            self.last_update_failure = (time.monotonic(), str(error))
            self.update_label = f"Update available · v{release['version']}"
            self.tray.update_menu()
            messagebox.showerror(APP_NAME, f"Could not start the updater. The current version is unchanged.\n{error}", parent=self.root)
            return
        except Exception as error:
            self.last_update_failure = (time.monotonic(), "Update package / launch installer")
            self.update_label = f"Update available · v{release['version']}"
            self.tray.update_menu()
            messagebox.showerror(APP_NAME, f"Could not start the updater. The current version is unchanged.\n{error}", parent=self.root)
            return
        self.last_update_failure = None
        self.begin_exit()

    def set_status(self, text, kind="idle"):
        if (text, kind) == (self.status, self.status_kind):
            return
        self.status, self.status_kind = text, kind
        self.tray.title = (APP_TITLE + " · " + text)[:125]
        self.tray.update_menu()
        if self.settings_open:
            self.live_status.set(text)

    def poll(self):
        try:
            while True:
                action, *args = self.events.get_nowait()
                if action == "status" and not self.local_pause and not self.exiting:
                    self.set_status(*args)
                elif action == "settings":
                    self.open_settings()
                elif action == "pause":
                    self.toggle_pause()
                elif action == "open" and self.profile:
                    try:
                        os.startfile(self.profile["folder"])
                    except OSError as error:
                        self.set_status(str(error), "error")
                elif action == "exit":
                    self.begin_exit()
                elif action == "update":
                    if self.update_available:
                        if not self.update_installing and messagebox.askyesno(APP_NAME, f"{self.update_label} ({self.update_channel})? The app will restart.", parent=self.root):
                            self.install_update(self.update_available)
                    else:
                        self.check_for_updates(manual=True)
                elif action == "update_checked":
                    self.finish_update_check(*args)
                elif action == "update_downloaded":
                    self.finish_update_download(*args)
                elif action == "update_signal" and args[0] == self.update_channel:
                    self.check_for_updates()
                elif action == "diagnostics_ready":
                    self.finish_diagnostics(args[0])
                elif action == "sync_failure" and args[0] == pairing_id(self.profile):
                    self.last_sync_failure = args[1]
                elif action == "share_paths" and args[0] == pairing_id(self.profile):
                    self.live_share_paths = args[0], args[1]
                    if self.settings_open and args[0] == pairing_id(self.draft):
                        self.share_description.set(self.detected_share_label())
                elif action in ("paired", "pair_error"):
                    self.finish_pair(action, args[0])
        except queue.Empty:
            pass
        if not self.exiting and STOP_SIGNAL.is_file():
            with contextlib.suppress(OSError):
                STOP_SIGNAL.unlink()
            self.begin_exit()
        if self.exiting:
            if not self.worker_thread or not self.worker_thread.is_alive() or time.monotonic() >= self.exit_at:
                self.tray.stop()
                self.root.destroy()
                return
        else:
            self.refresh_worker()
        self.root.after(150, self.poll)

    def refresh_worker(self):
        if self.worker_thread and self.worker_thread.is_alive():
            return
        self.worker_thread = None
        if self.profile and not self.local_pause:
            self.stop_worker = threading.Event()
            self.worker_thread = threading.Thread(target=self.worker_entry, daemon=True)
            self.worker_thread.start()

    def worker_entry(self):
        profile = self.profile
        try:
            worker(profile, self.stop_worker, self.events)
        except WORKER_ERRORS as error:
            self.events.put(("sync_failure", pairing_id(profile), (time.monotonic(), describe_sync_failure(error))))
            self.events.put(("status", str(error), "error"))
            self.stop_worker.wait(12)
        except Exception as error:
            message = f"Windows sync worker stopped unexpectedly ({type(error).__name__})."
            self.events.put(("sync_failure", pairing_id(profile), (time.monotonic(), message)))
            self.events.put(("status", message, "error"))

    def toggle_pause(self):
        if not self.profile:
            return
        pause = not self.local_pause
        profile = {**self.profile, "paused": pause}
        try:
            save_profile(profile)
        except OSError as error:
            self.set_status(str(error), "error")
            return
        self.local_pause, self.profile = pause, profile
        if pause:
            self.stop_current_worker()
            self.set_status("Paused on this PC.")
        else:
            self.set_status("Connecting to FastDL…")
        self.tray.update_menu()

    def stop_current_worker(self):
        if self.stop_worker:
            self.stop_worker.set()

    def begin_exit(self):
        if self.exiting:
            return
        self.exiting = True
        self.update_watcher_stop.set()
        self.exit_at = time.monotonic() + 8
        self.root.withdraw()
        self.stop_current_worker()

    def hide_settings(self):
        self.settings_open = False
        self.root.withdraw()

    def open_settings(self):
        if self.exiting:
            return
        if not self.settings_open:
            self.settings_open = True
            self.show_form()
        self.root.deiconify()
        self.root.lift()

    def show_form(self):
        for child in self.root.winfo_children():
            child.destroy()
        pane = ttk.Frame(self.root, padding=18)
        pane.pack(fill="both", expand=True)
        pane.columnconfigure(0, weight=1)
        ttk.Label(pane, text=APP_TITLE, font=("Segoe UI", 16, "bold")).grid(row=0, columnspan=2, sticky="w")
        self.live_status = tk.StringVar(value=self.status)
        ttk.Label(pane, textvariable=self.live_status, wraplength=440).grid(row=1, columnspan=2, sticky="w", pady=(3, 12))

        self.pair_info = tk.StringVar(value=self.connection_label())
        ttk.Label(pane, textvariable=self.pair_info, wraplength=440).grid(row=2, columnspan=2, sticky="w")
        self.code = tk.StringVar()
        code = ttk.Entry(pane, textvariable=self.code, show="•")
        code.grid(row=3, column=0, sticky="ew", pady=(4, 12))
        self.pair_button = ttk.Button(pane, text="Pair", command=self.start_pair)
        self.pair_button.grid(row=3, column=1, sticky="ew", padx=(8, 0), pady=(4, 12))
        if self.pairing:
            self.pair_button.state(["disabled"])

        existing_folder = self.profile["folder"] if self.profile else ""
        if not existing_folder and FOLDER_CONFIG.is_file():
            with contextlib.suppress(OSError):
                existing_folder = FOLDER_CONFIG.read_text(encoding="utf-8")
        self.folder = tk.StringVar(value=existing_folder)
        ttk.Label(pane, text="Sync folder").grid(row=4, columnspan=2, sticky="w")
        ttk.Entry(pane, textvariable=self.folder).grid(row=5, column=0, sticky="ew", pady=(4, 8))
        ttk.Button(pane, text="Browse…", command=self.choose_folder).grid(row=5, column=1, sticky="ew", padx=(8, 0), pady=(4, 8))
        self.autostart = tk.BooleanVar(value=startup_enabled() if self.profile else True)
        ttk.Checkbutton(pane, text="Start when I sign in to Windows", variable=self.autostart).grid(row=6, columnspan=2, sticky="w")

        self.share_frame = ttk.Frame(pane)
        self.share_frame.grid(row=8, columnspan=2, sticky="ew", pady=(3, 2))
        self.share_frame.columnconfigure(0, weight=1)
        self.share_frame.grid_remove()
        ttk.Button(pane, text="SMB paths", command=self.toggle_shares).grid(row=7, column=0, sticky="w", pady=(8, 4))
        ttk.Button(pane, text="Diagnostics", command=self.open_diagnostics).grid(row=7, column=1, sticky="e", pady=(8, 4))
        self.show_share_fields()
        ttk.Label(pane, text=f"Installed channel: {APP_CHANNEL.title()} · Update channel").grid(row=10, column=0, sticky="w", pady=(12, 0))
        self.channel_choice = ttk.Combobox(pane, values=("Stable", "Beta"), state="readonly", width=10)
        self.channel_choice.set(self.update_channel.title())
        self.channel_choice.grid(row=10, column=1, sticky="e", pady=(12, 0))
        self.channel_choice.bind("<<ComboboxSelected>>", self.change_update_channel)
        ttk.Button(pane, text="Check for updates", command=lambda: self.check_for_updates(manual=True)).grid(row=11, column=1, sticky="e", pady=(8, 0))
        ttk.Button(pane, text="Save", command=self.save_settings).grid(row=9, column=1, sticky="e", pady=(10, 0))

    def change_update_channel(self, _event):
        if not self.update_installing:
            try:
                self.update_channel = update_preference(HOME, self.channel_choice.get().lower())
            except OSError:
                messagebox.showerror(APP_NAME, "Could not save the update channel.", parent=self.root)
            else:
                self.update_available = None
                self.check_for_updates()
        self.channel_choice.set(self.update_channel.title())

    def open_diagnostics(self):
        if self.diagnostics_window and self.diagnostics_window.winfo_exists():
            self.diagnostics_window.lift()
            return
        window = tk.Toplevel(self.root)
        self.diagnostics_window = window
        window.title("FastDL diagnostics")
        window.minsize(425, 290)
        pane = ttk.Frame(window, padding=12)
        pane.pack(fill="both", expand=True)
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(1, weight=1)
        self.diagnostics_status = tk.StringVar(value="Checking FastDL components…")
        ttk.Label(pane, textvariable=self.diagnostics_status).grid(row=0, columnspan=2, sticky="w")
        self.diagnostics_text = tk.Text(pane, wrap="word", height=12, width=65, padx=8, pady=8)
        scrollbar = ttk.Scrollbar(pane, orient="vertical", command=self.diagnostics_text.yview)
        self.diagnostics_text.configure(state="disabled", yscrollcommand=scrollbar.set)
        self.diagnostics_text.grid(row=1, column=0, sticky="nsew", pady=8)
        scrollbar.grid(row=1, column=1, sticky="ns", pady=8)
        self.diagnostics_copy = ttk.Button(pane, text="Copy report", command=self.copy_diagnostics)
        self.diagnostics_copy.grid(row=2, column=0, sticky="e")
        self.diagnostics_copy.state(["disabled"])
        if not self.diagnostics_running:
            self.diagnostics_running = True
            self.diagnostics_requests.put_nowait(self.folder.get().strip())

    def finish_diagnostics(self, report):
        self.diagnostics_running = False
        if not self.diagnostics_window or not self.diagnostics_window.winfo_exists():
            return
        self.diagnostics_text.configure(state="normal")
        self.diagnostics_text.delete("1.0", "end")
        self.diagnostics_text.insert("1.0", report)
        self.diagnostics_text.configure(state="disabled")
        self.diagnostics_status.set("Checks finished. Review the report before sharing.")
        self.diagnostics_copy.state(["!disabled"])

    def copy_diagnostics(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.diagnostics_text.get("1.0", "end-1c"))
        self.diagnostics_status.set("Report copied.")

    def recent_sync_failure(self):
        last = self.last_sync_failure
        return last if last and time.monotonic() - last[0] <= 1800 else None

    def recent_update_failure(self):
        last = self.last_update_failure
        return last if last and time.monotonic() - last[0] <= 1800 else None

    def detected_download_share(self):
        if self.live_share_paths and self.live_share_paths[0] == pairing_id(self.draft):
            paths = self.live_share_paths[1]
            return paths.get("downloads_share") or paths.get("primary_share")
        return (self.draft or {}).get("primary_share")

    def detected_share_label(self):
        found = self.detected_download_share()
        if self.live_share_paths and self.live_share_paths[0] == pairing_id(self.draft):
            detail = found or "No share reported by the router"
        else:
            detail = f"Saved: {found}" if found else "Waiting for live share discovery"
        return f"Downloads source (optional override) · {detail}"

    def connection_label(self):
        return (f"Paired with {self.draft['host']}. Paste a new code to change routers." if self.draft else
                "Paste a pairing code from FastDL Settings.")

    def toggle_shares(self):
        if self.share_frame.winfo_ismapped():
            self.share_frame.grid_remove()
        else:
            self.share_frame.grid()

    def show_share_fields(self):
        for child in self.share_frame.winfo_children():
            child.destroy()
        profile = self.draft or {}
        self.primary = tk.StringVar(value=profile.get("primary_override", ""))
        self.share_description = tk.StringVar(value=self.detected_share_label())
        ttk.Label(self.share_frame, textvariable=self.share_description, wraplength=420).grid(sticky="w")
        ttk.Entry(self.share_frame, textvariable=self.primary).grid(sticky="ew", pady=(3, 6))
        ttk.Button(self.share_frame, text="Open SMB in Explorer",
                   command=self.open_primary_share).grid(sticky="w", pady=(0, 6))
        self.archive_entries = {}
        detected_archives = profile.get("archive_shares", {})
        saved_overrides = profile.get("archive_overrides", {})
        for storage_id in dict.fromkeys((*detected_archives, *saved_overrides)):
            path = detected_archives.get(storage_id, "")
            variable = tk.StringVar(value=saved_overrides.get(storage_id, ""))
            self.archive_entries[storage_id] = variable
            label = f"Archive {storage_id[:8]} · {path or 'No share detected'}"
            ttk.Label(self.share_frame, text=label, wraplength=420).grid(sticky="w")
            ttk.Entry(self.share_frame, textvariable=variable).grid(sticky="ew", pady=(3, 6))

    def open_primary_share(self):
        try:
            profile = self.draft or {}
            path = check_share(self.primary.get()) or self.detected_download_share()
            if not path and profile.get("host"):
                path = "\\\\" + profile["host"]
            if not path:
                raise ValueError("Pair with FastDL or enter the SMB share path first.")
            os.startfile(path)
        except (OSError, ValueError) as error:
            messagebox.showerror(APP_NAME, str(error), parent=self.root)

    def choose_folder(self):
        chosen = filedialog.askdirectory(parent=self.root, title="Choose the FastDL sync folder", mustexist=True)
        if chosen:
            self.folder.set(chosen)

    def start_pair(self):
        if self.pairing:
            return
        code = self.code.get()
        self.pairing = True
        self.pair_info.set("Pairing with FastDL…")
        self.pair_button.state(["disabled"])

        def connect():
            try:
                self.events.put(("paired", pair_windows(code)))
            except (OSError, ValueError, http.client.HTTPException) as error:
                self.events.put(("pair_error", str(error)))

        threading.Thread(target=connect, daemon=True).start()

    def finish_pair(self, action, result):
        self.pairing = False
        if action == "paired":
            self.draft = result
            if self.settings_open:
                self.code.set("")
                self.show_share_fields()
        if self.settings_open:
            self.pair_button.state(["!disabled"])
            self.pair_info.set(self.connection_label() if action == "paired" else result)

    def save_settings(self):
        if self.pairing:
            return
        if not self.draft:
            messagebox.showinfo(APP_NAME, "Pair with FastDL first.", parent=self.root)
            return
        try:
            path = local_folder(self.folder.get().strip())
            primary = check_share(self.primary.get())
            archives = {key: check_share(value.get()) for key, value in self.archive_entries.items() if value.get().strip()}
            profile = {**self.draft, "folder": str(path), "paused": self.local_pause,
                       "primary_override": primary, "archive_overrides": archives}
            old_startup = startup_enabled()
            set_startup(self.autostart.get())
            try:
                save_profile(profile)
            except OSError:
                set_startup(old_startup)
                raise
        except (OSError, ValueError) as error:
            messagebox.showerror(APP_NAME, str(error), parent=self.root)
            return
        if pairing_id(profile) != pairing_id(self.profile):
            self.last_sync_failure = None
            self.live_share_paths = None
        self.profile = self.draft = profile
        self.stop_current_worker()
        self.set_status("Paused on this PC." if self.local_pause else "Connecting to FastDL…")
        self.tray.update_menu()
        self.hide_settings()


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--self-test":
        image = icon_image()
        valid_name = name_part("media") == "media"
        try:
            name_part("COM¹.txt")
        except ValueError:
            reserved_name_rejected = True
        else:
            reserved_name_rejected = False
        result = {"app": APP_NAME, "x64": sys.maxsize > 2**32, "icon": image.size,
                  "dpapi": protect(protect(b"test"), decrypt=True) == b"test",
                  "tray": pystray.Icon.__module__, "tk": tk.TkVersion,
                  "sync_filename_validation": valid_name and reserved_name_rejected}
        Path(sys.argv[2]).write_text(json.dumps(result), encoding="utf-8")
        return
    HOME.mkdir(exist_ok=True)
    with contextlib.suppress(OSError):
        STOP_SIGNAL.unlink()
    with (HOME / "client.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if "--startup" not in sys.argv:
                ctypes_message("FastDL Sync is already running. Exit it from the tray, or close the older FastDL console window.")
            return
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, APP_MUTEX_NAME)
        try:
            repair_stale_startup()
            root = tk.Tk()
            try:
                profile = read_profile()
            except (OSError, ValueError):
                profile = None
                root.withdraw()
                messagebox.showerror(APP_NAME, "Could not read the previous pairing. Pair with FastDL again.", parent=root)
            TrayApplication(root, profile, "--startup" in sys.argv)
            root.mainloop()
        finally:
            if mutex:
                ctypes.windll.kernel32.CloseHandle(mutex)


def ctypes_message(text):
    from ctypes import windll
    windll.user32.MessageBoxW(None, text, APP_NAME, 0x40)


if __name__ == "__main__":
    main()
