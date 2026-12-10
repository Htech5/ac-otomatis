import csv
import os
import tkinter as tk
from bisect import bisect_left
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from queue import Empty, Queue
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from time import monotonic
from tkinter import filedialog, simpledialog, ttk

import matplotlib.dates as mdates
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.ticker import AutoMinorLocator, MaxNLocator
from serial.tools import list_ports

from logger_data import ANEMOMETER, BAUD_RATE, DHT22, DS18B20, PZEM, JsonLog, record_serial


LOG_DIR = Path(__file__).resolve().parent / "data_logger"
WINDOWS = {"1 menit": 60, "5 menit": 300, "15 menit": 900, "1 jam": 3600}
TABLE_LIMIT = 250
HISTORY_LIMIT = 7200
PORT_SCAN_MS = 2000
BG, SURFACE, HEADER = "#d4d0c8", "#ffffff", "#14336d"
TEXT, MUTED, BORDER = "#171714", "#494944", "#8b887e"
ERROR = "#8e271e"
UI_FONT = ("Tahoma", 10)
MONO_FONT = ("Consolas", 10)
SERIES = ("#0e438f", "#a23224", "#166545", "#6d3886", "#7c4615", "#32606c")

# Anemometer and DHT22 use the same channel order in the ESP32 DATA frame.
POSITION_LABELS = ("Atas 1", "Atas 2", "Bawah 1", "Bawah 2")
PZEM_LABELS = (
    ("Tegangan", "V", 1), ("Arus", "A", 3), ("Daya aktif", "W", 1),
    ("Energi", "kWh", 3), ("Frekuensi", "Hz", 1), ("Faktor daya", "PF", 2),
)
GROUPS = {
    "Anemometer": (
        ("Kecepatan angin", "m/s", ANEMOMETER[1::2], POSITION_LABELS),
        ("Tegangan sensor", "V", ANEMOMETER[::2], POSITION_LABELS),
    ),
    "DHT22": (
        ("Suhu udara", "°C", DHT22[::2], POSITION_LABELS),
        ("Kelembapan relatif", "%RH", DHT22[1::2], POSITION_LABELS),
    ),
    "DS18B20": (("Suhu sensor", "°C", DS18B20, ("DS1", "DS2", "DS3", "DS4")),),
    "PZEM": tuple((label, unit, (key,), (label,)) for key, (label, unit, _) in zip(PZEM, PZEM_LABELS)),
}
TABLE_FIELDS = {
    "Anemometer": tuple(
        (key, f"Anemometer {POSITION_LABELS[index // 2]} ({'V' if index % 2 == 0 else 'm/s'})",
         3 if index % 2 == 0 else 2)
        for index, key in enumerate(ANEMOMETER)
    ),
    "DHT22": tuple(
        (key, f"DHT22 {POSITION_LABELS[index // 2]} ({'°C' if index % 2 == 0 else '%RH'})", 1)
        for index, key in enumerate(DHT22)
    ),
    "DS18B20": tuple((key, f"{key.upper()} (°C)", 2) for key in DS18B20),
    "PZEM": tuple((key, f"PZEM {label.lower()} ({unit})", digits)
                  for key, (label, unit, digits) in zip(PZEM, PZEM_LABELS)),
}
LOG_FIELDS = tuple(field for group in GROUPS for field in TABLE_FIELDS[group])
LOG_HEADERS = ("Timestamp", "COM", "Uptime (ms)") + tuple(label for _, label, _ in LOG_FIELDS)


def display_value(value, digits):
    return "—" if value is None else f"{value:.{digits}f}"


@contextmanager
def export_target(path):
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        pending = Path(stream.name)
    try:
        yield pending
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def write_csv(path, readings):
    with export_target(path) as pending, pending.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(LOG_HEADERS)
        for reading in readings:
            values = [reading.sensors.get(key) for key, _, _ in LOG_FIELDS]
            writer.writerow([reading.timestamp, reading.port, reading.millis, *values])


def write_xlsx(path, readings):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.utils import get_column_letter

    workbook = Workbook(write_only=True)
    sheet_size = 1_048_575
    with export_target(path) as pending:
        for start in range(0, len(readings), sheet_size):
            sheet = workbook.create_sheet(f"Log {start // sheet_size + 1}")
            sheet.freeze_panes = "D2"
            for i, label in enumerate(LOG_HEADERS, start=1):
                sheet.column_dimensions[get_column_letter(i)].width = 33 if i == 1 else max(10, len(label) + 2)
            sheet.append(LOG_HEADERS)
            for reading in islice(readings, start, start + sheet_size):
                port = WriteOnlyCell(sheet, value=reading.port)
                port.data_type = "s"
                values = [reading.sensors.get(key) for key, _, _ in LOG_FIELDS]
                sheet.append([reading.timestamp, port, reading.millis, *values])
        workbook.save(pending)


