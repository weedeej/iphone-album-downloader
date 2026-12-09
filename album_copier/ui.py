"""Native Windows album picker. Only the Tk thread updates widgets."""

from __future__ import annotations

import os
import queue
import tempfile
import threading
import tkinter as tk
from collections import Counter
from pathlib import Path
from time import monotonic
from tkinter import filedialog, ttk

from .catalog import read_catalog
from .device import open_device
from .models import Album, DeviceDisconnectedError, DeviceError, UnsupportedCatalogError
from .transfer import CopyResult, Progress, copy_albums


def valid_destination(value: str) -> bool:
    path = Path(value)
    try:
        return path.is_absolute() and path.is_dir() and os.access(path, os.W_OK)
    except OSError:
        return False


def _byte_count(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} B" if unit == "B" else f"{value:,.1f} {unit}"
        value /= 1024


class AlbumPicker(ttk.Frame):
    """Scrollable native checkbuttons, including keyboard focus and scrolling."""

    def __init__(self, parent, on_change):
        super().__init__(parent, relief="solid", borderwidth=1)
        self.on_change = on_change
        self.variables: dict[str, tk.BooleanVar] = {}
        self.checks = []
        self.canvas = tk.Canvas(self, borderwidth=0, highlightthickness=0, background="white")
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.scroll = ttk.Scrollbar(self, command=self.canvas.yview)
        self.scroll.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.rows = ttk.Frame(self.canvas, style="Paper.TFrame")
        self.rows.columnconfigure(0, weight=1)
        self.window = self.canvas.create_window(0, 0, window=self.rows, anchor="nw")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.window, width=e.width))
        self.rows.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self._wheel(self.canvas)
        self._wheel(self.rows)

    def _wheel(self, widget):
        widget.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(
            -int(e.delta / 120) if abs(e.delta) >= 120 else (-1 if e.delta > 0 else 1), "units"))

    def _reveal(self, widget):
        top = self.canvas.canvasy(0)
        height = self.canvas.winfo_height()
        y = widget.winfo_y()
        bottom = y + widget.winfo_height()
        if y < top or bottom > top + height:
            self.canvas.yview_moveto((y if y < top else bottom - height) / max(1, self.rows.winfo_height()))

    def populate(self, albums: tuple[Album, ...], selected=(), empty=""):
        for child in self.rows.winfo_children():
            child.destroy()
        self.checks.clear()
        self.variables.clear()
        self.canvas.yview_moveto(0)
        if not albums:
            ttk.Label(self.rows, text=empty, style="Paper.TLabel", padding=14).grid(sticky="w")
            return
        names = Counter(a.name.casefold() for a in albums)
        paths = Counter((a.name.casefold(), a.parents) for a in albums)
        for i, album in enumerate(albums):
            key = album.name.casefold()
            text = album.name
            if names[key] > 1:
                parent = " / ".join(album.parents) or "Top level"
                text += f"   ·   {parent}"
                if paths[key, album.parents] > 1:
                    text += f"   ·   {album.id}"
            variable = tk.BooleanVar(self, album.id in selected)
            self.variables[album.id] = variable
            check = ttk.Checkbutton(self.rows, text=text, variable=variable, command=self.on_change,
                                    style="Album.TCheckbutton")
            check.grid(row=i, column=0, sticky="ew", padx=(8, 4), pady=1)
            check.bind("<FocusIn>", lambda e: self._reveal(e.widget))
            count = ttk.Label(self.rows, text=f"{len(album.assets):,}", style="Paper.TLabel")
            count.grid(row=i, column=1, sticky="e", padx=(0, 14))
            self._wheel(check)
            self._wheel(count)
            self.checks.append(check)

    def selection(self) -> set[str]:
        return {key for key, variable in self.variables.items() if variable.get()}

    def set_enabled(self, enabled):
        for widget in self.checks:
            widget.state(["!disabled" if enabled else "disabled"])


class CopierWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("iPhone Album Copier")
        root.geometry("760x610")
        root.minsize(580, 480)
        style = ttk.Style(root)
        style.configure("Device.TLabel", font=("Segoe UI", 17, "bold"))
        style.configure("Section.TLabel", font=("Segoe UI", 11, "bold"))
        style.configure("Paper.TFrame", background="white")
        style.configure("Paper.TLabel", background="white")
        style.configure("Album.TCheckbutton", background="white", padding=(3, 5))
        style.map("Album.TCheckbutton", background=[("active", "#edf3f8")])

        self.events = queue.SimpleQueue()
        self.cancel_event = threading.Event()
        self.busy = ""
        self.closing = False
        self.device_id: str | None = None
        self.albums: tuple[Album, ...] = ()
        self.selections: dict[str, set[str]] = {}
        self.retry_job: tuple[str, Path, frozenset[str]] | None = None
        self.destination = tk.StringVar(root)
        self.name = tk.StringVar(root, "iPhone")
        self.status = tk.StringVar(root)
        self.current = tk.StringVar(root)
        self.selection_text = tk.StringVar(root)

        body = ttk.Frame(root, padding=(20, 16))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        ttk.Label(body, textvariable=self.name, style="Device.TLabel").grid(row=0, column=0, sticky="w")
        self.refresh_button = ttk.Button(body, text="Refresh", command=self.refresh)
        self.refresh_button.grid(row=0, column=1, sticky="e")
        status_label = ttk.Label(body, textvariable=self.status, wraplength=650)
        status_label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(2, 14))
        heading = ttk.Frame(body)
        heading.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 5))
        ttk.Label(heading, text="Albums", style="Section.TLabel").pack(side="left")
        ttk.Label(heading, textvariable=self.selection_text, padding=(10, 0)).pack(side="left")
        ttk.Label(heading, text="Items", padding=(0, 0, 28, 0)).pack(side="right")
        self.picker = AlbumPicker(body, self._buttons)
        self.picker.grid(row=3, column=0, columnspan=2, sticky="nsew")
        ttk.Label(body, text="Destination", style="Section.TLabel").grid(row=4, column=0, sticky="w", pady=(12, 4))
        self.path_entry = ttk.Entry(body, textvariable=self.destination, state="readonly")
        self.path_entry.grid(row=5, column=0, sticky="ew")
        self.browse = ttk.Button(body, text="Browse…", command=self._browse)
        self.browse.grid(row=5, column=1, padx=(8, 0), sticky="ew")
        transfer = ttk.Frame(body)
        transfer.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(14, 0))
        transfer.columnconfigure(0, weight=1)
        current_label = ttk.Label(transfer, textvariable=self.current, wraplength=650)
        current_label.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        self.progress = ttk.Progressbar(transfer, maximum=1)
        self.progress.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(0, 10))
        self.copy_button = ttk.Button(transfer, text="Copy selected albums", command=self.copy)
        self.copy_button.grid(row=2, column=2, sticky="e")
        self.cancel_button = ttk.Button(transfer, text="Cancel", command=self.cancel)
        self.cancel_button.grid(row=2, column=1, padx=(0, 8))

        self.detail_frame = ttk.Frame(body)
        self.detail_frame.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.details = tk.Text(self.detail_frame, height=5, wrap="word", font="TkTextFont", state="disabled")
        self.details.pack(side="left", fill="both", expand=True)
        bar = ttk.Scrollbar(self.detail_frame, command=self.details.yview)
        bar.pack(side="right", fill="y")
        self.details.configure(yscrollcommand=bar.set)
        self.detail_frame.grid_remove()
        def wrap_status(event):
            width = max(event.width - 50, 200)
            current_label.configure(wraplength=width)
            status_label.configure(wraplength=width)

        body.bind("<Configure>", wrap_status)
        self.destination.trace_add("write", lambda *_: self._buttons())
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll_timer = root.after(50, self._drain)
        self.refresh()

    def _buttons(self):
        selection = self.picker.selection()
        if self.device_id:
            self.selections[self.device_id] = selection
        self.selection_text.set(f"{len(selection)} selected" if self.albums else "")
        destination = self.destination.get()
        resume = self.retry_job == (self.device_id, Path(destination), selection)
        self.copy_button.configure(text="Resume copy" if resume else "Copy selected albums")
        ready = not self.busy and self.device_id and selection and valid_destination(destination)
        self.copy_button.state(["!disabled" if ready else "disabled"])
        self.cancel_button.state(["!disabled" if self.busy == "copy" and not self.cancel_event.is_set() else "disabled"])
        for widget in (self.browse, self.refresh_button):
            widget.state(["disabled" if self.busy else "!disabled"])

    def _browse(self):
        value = filedialog.askdirectory(parent=self.root, title="Choose destination folder", mustexist=True,
                                        initialdir=self.destination.get() or None)
        if value:
            self.destination.set(os.path.normpath(value))

    def _start(self, action, work):
        self.busy = action
        self.cancel_event.clear()
        self.detail_frame.grid_remove()
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(16)
        self.picker.set_enabled(False)
        self._buttons()

        def run():
            try:
                self.events.put(("done", work()))
            except Exception as exc:
                self.events.put(("failed", exc))

        threading.Thread(target=run, name=f"iPhone {action}").start()

    def refresh(self):
        if self.busy:
            return
        self.device_id = None
        self.albums = ()
        self.name.set("iPhone")
        self.status.set("Connecting over USB…")
        self.current.set("")
        self.picker.populate((), empty="Reading albums…")

        def load():
            with open_device() as phone:
                self.events.put(("connected", phone.name))
                with tempfile.TemporaryDirectory(prefix="iphone-albums-") as directory:
                    albums = read_catalog(phone.snapshot_catalog(Path(directory)))
                return phone.id, albums

        self._start("refresh", load)

    def copy(self):
        selected = self.picker.selection()
        destination = self.destination.get()
        if self.busy or not self.device_id or not selected or not valid_destination(destination):
            self._buttons()
            return
        self.current.set("Checking originals and available space…")
        device_id, albums = self.device_id, self.albums
        self.retry_job = device_id, Path(destination), frozenset(selected)

        def transfer():
            last = 0.0
            phase = ""

            def progress(event: Progress):
                nonlocal last, phase
                now = monotonic()
                if now - last >= 0.08 or event.phase != phase:
                    self.events.put(("progress", event))
                    last, phase = now, event.phase

            with open_device(device_id) as phone:
                return copy_albums(phone, albums, selected, Path(destination), self.cancel_event, progress)

        self._start("copy", transfer)

    def cancel(self):
        self.cancel_event.set()
        self.current.set("Cancelling…")
        self._buttons()

    def close(self):
        if self.busy:
            self.closing = True
            self.cancel_event.set()
            self.current.set("Closing after the current USB operation…")
            self._buttons()
        else:
            self.root.after_cancel(self.poll_timer)
            self.root.destroy()

    def _progress(self, data: Progress):
        pieces = [data.phase, data.current_file]
        if data.active_files:
            pieces.append(f"{data.active_files:,} active")
        if data.total_bytes:
            pieces.append(f"{_byte_count(data.completed_bytes)} of {_byte_count(data.total_bytes)}")
            fraction = data.completed_bytes / data.total_bytes
        elif data.phase == "Copying":
            fraction = (data.completed + data.file_fraction) / max(data.total, 1)
        else:
            fraction = None
        self.current.set(" · ".join(filter(None, pieces)))
        if fraction is not None:
            if str(self.progress.cget("mode")) != "determinate":
                self.progress.stop()
            self.progress.configure(mode="determinate", value=min(max(0, fraction), 1))

    def _drain(self):
        while not self.events.empty():
            event, data = self.events.get()
            if event == "connected":
                self.name.set(data)
                self.status.set("Connected by USB · Reading Photos catalog…")
            elif event == "progress" and not self.cancel_event.is_set():
                self._progress(data)
            elif event in ("done", "failed"):
                action, self.busy = self.busy, ""
                self.progress.stop()
                self.progress.configure(mode="determinate", value=0)
                if self.closing:
                    self.root.destroy()
                    return
                if event == "failed":
                    self._failed(action, data)
                elif action == "refresh":
                    self.device_id, self.albums = data
                    selected = self.selections.get(self.device_id, set())
                    self.status.set("Connected by USB")
                    if self.retry_job and self.device_id != self.retry_job[0]:
                        selected = set()
                        self.status.set("Connected by USB · Reconnect the original iPhone to resume its copy.")
                    self.picker.populate(self.albums, selected, "No user-created albums found.")
                else:
                    self._report(data)
                self.picker.set_enabled(bool(self.device_id))
                self._buttons()
        self.poll_timer = self.root.after(50, self._drain)

    def _failed(self, action, error):
        if action == "refresh":
            self.status.set(f"Unsupported Photos catalog. {error}" if isinstance(error, UnsupportedCatalogError)
                            else str(error))
            self.picker.populate((), empty="Albums unavailable")
        else:
            labels = [f"{album.name} / {resource.filename}" for album in self.albums
                      if album.id in self.picker.selection() for asset in album.assets for resource in asset.resources]
            if isinstance(error, DeviceError):
                self.device_id = None
                self.status.set(str(error))
            self._report(CopyResult(copied=0, skipped=0, remaining=tuple(labels), cloud_only=(),
                                    cancelled=False, error=str(error),
                                    disconnected=isinstance(error, DeviceDisconnectedError)))

    def _report(self, result: CopyResult):
        completed = result.copied + result.skipped
        total = completed + len(result.remaining)
        self.progress.configure(value=completed / total if total else int(not result.error and not result.cancelled))
        if result.disconnected:
            self.device_id = None
            self.status.set("Connection lost · Reconnect the iPhone and click Refresh.")
        if result.cancelled:
            heading = "Cancelled"
        elif result.error or result.remaining:
            heading = "Copy incomplete"
        else:
            heading = "Copy complete"
        self.current.set(f"{heading} · {result.copied:,} copied · {result.skipped:,} identical · "
                         f"{len(result.remaining):,} remaining")
        if result.resumed_bytes:
            self.current.set(f"{self.current.get()} · {_byte_count(result.resumed_bytes)} resumed")
        if not result.remaining and not result.error and not result.cancelled:
            self.retry_job = None
        lines = []
        if result.error:
            lines.append(result.error)
        if result.remaining:
            lines.append("Resume with the same iPhone and destination to reuse verified files and saved partial transfers.")
        if result.cloud_only:
            lines.extend(["Download these originals in Photos on the iPhone, then click Refresh and retry.",
                          *result.cloud_only])
        other = set(result.cloud_only)
        remaining = [label for label in result.remaining if label not in other]
        if remaining:
            lines.extend(["Files remaining", *remaining])
        if lines:
            self.details.configure(state="normal")
            self.details.delete("1.0", "end")
            self.details.insert("end", "\n".join(lines))
            self.details.configure(state="disabled")
            self.detail_frame.grid()


def main():
    root = tk.Tk()
    CopierWindow(root)
    root.mainloop()