def write_pdf(path, readings):
    page_rows = 40
    pages = (len(readings) + page_rows - 1) // page_rows
    labels = ["Timestamp (ISO 8601)", "COM", "Uptime\n(ms)"]
    for group, entries in TABLE_FIELDS.items():
        for _, heading, _ in entries:
            name, units = heading.removeprefix(group + " ").rsplit(" (", 1)
            if group == "PZEM":
                name = name.capitalize().replace(" ", "\n")
            labels.append(f"{name}\n({units}")
    weights = [4.8, 1.1, 1.5] + [1.27] * (len(ANEMOMETER) + len(DHT22)) + [1] * len(DS18B20) + [1.43] * len(PZEM)
    total_width = sum(weights)
    widths = [weight / total_width for weight in weights]
    with export_target(path) as pending, PdfPages(pending, metadata={"Title": "Log pembacaan ESP32"}) as pdf:
        for page_number, start in enumerate(range(0, len(readings), page_rows), start=1):
            chunk = readings[start:start + page_rows]
            figure = Figure(figsize=(16.54, 11.69))
            figure.text(0.035, 0.945, "Log pembacaan ESP32", fontsize=18, weight="bold", color=HEADER)
            figure.text(0.965, 0.945, f"Halaman {page_number} dari {pages}  ·  {len(readings)} pembacaan",
                        ha="right", fontsize=10, color=TEXT)
            axes = figure.add_axes((0.035, 0.07, 0.93, 0.80))
            axes.set_axis_off()
            column = 3
            for group, entries in TABLE_FIELDS.items():
                center = sum(widths[:column]) + sum(widths[column:column + len(entries)]) / 2
                axes.text(center, 1.022, group, ha="center", fontsize=9, weight="bold", color=HEADER)
                column += len(entries)
            rows = []
            for reading in chunk:
                values = [display_value(reading.sensors.get(key), digits) for key, _, digits in LOG_FIELDS]
                rows.append([reading.timestamp, reading.port, reading.millis, *values])
            height = (len(rows) + 2) / (page_rows + 2)
            table = axes.table(cellText=rows, colLabels=labels, colWidths=widths, bbox=(0, 1 - height, 1, height))
            table.auto_set_font_size(False)
            table.set_fontsize(7)
            for (row, col), cell in table.get_celld().items():
                cell.PAD = 0.045
                cell.set_linewidth(0.35)
                cell.set_edgecolor("#b0aca4")
                if row == 0:
                    cell.set_facecolor("#e8e5de")
                    cell.set_height(cell.get_height() * 2)
                    cell.set_text_props(weight="bold", fontsize=6.5)
                else:
                    cell.set_facecolor(SURFACE if row % 2 else "#f5f3ee")
                    cell.set_text_props(fontfamily="monospace", ha="left" if col == 0 else "right")
            pdf.savefig(figure)


def export_range(start_date, start_time, end_date, end_time):
    pattern = "%Y-%m-%d %H:%M"
    start = datetime.strptime(f"{start_date} {start_time}", pattern + (":%S" if start_time.count(":") == 2 else ""))
    end_has_seconds = end_time.count(":") == 2
    end = datetime.strptime(f"{end_date} {end_time}", pattern + (":%S" if end_has_seconds else ""))
    end += timedelta(seconds=1) if end_has_seconds else timedelta(minutes=1)
    if start >= end:
        raise ValueError("Tanggal dan jam akhir harus sama dengan atau setelah awal.")
    return start.astimezone(), end.astimezone()


class ExportRangeDialog(simpledialog.Dialog):
    def __init__(self, parent, format_name, dates, rows):
        self.dates = dates
        first = rows[-1].received.astimezone()
        last = rows[0].received.astimezone()
        self.defaults = (first.strftime("%Y-%m-%d"), first.strftime("%H:%M:%S"),
                         last.strftime("%Y-%m-%d"), last.strftime("%H:%M:%S"))
        super().__init__(parent, title=f"Rentang ekspor {format_name}")

    def body(self, master):
        self.configure(background=BG)
        master.configure(background=BG)
        ttk.Label(master, text="Waktu lokal. Tanggal YYYY-MM-DD, jam HH:MM atau HH:MM:SS.",
                  padding=(0, 4, 0, 8)).grid(row=0, column=0, columnspan=3, sticky="w")
        self.inputs = []
        for row, (label, index) in enumerate((("Mulai", 0), ("Sampai", 2)), start=1):
            ttk.Label(master, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
            day = ttk.Combobox(master, values=self.dates, width=13)
            day.grid(row=row, column=1, sticky="w", padx=(0, 8), pady=4)
            day.set(self.defaults[index])
            clock = ttk.Entry(master, width=11)
            clock.grid(row=row, column=2, sticky="w", pady=4)
            clock.insert(0, self.defaults[index + 1])
            self.inputs.extend((day, clock))
        self.error = ttk.Label(master, foreground=ERROR, wraplength=400)
        self.error.grid(row=3, column=0, columnspan=3, sticky="w")
        return self.inputs[0]

    def buttonbox(self):
        bar = ttk.Frame(self, padding=(0, 0, 0, 8))
        ttk.Button(bar, text="Lanjut", command=self.ok).pack(side="left", padx=4)
        ttk.Button(bar, text="Batal", command=self.cancel).pack(side="left", padx=4)
        bar.pack()
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    def validate(self):
        try:
            self.result = export_range(*(field.get().strip() for field in self.inputs))
        except (ValueError, OverflowError):
            self.error.configure(text="Periksa tanggal dan jam. Waktu akhir harus sama dengan atau setelah awal.")
            return False
        return True


class SensorPlot:
    def __init__(self, parent, group, probe):
        self.figure = Figure(figsize=(10, 3.4), dpi=100, facecolor=SURFACE)
        self.canvas = FigureCanvasTkAgg(self.figure, master=parent)
        widget = self.canvas.get_tk_widget()
        widget.configure(width=1, height=1, highlightthickness=0)
        widget.pack(fill="both", expand=True)
        self.canvas.mpl_connect("draw_event", self.on_draw)
        self.canvas.mpl_connect("resize_event", self.fit_layout)
        self.canvas.mpl_connect("motion_notify_event", self.on_move)
        self.canvas.mpl_connect("figure_leave_event", self.on_leave)
        self.probe = probe
        self.zone = datetime.now().astimezone().tzinfo
        self.group = group
        self.seconds = 300
        self.axes = []
        self.lines = []
        self.guides = []
        self.times = []
        self.readings = []
        self.background = None
        self.index = None
        self.cursor_time = None
        self.configure()

    def configure(self):
        charts = GROUPS[self.group]
        columns = 3 if self.group == "PZEM" else 1
        axes = self.figure.subplots(len(charts) // columns, columns, sharex=True, squeeze=False)
        for index, (ax, chart) in enumerate(zip(axes.flat, charts)):
            title, unit, keys, labels = chart
            ax.set_title(title, loc="left", color=TEXT, fontsize=10, fontweight="bold", pad=7)
            ax.set_ylabel(unit, color=MUTED, fontsize=9, labelpad=6)
            ax.set_facecolor("#faf9f5")
            ax.set_axisbelow(True)
            ax.grid(which="major", color="#d7d4ca", linewidth=0.7)
            ax.grid(axis="y", which="minor", color="#eae7df", linewidth=0.5)
            ax.tick_params(colors=MUTED, labelsize=8, length=3, pad=4)
            ax.tick_params(axis="y", which="minor", length=2, color=BORDER)
            ax.yaxis.set_minor_locator(AutoMinorLocator(2))
            ax.yaxis.get_offset_text().set_color(MUTED)
            ax.yaxis.get_offset_text().set_fontsize(8)
            for spine in ax.spines.values():
                spine.set_color(BORDER)
            series = []
            for channel, label in enumerate(labels):
                color = SERIES[index] if columns == 3 else SERIES[channel]
                line, = ax.plot([], [], label=label, color=color, linewidth=1.35, markersize=3)
                series.append(line)
            if len(labels) > 1:
                ax.legend(loc="lower right", bbox_to_anchor=(1, 1), frameon=False, fontsize=8,
                          ncol=len(labels), labelcolor=TEXT, handlelength=1.6, borderaxespad=0.35)
            self.axes.append(ax)
            self.lines.append(series)
            guide = ax.axvline(0, visible=False, color=HEADER, linestyle="--", linewidth=0.8, animated=True)
            self.guides.append(guide)
        self.figure.text(0.976, 0.025, "Waktu penerimaan lokal", ha="right", color=MUTED, fontsize=8)
        self.fit_layout()

    def fit_layout(self, _event=None):
        if not self.axes:
            return
        width, height = self.figure.bbox.size
        pzem = self.group == "PZEM"
        self.figure.subplots_adjust(left=0.082 if pzem else 0.074, right=0.976,
                                    bottom=min(0.23, 42 / height), top=max(0.75, 1 - 30 / height),
                                    wspace=0.39, hspace=0.60 if height < 260 else 0.52)
        narrow = pzem and width < 1070
        if self.seconds == 60:
            interval = 20 if narrow else 10
            locator = mdates.SecondLocator(bysecond=range(0, 60, interval), tz=self.zone)
            tick_format = "%H:%M:%S"
        else:
            intervals = {300: 1, 900: 5 if narrow else 3, 3600: 15 if narrow else 10}
            locator = mdates.MinuteLocator(byminute=range(0, 60, intervals[self.seconds]), tz=self.zone)
            tick_format = "%H:%M"
        self.axes[0].xaxis.set_major_locator(locator)
        self.axes[0].xaxis.set_major_formatter(mdates.DateFormatter(tick_format, tz=self.zone))
        for ax in self.axes:
            ax.yaxis.set_major_locator(MaxNLocator(nbins=3 if height < 260 else 4, min_n_ticks=3))

    def update(self, records, seconds):
        range_changed = seconds != self.seconds
        self.seconds = seconds
        if range_changed:
            self.fit_layout()
        self.background = None
        self.index = None
        for guide in self.guides:
            guide.set_visible(False)
        self.readings = []
        self.times = []
        ordered = sorted(((reading.received, reading) for reading in records), key=lambda item: item[0])
        end = ordered[-1][0] if ordered else datetime.now().astimezone()
        start = end - timedelta(seconds=seconds)
        visible = [(received, reading) for received, reading in ordered if received >= start]
        if visible:
            received_times, self.readings = zip(*visible)
            self.times = mdates.date2num(received_times).tolist()
        chart_times = []
        chart_rows = []
        previous = None
        for moment, reading in zip(self.times, self.readings):
            if previous and (reading.port != previous.port or reading.millis < previous.millis
                             or (moment - chart_times[-1]) * 86400 > 3.5):
                chart_times.append(moment)
                chart_rows.append({})
            chart_times.append(moment)
            chart_rows.append(reading.sensors)
            previous = reading
        self.axes[0].set_xlim(mdates.date2num(start), mdates.date2num(end + timedelta(seconds=seconds * 0.012)))
        for ax, lines, (_, _, keys, _) in zip(self.axes, self.lines, GROUPS[self.group]):
            for key, line in zip(keys, lines):
                values = [row.get(key) for row in chart_rows]
                line.set_data(chart_times, [float("nan") if value is None else value for value in values])
                line.set_marker("." if len(values) <= 180 or sum(value is not None for value in values) <= 1 else "None")
            ax.relim(visible_only=True)
            if any(row.get(key) is not None for row in chart_rows for key in keys):
                ax.set_autoscaley_on(True)
                ax.autoscale_view(scalex=False)
            else:
                ax.set_ylim(-0.05, 1.05)
        if self.cursor_time is not None and self.times:
            self.index = self.nearest(self.cursor_time)
            self.show_reading(self.readings[self.index], "Kursor")
        else:
            self.show_latest()
        self.canvas.draw_idle()

    def show_latest(self):
        if self.readings:
            self.show_reading(self.readings[-1], "Terakhir")
        else:
            self.probe.set("Belum ada pembacaan.")

    def show_reading(self, reading, title):
        if self.group == "PZEM":
            values = [f"{label} {display_value(reading.sensors.get(key), digits)} {unit}"
                      for key, (label, unit, digits) in zip(PZEM, PZEM_LABELS)]
        elif self.group == "DS18B20":
            values = [f"{key.upper()}  {display_value(reading.sensors.get(key), digits)} °C"
                      for key, _, digits in TABLE_FIELDS[self.group]]
        else:
            entries = TABLE_FIELDS[self.group]
            values = []
            for i, position in enumerate(POSITION_LABELS):
                pair = [f"{display_value(reading.sensors.get(key), digits)} {label.split(' (')[1][:-1]}"
                        for key, label, digits in entries[2 * i:2 * i + 2]]
                if self.group == "Anemometer":
                    pair.reverse()
                values.append(f"{position}  {' / '.join(pair)}")
        local = reading.received.astimezone().strftime("%H:%M:%S.%f")[:-3]
        self.probe.set(f"{title} {local}  ·  " + "  |  ".join(values))

    def on_draw(self, event):
        if event.canvas.is_saving():
            return
        self.background = self.canvas.copy_from_bbox(self.figure.bbox)
        if self.index is not None:
            self.draw_guides()

    def on_move(self, event):
        if event.inaxes not in self.axes or event.xdata is None or not self.times:
            self.on_leave(event)
            return
        self.cursor_time = event.xdata
        index = self.nearest(event.xdata)
        if index == self.index or self.background is None:
            return
        self.index = index
        self.show_reading(self.readings[index], "Kursor")
        self.draw_guides()
        self.canvas.blit(self.figure.bbox)

    def nearest(self, moment):
        index = bisect_left(self.times, moment)
        if index == len(self.times) or (index and moment - self.times[index - 1] <= self.times[index] - moment):
            return index - 1
        return index

    def draw_guides(self):
        self.canvas.restore_region(self.background)
        for guide, ax in zip(self.guides, self.axes):
            guide.set_xdata([self.times[self.index]] * 2)
            guide.set_visible(True)
            ax.draw_artist(guide)
            guide.set_visible(False)

    def on_leave(self, _event):
        self.cursor_time = None
        if self.index is not None:
            self.index = None
            self.show_latest()
            if self.background is not None:
                self.canvas.restore_region(self.background)
                self.canvas.blit(self.figure.bbox)
            self.canvas.draw_idle()


class LoggerApp:
    def __init__(self, root, log_dir=LOG_DIR):
        self.root = root
        self.log_dir = log_dir
        self.events = Queue()
        self.worker = None
        self.export_worker = None
        self.history_stream = None
        self.history_next = None
        self.history_pages = []
        self.history_page = 0
        self.history_unreadable = 0
        self.stop_event = None
        self.closing = False
        self.session_count = 0
        self.invalid = 0
        self.last_rx = None
        self.connected = None
        self.device_error = False
        self.failed = False
        self.previous_port = ""
        self.detected_ports = ()
        self.auto_port = ""
        self.port_scan = None
        self.port = tk.StringVar()
        self.window = tk.StringVar(value="5 menit")
        self.summary = tk.StringVar()
        self.table_caption = tk.StringVar()
        self.configure_window()
        self.build_ui()
        try:
            recent, unreadable = JsonLog(log_dir).recent(max(WINDOWS.values()), HISTORY_LIMIT, minimum=TABLE_LIMIT + 1)
        except OSError as error:
            recent, unreadable = [], 0
            self.set_status(f"Riwayat gagal dibuka. {error}", "error")
        self.records = deque(recent, maxlen=HISTORY_LIMIT)
        if unreadable:
            self.set_status(f"{unreadable} berkas riwayat tidak terbaca. Periksa folder log.", "error")
        self.refresh_ports()
        self.render_table()
        self.update_summary()
        self.redraw()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.event_poll = self.root.after(100, self.poll)

    def configure_window(self):
        self.root.title("Data Logger ESP32")
        width = min(1320, self.root.winfo_screenwidth() - 60)
        height = min(870, self.root.winfo_screenheight() - 100)
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(780, 480)
        self.root.configure(background=BG)
        self.root.option_add("*Font", UI_FONT)
        style = ttk.Style(self.root)
        style.theme_use("winnative")
        style.configure(".", font=UI_FONT, background=BG, foreground=TEXT)
        style.configure("TFrame", background=BG)
        style.configure("TLabelframe", background=BG)
        style.configure("TLabelframe.Label", background=BG, foreground=HEADER, font=(*UI_FONT, "bold"))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("TButton", padding=(8, 4))
        style.configure("Treeview", font=MONO_FONT, rowheight=25, background=SURFACE, fieldbackground=SURFACE)
        style.configure("Treeview.Heading", font=(*UI_FONT, "bold"), padding=(6, 4))
        style.map("Treeview", background=[("selected", HEADER)], foreground=[("selected", SURFACE)])

    def build_ui(self):
        header = tk.Frame(self.root, background=HEADER, padx=10, pady=4)
        header.pack(fill="x", padx=4, pady=(4, 0))
        tk.Label(header, text="Koneksi serial ESP32", background=HEADER, foreground=SURFACE,
                 font=(*UI_FONT, "bold")).pack(side="left")
        self.header_status = tk.Label(header, background=HEADER, font=(*UI_FONT, "bold"))
        self.header_status.pack(side="right")
        toolbar = tk.Frame(self.root, bg=BG, bd=2, relief="groove", padx=10, pady=8)
        toolbar.pack(fill="x", padx=4, pady=(0, 5))
        ttk.Label(toolbar, text="Port COM").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.port_box = ttk.Combobox(toolbar, textvariable=self.port, width=10)
        self.port_box.grid(row=0, column=1, sticky="w", padx=(0, 8))
        self.port_box.bind("<Return>", lambda _event: self.start())
        self.port_box.bind("<<ComboboxSelected>>", lambda _event: setattr(self, "auto_port", None))
        self.start_button = ttk.Button(toolbar, text="Mulai baca", command=self.start)
        self.start_button.grid(row=0, column=2, padx=(0, 6))
        self.stop_button = ttk.Button(toolbar, text="Berhenti", command=self.stop, state="disabled")
        self.stop_button.grid(row=0, column=3)
        ttk.Label(toolbar, text=f"{BAUD_RATE} baud · 8N1", style="Muted.TLabel").grid(
            row=0, column=4, sticky="w", padx=10)
        toolbar.columnconfigure(4, weight=1)
        ttk.Label(toolbar, text="Rentang grafik").grid(row=0, column=5, sticky="e", padx=(0, 8))
        time_box = ttk.Combobox(toolbar, textvariable=self.window, values=tuple(WINDOWS), state="readonly", width=9)
        time_box.grid(row=0, column=6, sticky="e")
        time_box.bind("<<ComboboxSelected>>", lambda _event: self.redraw())
        self.scan_status = ttk.Label(toolbar, style="Muted.TLabel")
        self.scan_status.grid(row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))
        ttk.Button(toolbar, text="Grafik", command=self.show_charts).grid(row=1, column=5, sticky="e", pady=(6, 0))
        ttk.Button(toolbar, text="Tabel log", command=self.show_table).grid(
            row=1, column=6, sticky="e", padx=(6, 0), pady=(6, 0))

        footer = tk.Frame(self.root, background=BG)
        footer.pack(side="bottom", fill="x", padx=4, pady=4)
        tk.Label(footer, textvariable=self.summary, font=MONO_FONT, bg=BG, fg=TEXT, relief="sunken", bd=1,
                 padx=6, pady=3).pack(side="right", padx=(4, 0), fill="y")
        self.status = tk.Label(footer, bg=BG, anchor="w", justify="left", relief="sunken", bd=1, padx=6, pady=3)
        self.status.pack(side="left", fill="x", expand=True)
        self.status.bind("<Configure>", lambda event: self.status.configure(wraplength=max(200, event.width - 16)))
        self.set_status("Pilih atau ketik port COM, lalu klik Mulai baca.", "idle")

        viewport = tk.Frame(self.root, background=BG, relief="sunken", bd=2)
        viewport.pack(fill="both", expand=True, padx=4)
        self.page = tk.Canvas(viewport, background=BG, highlightthickness=0, takefocus=True)
        scrollbar = ttk.Scrollbar(viewport, orient="vertical", command=self.page.yview)
        self.page.configure(yscrollcommand=lambda first, last: self.update_page_scroll(scrollbar, first, last))
        scrollbar.pack(side="right", fill="y")
        self.page.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.page, padding=(8, 4, 8, 8))
        page_window = self.page.create_window(0, 0, window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda _event: self.page.configure(scrollregion=self.page.bbox(page_window)))
        self.page.bind("<Configure>", lambda event: self.page.itemconfigure(page_window, width=event.width))
        self.page.bind("<Prior>", lambda _event: self.scroll_view(-1, "pages"))
        self.page.bind("<Next>", lambda _event: self.scroll_view(1, "pages"))
        self.page.bind("<Home>", lambda _event: self.show_charts())
        self.page.bind("<End>", lambda _event: self.show_table())
        self.root.bind("<MouseWheel>", self.scroll_page, add="+")

        self.plots = {}
        self.dirty_plots = set()
        for group, height in (("Anemometer", 332), ("DHT22", 332), ("DS18B20", 242), ("PZEM", 376)):
            section = ttk.LabelFrame(self.body, text=group, padding=7)
            section.pack(fill="x", pady=(0, 8))
            panel = tk.Frame(section, background=SURFACE, height=height, bd=2, relief="sunken")
            panel.pack(fill="x")
            panel.pack_propagate(False)
            probe = tk.StringVar()
            readout = tk.Label(panel, textvariable=probe, anchor="w", justify="left", padx=8, height=2,
                               font=("Consolas", 9), background="#e9e6dc", foreground=TEXT)
            readout.pack(side="bottom", fill="x")
            panel.bind("<Configure>", lambda event, label=readout: label.configure(wraplength=max(200, event.width - 22)))
            self.plots[section] = SensorPlot(panel, group, probe)

        self.table_section = ttk.LabelFrame(self.body, text="Tabel log gabungan", padding=7)
        self.table_section.pack(fill="x")
        export_bar = ttk.Frame(self.table_section, padding=(0, 0, 0, 5))
        export_bar.pack(fill="x")
        self.export_buttons = []
        for name, extension, writer in (("PDF", "pdf", write_pdf), ("Excel", "xlsx", write_xlsx), ("CSV", "csv", write_csv)):
            button = ttk.Button(export_bar, text=f"Ekspor {name}",
                                command=lambda n=name, ext=extension, w=writer: self.export(n, ext, w))
            button.pack(side="left", padx=(0, 6))
            self.export_buttons.append(button)
        ttk.Button(export_bar, text="Buka folder log", command=self.open_directory).pack(side="right")
        self.table_controls = ttk.Frame(self.table_section, padding=(0, 0, 0, 6))
        self.table_controls.pack(fill="x")
        self.newer_button = ttk.Button(self.table_controls, text="Lebih baru", command=self.show_newer)
        self.newer_button.pack(side="left", padx=(0, 6))
        self.older_button = ttk.Button(self.table_controls, text="Lebih lama", command=self.show_older)
        self.older_button.pack(side="left", padx=(0, 8))
        ttk.Label(self.table_controls, textvariable=self.table_caption, style="Muted.TLabel").pack(side="left")
        ttk.Label(self.table_controls, text="Geser ke kanan untuk kolom lain.",
                  style="Muted.TLabel").pack(side="right")
        self.export_result = ttk.Label(self.table_section, style="Muted.TLabel", justify="left")
        self.table_section.bind("<Configure>", lambda event: self.export_result.configure(wraplength=event.width - 24))
        table_frame = tk.Frame(self.table_section, background=BG, bd=2, relief="sunken")
        table_frame.pack(fill="x")
        columns = ("timestamp", "port", "millis") + tuple(key for key, _, _ in LOG_FIELDS)
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", height=9)
        for index, (key, label) in enumerate(zip(columns, LOG_HEADERS)):
            width = (205, 68, 105)[index] if index < 3 else max(96, len(label) * 8 + 18)
            align = ("w", "center", "e")[index] if index < 3 else "e"
            self.table.heading(key, text=label, anchor=align)
            self.table.column(key, width=width, minwidth=width, anchor=align, stretch=False)
        vertical = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        table_frame.columnconfigure(0, weight=1)
        self.table.tag_configure("alternate", background="#f2f0e9")
        self.table.bind("<MouseWheel>", self.scroll_page)
        self.root.bind("<FocusIn>", self.reveal_table_focus, add="+")

    def refresh_ports(self):
        try:
            devices = tuple(port.device for port in sorted(list_ports.comports()))
        except OSError:
            self.scan_status.configure(text="Pindai otomatis · gagal membaca daftar port, mencoba lagi…")
        else:
            if devices != self.detected_ports:
                self.port_box.configure(values=devices)
                self.detected_ports = devices
            self.scan_status.configure(text=f"Pindai otomatis · {len(devices)} port terdeteksi" if devices
                                       else "Pindai otomatis · belum ada port COM")
            selected = self.port.get().strip()
            auto_select = not selected or (selected == self.auto_port and selected not in devices)
            focus_path = str(self.root.tk.call("focus"))
            editing = focus_path == str(self.port_box) or focus_path.startswith(f"{self.port_box}.")
            if self.worker is None and not editing and auto_select:
                self.auto_port = devices[0] if devices else ""
                if selected != self.auto_port:
                    self.port.set(self.auto_port)
        self.port_scan = self.root.after(PORT_SCAN_MS, self.refresh_ports)

    def scroll_view(self, steps, mode):
        self.page.yview_scroll(steps, mode)
        return "break"

    def update_page_scroll(self, scrollbar, first, last):
        scrollbar.set(first, last)
        self.redraw_visible_plots()

    def scroll_page(self, event):
        if event.delta == 0:
            return None
        steps = max(1, abs(event.delta) // 120) * (-1 if event.delta > 0 else 1)
        if event.widget is self.table:
            first, last = self.table.yview()
            if (steps < 0 and first > 0) or (steps > 0 and last < 1):
                self.table.yview_scroll(steps * 3, "units")
                return "break"
        return self.scroll_view(steps, "units")

    def show_charts(self):
        self.page.yview_moveto(0)

    def show_table(self):
        self.page.yview_moveto(self.table_section.winfo_y() / self.body.winfo_height())

    def reveal_table_focus(self, event):
        if str(event.widget).startswith(f"{self.table_section}."):
            y = event.widget.winfo_rooty() - self.page.winfo_rooty()
            if not 0 <= y < self.page.winfo_height():
                self.show_table()

    def set_status(self, message, state):
        titles = {"idle": "Siap", "waiting": "Menunggu data", "live": "Merekam", "error": "Periksa perangkat / log", "stop": "Berhenti", "closing": "Menutup"}
        colors = {"live": "#b1efcb", "error": "#ffcfbd", "waiting": "#f9e2a8"}
        self.header_status.configure(text=titles[state], foreground=colors.get(state, SURFACE))
        self.status.configure(text=message, foreground=ERROR if state == "error" else MUTED)

    def start(self):
        if self.worker is not None or self.closing:
            return
        port = self.port.get().strip().upper()
        if not port.startswith("COM") or not port[3:].isascii() or not port[3:].isdigit() or int(port[3:]) < 1:
            self.set_status("Masukkan port Windows yang valid, misalnya COM3.", "error")
            self.port_box.focus_set()
            return
        self.port.set(port)
        self.previous_port = port
        self.failed = self.device_error = False
        self.last_rx = self.connected = None
        self.session_count = self.invalid = 0
        self.set_status(f"Membuka {port}…", "waiting")
        self.start_button.state(["disabled"])
        self.stop_button.state(["!disabled"])
        self.port_box.state(["disabled"])
        self.stop_event = Event()
        self.worker = Thread(target=record_serial, args=(port, self.log_dir, self.stop_event, self.events))
        self.worker.start()
        self.update_summary()

    def stop(self):
        if self.stop_event is not None:
            self.stop_event.set()
            self.stop_button.state(["disabled"])
            self.set_status(f"Menutup pembacaan {self.previous_port}…", "closing")

    def close(self):
        self.closing = True
        if self.port_scan is not None:
            self.root.after_cancel(self.port_scan)
            self.port_scan = None
        if self.worker is not None:
            self.stop()
        elif self.export_worker is None:
            self.root.after_cancel(self.event_poll)
            self.root.destroy()
        else:
            self.set_status("Menyelesaikan ekspor sebelum menutup…", "closing")

    def poll(self):
        changed = False
        while True:
            try:
                event, payload = self.events.get_nowait()
            except Empty:
                break
            if event == "opened":
                self.connected = monotonic()
                if not self.stop_event.is_set():
                    self.set_status(f"{payload} terbuka. Menunggu frame DATA dari ESP32…", "waiting")
            elif event == "reading":
                self.records.append(payload)
                self.session_count += 1
                self.last_rx = monotonic()
                self.device_error = False
                if not self.history_page:
                    self.insert_row(payload)
                    self.update_table_controls()
                if not self.stop_event.is_set():
                    self.set_status(f"{payload.port} · Tersimpan otomatis ke JSON", "live")
                changed = True
            elif event == "invalid":
                self.invalid += 1
            elif event in {"error", "device_error"}:
                self.failed = event == "error"
                self.device_error = event == "device_error"
                self.set_status(payload, "error")
            elif event == "stopped":
                self.worker.join()
                self.worker = self.stop_event = None
                self.connected = None
                if self.closing:
                    if self.export_worker is None:
                        self.root.destroy()
                        return
                    self.set_status("Menyelesaikan ekspor sebelum menutup…", "closing")
                    continue
                if not self.failed:
                    self.set_status(f"{self.previous_port} ditutup. {self.session_count} frame tersimpan pada sesi ini.", "stop")
                self.start_button.state(["!disabled"])
                self.stop_button.state(["disabled"])
                self.port_box.state(["!disabled"])
            elif event == "exported":
                self.export_worker.join()
                self.export_worker = None
                if self.closing and self.worker is None:
                    self.root.destroy()
                    return
                if not self.closing:
                    self.table_feedback(*payload)
                    self.update_table_controls()
        if changed:
            self.redraw()
        if (self.connected is not None and not self.stop_event.is_set() and not self.device_error
                and monotonic() - (self.last_rx or self.connected) > 8):
            self.set_status(f"{self.previous_port} terbuka. Belum ada frame DATA baru selama lebih dari 8 detik.", "waiting")
        self.update_summary()
        self.event_poll = self.root.after(100, self.poll)

    def update_summary(self):
        self.summary.set(f"Sesi ini  {self.session_count:,} tersimpan  ·  {self.invalid:,} frame tidak valid")

    def open_directory(self):
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(self.log_dir)
        except OSError as error:
            self.set_status(f"Folder log gagal dibuka. {error}", "error")

    def table_readings(self):
        if self.history_page:
            return self.history_pages[self.history_page - 1]
        return list(islice(reversed(self.records), TABLE_LIMIT))

    def archive_readings(self):
        for reading in JsonLog(self.log_dir).newest():
            if reading is None:
                self.history_unreadable += 1
            else:
                yield reading

    def show_older(self):
        try:
            if not self.history_page:
                self.history_stream = self.archive_readings()
                self.history_next = next(islice(self.history_stream, TABLE_LIMIT, None), None)
            if self.history_page == len(self.history_pages):
                if self.history_next is None:
                    self.table_feedback("Tidak ada log yang lebih lama.", False)
                    return
                page = [self.history_next, *islice(self.history_stream, TABLE_LIMIT - 1)]
                self.history_next = next(self.history_stream, None)
                self.history_pages.append(page)
        except OSError as error:
            self.table_feedback(f"Riwayat gagal dibuka. {error}", True)
            return
        self.history_page += 1
        self.render_table()

    def show_newer(self):
        self.history_page -= 1
        if not self.history_page:
            self.history_stream = None
            self.history_next = None
            self.history_pages.clear()
            self.history_unreadable = 0
        self.render_table()

    def render_table(self):
        self.table.delete(*self.table.get_children())
        for reading in reversed(self.table_readings()):
            self.insert_row(reading)
        self.table.yview_moveto(0)
        self.update_table_controls()

    def update_table_controls(self):
        count = len(self.table.get_children())
        if self.history_page:
            caption = f"Halaman {self.history_page + 1} · {count} baris"
            has_older = self.history_page < len(self.history_pages) or self.history_next is not None
            if self.history_unreadable:
                caption += f" · {self.history_unreadable} berkas tak terbaca"
        else:
            caption = f"Terbaru · {count} baris"
            has_older = len(self.records) > TABLE_LIMIT
        self.table_caption.set(caption)
        self.newer_button.state(["!disabled" if self.history_page else "disabled"])
        self.older_button.state(["!disabled" if has_older else "disabled"])
        for button in self.export_buttons:
            button.state(["!disabled" if count and self.export_worker is None else "disabled"])

    def export(self, name, extension, writer):
        rows = self.table_readings()
        if not rows or self.export_worker is not None or self.closing:
            return
        try:
            dates = JsonLog(self.log_dir).dates()
        except OSError as error:
            self.table_feedback(f"Tanggal log gagal dibuka. {error}", True)
            return
        selection = ExportRangeDialog(self.root, name, dates, rows).result
        if selection is None:
            return
        start, end = selection
        filename = filedialog.asksaveasfilename(parent=self.root, title=f"Simpan ekspor {name}",
                                                defaultextension=f".{extension}", filetypes=[(name, f"*.{extension}")],
                                                initialfile=f"log-esp32-{start:%Y%m%d-%H%M%S}.{extension}")
        if not filename:
            return
        self.table_feedback(f"Mengekspor {name}…", False)
        self.export_worker = Thread(target=self.run_export, args=(name, writer, Path(filename), start, end))
        self.update_table_controls()
        self.export_worker.start()

    def run_export(self, name, writer, path, start, end):
        try:
            rows, unreadable = JsonLog(self.log_dir).between(start, end)
            if rows:
                writer(path, rows)
        except ImportError:
            result = ("Ekspor Excel memerlukan openpyxl. Jalankan pip install -r requirements.txt.", True)
        except Exception as error:
            result = (f"{name} gagal disimpan. {error}", True)
        else:
            message = f"{name} tersimpan. {len(rows):,} baris diekspor." if rows else "Tidak ada data dalam rentang ini."
            if unreadable:
                message += f" {unreadable} berkas log tidak terbaca."
            result = (message, bool(unreadable))
        self.events.put(("exported", result))

    def table_feedback(self, message, error):
        self.export_result.configure(text=message, foreground=ERROR if error else TEXT)
        self.export_result.pack(after=self.table_controls, fill="x", pady=(0, 6))

    def redraw(self):
        self.dirty_plots.update(self.plots)
        self.redraw_visible_plots()

    def redraw_visible_plots(self):
        height = self.page.winfo_height()
        if not self.dirty_plots or height <= 1:
            return
        seconds = WINDOWS[self.window.get()]
        top = self.page.canvasy(0)
        for section, plot in self.plots.items():
            y = section.winfo_y()
            if section in self.dirty_plots and y < top + height and y + section.winfo_height() > top:
                self.dirty_plots.remove(section)
                plot.update(self.records, seconds)

    def insert_row(self, reading):
        timestamp = reading.received.astimezone().strftime("%d/%m/%Y %H:%M:%S.%f")[:-3]
        values = [timestamp, reading.port, reading.millis]
        values.extend(display_value(reading.sensors.get(key), digits) for key, _, digits in LOG_FIELDS)
        top = self.table.get_children()
        alternate = top and "alternate" not in self.table.item(top[0], "tags")
        self.table.insert("", 0, values=values, tags=("alternate",) if alternate else ())
        if len(top) >= TABLE_LIMIT:
            self.table.delete(top[-1])


if __name__ == "__main__":
    root = tk.Tk()
    LoggerApp(root)
    root.mainloop()
