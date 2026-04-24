#!/usr/bin/env python3

import argparse
import concurrent.futures
import copy
import math
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:
    from PySide6 import QtCore, QtGui, QtWidgets
except ImportError as exc:
    raise SystemExit(
        "PySide6 is required for this app. Install it with "
        "`python -m pip install -r requirements-pyside6.txt`."
    ) from exc

from motec_beacons import (
    beacon_preview_rows,
    build_gps_trace,
    detect_beacon_crossings,
    detect_projected_beacon_crossings,
    downsample_points,
    format_lap_time,
    lat_lon_to_xy,
    project_geo_line,
    project_trace,
    xy_to_lat_lon,
)
from motec_converter_core import (
    METADATA_FIELDS,
    FileSettings,
    build_args_for_settings,
    build_output_path,
    detect_active_range,
    detect_log_type,
    detect_split_ranges,
    flatten_input_paths,
    format_bytes,
    format_seconds,
    load_can_database_cached,
    load_channel_unit_chart_cached,
    load_data_log,
    normalize_segment_ranges,
    preview_series_for_channel,
    process_log_file,
    resolve_frequency,
)
from track_cuts import build_track_cut_config, load_track_cut_config, save_track_cut_config


APP_BG = "#0b0f14"
APP_PANEL = "#111821"
APP_CARD = "#161f2b"
APP_CARD_ALT = "#1b2633"
APP_TILE = "#1f2c3a"
APP_TEXT = "#f4f7fb"
APP_MUTED = "#94a7bd"
APP_SUBTLE = "#7f90a5"
APP_BORDER = "#273647"
APP_BORDER_SOFT = "#314356"
APP_ACCENT = "#2f7cff"
APP_ACCENT_ALT = "#5aa6ff"
APP_SELECTION = "#203247"
APP_SUCCESS = "#49c075"
APP_ERROR = "#ff6b6b"
APP_WARNING = "#ffb14a"
APP_PLOT_BG = "#1a2430"
APP_PLOT_GRID = "#334457"
APP_SEGMENT = QtGui.QColor(47, 124, 255, 40)
APP_SEGMENT_SELECTED = QtGui.QColor(90, 166, 255, 70)
APP_SELECTION_FILL = QtGui.QColor(255, 255, 255, 36)
APP_SHADOW = QtGui.QColor(0, 0, 0, 70)
UNDO_PREVIEW_LIMIT_BYTES = 1024 * 1024 * 1024
SEGMENT_COLORS = ("#2f7cff", "#5aa6ff", "#45c3ff", "#40b36f", "#9d7dff")

TEXT_EDIT_FIELDS = {"vehicle_comment", "long_comment"}
TRACK_CUT_FILE_FILTER = "Track Cut Files (*.json);;All Files (*.*)"
WORLD_IMAGERY_TILE_URL = "https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
WORLD_IMAGERY_ATTRIBUTION = "Imagery: Esri World Imagery"


def resource_path(*parts):
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, *parts)


def load_app_icon():
    icon_path = resource_path("assets", "app_icon_256.png")
    if os.path.isfile(icon_path):
        return QtGui.QIcon(icon_path)
    return QtGui.QIcon()


@dataclass
class QtFileItem:
    item_id: str
    path: str
    detected_type: str | None
    status: str = "Queued"
    detail: str = ""
    duration: float | None = None
    preview_log: object | None = None
    preview_error: str = ""
    preview_loading: bool = False
    preview_channels: list[str] = field(default_factory=list)
    settings: FileSettings = field(default_factory=FileSettings)
    outputs: list[str] = field(default_factory=list)
    display_name: str | None = None
    output_stem: str | None = None
    derived_from: str | None = None
    preview_token: int = 0
    display_size_bytes: int | None = None

    @property
    def name(self):
        if self.display_name:
            return self.display_name
        return os.path.basename(self.path)

    @property
    def duration_text(self):
        if self.duration is None:
            return "-"
        return "%.1fs" % self.duration

    @property
    def size_text(self):
        if self.outputs:
            existing_outputs = [output_path for output_path in self.outputs if os.path.isfile(output_path)]
            if existing_outputs:
                try:
                    return format_bytes(sum(os.path.getsize(output_path) for output_path in existing_outputs))
                except OSError:
                    pass
        if self.display_size_bytes is not None:
            return format_bytes(self.display_size_bytes)
        try:
            return format_bytes(os.path.getsize(self.path))
        except OSError:
            return "-"


@dataclass
class BeaconDefinitionRow:
    key: tuple[str, int | None]
    label: str
    role: str
    file_count: int
    crossing_count: int
    notes: str


class WorkerSignals(QtCore.QObject):
    preview_finished = QtCore.Signal(str, int, object, str)
    convert_item_status = QtCore.Signal(str, str)
    convert_item_complete = QtCore.Signal(str, object)
    convert_item_error = QtCore.Signal(str, str)
    convert_progress = QtCore.Signal(int, int)
    convert_finished = QtCore.Signal()
    convert_fatal_error = QtCore.Signal(str)


class TileSignals(QtCore.QObject):
    tile_loaded = QtCore.Signal(int, int, int, bytes, str, int)


class PreviewLoadTask(QtCore.QRunnable):
    def __init__(self, item_id, preview_token, path, detected_type, dbc_path, unit_chart_path):
        super().__init__()
        self.item_id = item_id
        self.preview_token = preview_token
        self.path = path
        self.detected_type = detected_type
        self.dbc_path = dbc_path
        self.unit_chart_path = unit_chart_path
        self.signals = WorkerSignals()
        self.setAutoDelete(True)

    def run(self):
        try:
            can_db = None
            channel_unit_chart = load_channel_unit_chart_cached(self.unit_chart_path)
            if self.detected_type == "CAN":
                can_db = load_can_database_cached(self.dbc_path)
            preview_log = load_data_log(
                self.path,
                self.detected_type,
                can_db,
                status_callback=lambda _msg: None,
                channel_unit_chart=channel_unit_chart,
            )
        except Exception as exc:
            self.signals.preview_finished.emit(self.item_id, self.preview_token, None, str(exc))
            return

        self.signals.preview_finished.emit(self.item_id, self.preview_token, preview_log, "")


class ConvertQueueTask(QtCore.QRunnable):
    def __init__(self, items, output_dir, frequency_text, dbc_path, unit_chart_path):
        super().__init__()
        self.items = items
        self.output_dir = output_dir
        self.frequency_text = frequency_text
        self.dbc_path = dbc_path
        self.unit_chart_path = unit_chart_path
        self.signals = WorkerSignals()
        self.setAutoDelete(True)

    def run(self):
        can_db = None
        try:
            channel_unit_chart = load_channel_unit_chart_cached(self.unit_chart_path)
            if any(item.detected_type == "CAN" for item in self.items):
                can_db = load_can_database_cached(self.dbc_path)
        except Exception as exc:
            self.signals.convert_fatal_error.emit(str(exc))
            return

        total = len(self.items)
        for index, item in enumerate(self.items, start=1):
            try:
                args = build_args_for_settings(item.settings, self.frequency_text)
                source_log = item.preview_log
                output_path = build_output_path(item.path, self.output_dir, item.output_stem)
                written_files = process_log_file(
                    item.path,
                    item.detected_type,
                    output_path,
                    args,
                    can_db=can_db,
                    settings=item.settings,
                    status_callback=lambda message, current_id=item.item_id: self.signals.convert_item_status.emit(
                        current_id,
                        message,
                    ),
                    source_data_log=source_log,
                    output_stem=item.output_stem,
                    channel_unit_chart=channel_unit_chart,
                )
            except Exception as exc:
                self.signals.convert_item_error.emit(item.item_id, str(exc))
            else:
                self.signals.convert_item_complete.emit(item.item_id, written_files)
            self.signals.convert_progress.emit(index, total)

        self.signals.convert_finished.emit()


class TileFetchTask(QtCore.QRunnable):
    def __init__(self, zoom, tile_x, tile_y, url, generation):
        super().__init__()
        self.zoom = int(zoom)
        self.tile_x = int(tile_x)
        self.tile_y = int(tile_y)
        self.url = str(url)
        self.generation = int(generation)
        self.signals = TileSignals()
        self.setAutoDelete(True)

    def run(self):
        try:
            request = urllib.request.Request(
                self.url,
                headers={"User-Agent": "MotecLogGeneratorQt/1.0"},
            )
            with urllib.request.urlopen(request, timeout=8.0) as response:
                payload = response.read()
            self.signals.tile_loaded.emit(self.zoom, self.tile_x, self.tile_y, payload, "", self.generation)
        except Exception as exc:
            self.signals.tile_loaded.emit(self.zoom, self.tile_x, self.tile_y, b"", str(exc), self.generation)


def clamp_latitude(latitude):
    return max(-85.05112878, min(85.05112878, float(latitude)))


def lon_lat_to_tile_xy(longitude, latitude, zoom):
    zoom_scale = float(1 << int(zoom))
    latitude = clamp_latitude(latitude)
    latitude_radians = math.radians(latitude)
    tile_x = (float(longitude) + 180.0) / 360.0 * zoom_scale
    tile_y = (
        1.0
        - math.log(math.tan(latitude_radians) + (1.0 / max(1e-9, math.cos(latitude_radians)))) / math.pi
    ) * 0.5 * zoom_scale
    return tile_x, tile_y


def tile_xy_to_lon_lat(tile_x, tile_y, zoom):
    zoom_scale = float(1 << int(zoom))
    longitude = (float(tile_x) / zoom_scale) * 360.0 - 180.0
    mercator_y = math.pi * (1.0 - (2.0 * float(tile_y) / zoom_scale))
    latitude = math.degrees(math.atan(math.sinh(mercator_y)))
    return longitude, latitude



def soft_shadow(widget, blur=44, y_offset=14):
    effect = QtWidgets.QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(blur)
    effect.setOffset(0, y_offset)
    effect.setColor(APP_SHADOW)
    widget.setGraphicsEffect(effect)


class FloatingCard(QtWidgets.QFrame):
    def __init__(self, title="", subtitle="", parent=None):
        super().__init__(parent)
        self.setObjectName("FloatingCard")
        self.setFrameShape(QtWidgets.QFrame.NoFrame)
        soft_shadow(self)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)
        self.body_layout = layout

        if title:
            title_label = QtWidgets.QLabel(title)
            title_label.setObjectName("CardTitle")
            layout.addWidget(title_label)

        if subtitle:
            subtitle_label = QtWidgets.QLabel(subtitle)
            subtitle_label.setObjectName("CardSubtitle")
            subtitle_label.setWordWrap(True)
            layout.addWidget(subtitle_label)

    def add_widget(self, widget, stretch=0):
        self.body_layout.addWidget(widget, stretch)

    def add_layout(self, layout):
        self.body_layout.addLayout(layout)


class InfoChip(QtWidgets.QLabel):
    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setObjectName("InfoChip")
        self.setAlignment(QtCore.Qt.AlignCenter)
        self.setMinimumWidth(96)


class FileQueueWidget(QtWidgets.QTreeWidget):
    files_dropped = QtCore.Signal(list)
    delete_pressed = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("QueueTree")
        self.setColumnCount(4)
        self.setHeaderLabels(["File", "Type", "Duration", "Size"])
        self.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.setRootIsDecorated(False)
        self.setAlternatingRowColors(False)
        self.setUniformRowHeights(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DropOnly)
        self.setDropIndicatorShown(True)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        self.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        self.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeToContents)
        self.header().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeToContents)
        self.setTextElideMode(QtCore.Qt.ElideMiddle)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            paths = []
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    paths.append(url.toLocalFile())
            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (QtCore.Qt.Key_Delete, QtCore.Qt.Key_Backspace):
            self.delete_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class SegmentTableWidget(QtWidgets.QTableWidget):
    delete_pressed = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(0, 3, parent)
        self.setObjectName("SegmentTable")
        self.setHorizontalHeaderLabels(["Start", "End", "Length"])
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.setEditTriggers(
            QtWidgets.QAbstractItemView.DoubleClicked
            | QtWidgets.QAbstractItemView.EditKeyPressed
            | QtWidgets.QAbstractItemView.AnyKeyPressed
        )
        self.verticalHeader().setVisible(False)
        self.horizontalHeader().setStretchLastSection(False)
        self.horizontalHeader().setMinimumSectionSize(46)
        self.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        self.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.Stretch)
        self.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeToContents)
        self.setMinimumHeight(220)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)

    def keyPressEvent(self, event):
        if event.key() in (QtCore.Qt.Key_Delete, QtCore.Qt.Key_Backspace):
            self.delete_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class LapPreviewTableWidget(QtWidgets.QTableWidget):
    def __init__(self, parent=None):
        super().__init__(0, 5, parent)
        self.setObjectName("SegmentTable")
        self.setHorizontalHeaderLabels(["File", "Lap", "Start", "End", "Len"])
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.verticalHeader().setVisible(False)
        self.horizontalHeader().setStretchLastSection(False)
        self.horizontalHeader().setMinimumSectionSize(46)
        self.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        self.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeToContents)
        self.setMinimumHeight(320)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)


class BeaconDefinitionTableWidget(QtWidgets.QTableWidget):
    delete_pressed = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(0, 5, parent)
        self.setObjectName("SegmentTable")
        self.setHorizontalHeaderLabels(["Beacon", "Role", "Files", "Hits", "Notes"])
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.verticalHeader().setVisible(False)
        self.horizontalHeader().setStretchLastSection(False)
        self.horizontalHeader().setMinimumSectionSize(44)
        self.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(4, QtWidgets.QHeaderView.Stretch)
        self.setMinimumHeight(220)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)

    def keyPressEvent(self, event):
        if event.key() in (QtCore.Qt.Key_Delete, QtCore.Qt.Key_Backspace):
            self.delete_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class BeaconMapWidget(QtWidgets.QWidget):
    line_drawn = QtCore.Signal(float, float, float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(420)
        self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)
        self.title = "GPS Beacon Map"
        self.subtitle = "Select one or more files with GPS to begin."
        self.placeholder = "Select files with Latitude and Longitude channels."
        self.map_traces = []
        self.overlay_lines = []
        self._drag_start = None
        self._drag_end = None
        self._data_bounds = None
        self.pending_line_color = APP_WARNING
        self.satellite_enabled = False
        self.satellite_bounds = None
        self.reference_latitude = None
        self.reference_longitude = None
        self.tile_cache = {}
        self.tile_errors = {}
        self.tile_requests_in_flight = set()
        self.tile_generation = 0

    def clear_map(self, placeholder, subtitle=""):
        self.map_traces = []
        self.overlay_lines = []
        self._drag_start = None
        self._drag_end = None
        self._data_bounds = None
        self.placeholder = placeholder
        self.subtitle = subtitle
        self.satellite_bounds = None
        self.update()

    def set_map(
        self,
        map_traces,
        *,
        title,
        subtitle,
        placeholder="",
        overlay_lines=None,
        pending_line_color=APP_WARNING,
        satellite_enabled=False,
        satellite_bounds=None,
        reference_latitude=None,
        reference_longitude=None,
    ):
        self.map_traces = list(map_traces)
        self.title = title
        self.subtitle = subtitle
        self.placeholder = placeholder
        self.overlay_lines = list(overlay_lines or [])
        self._drag_start = None
        self._drag_end = None
        self.pending_line_color = pending_line_color
        self.satellite_enabled = bool(satellite_enabled)
        self.satellite_bounds = satellite_bounds
        self.reference_latitude = reference_latitude
        self.reference_longitude = reference_longitude
        self._data_bounds = self._compute_bounds()
        self._queue_visible_tiles()
        self.update()

    def _outer_rect(self):
        return self.rect().adjusted(14, 14, -14, -14)

    def _plot_rect(self):
        outer = self._outer_rect()
        return QtCore.QRectF(
            outer.left() + 18,
            outer.top() + 74,
            outer.width() - 36,
            outer.height() - 88,
        )

    def _inner_rect(self):
        return self._plot_rect().adjusted(18, 18, -18, -18)

    def _compute_bounds(self):
        x_values = []
        y_values = []
        for trace in self.map_traces:
            x_values.extend(trace["x"])
            y_values.extend(trace["y"])
            for crossing in trace.get("crossings", []):
                if isinstance(crossing, dict):
                    crossing_x = crossing["x"]
                    crossing_y = crossing["y"]
                else:
                    crossing_x, crossing_y = crossing
                x_values.append(crossing_x)
                y_values.append(crossing_y)

        if not x_values or not y_values:
            return None

        min_x = min(x_values)
        max_x = max(x_values)
        min_y = min(y_values)
        max_y = max(y_values)
        span_x = max(1.0, max_x - min_x)
        span_y = max(1.0, max_y - min_y)
        padding_x = span_x * 0.08
        padding_y = span_y * 0.08
        return (
            min_x - padding_x,
            max_x + padding_x,
            min_y - padding_y,
            max_y + padding_y,
        )

    def _display_bounds(self):
        if self._data_bounds is None:
            return None

        inner = self._inner_rect()
        min_x, max_x, min_y, max_y = self._data_bounds
        width = max(1.0, max_x - min_x)
        height = max(1.0, max_y - min_y)
        plot_aspect = max(1e-9, inner.width()) / max(1e-9, inner.height())
        data_aspect = width / height

        if data_aspect > plot_aspect:
            target_height = width / plot_aspect
            padding = (target_height - height) * 0.5
            min_y -= padding
            max_y += padding
        else:
            target_width = height * plot_aspect
            padding = (target_width - width) * 0.5
            min_x -= padding
            max_x += padding

        return min_x, max_x, min_y, max_y

    def _world_to_screen(self, x_value, y_value):
        inner = self._inner_rect()
        bounds = self._display_bounds()
        if bounds is None:
            return QtCore.QPointF(inner.center())

        min_x, max_x, min_y, max_y = bounds
        x_ratio = (x_value - min_x) / max(1e-9, (max_x - min_x))
        y_ratio = (y_value - min_y) / max(1e-9, (max_y - min_y))
        return QtCore.QPointF(
            inner.left() + (inner.width() * x_ratio),
            inner.bottom() - (inner.height() * y_ratio),
        )

    def _screen_to_world(self, x_pos, y_pos):
        inner = self._inner_rect()
        bounds = self._display_bounds()
        if bounds is None:
            return None
        min_x, max_x, min_y, max_y = bounds
        x_ratio = (x_pos - inner.left()) / max(1e-9, inner.width())
        y_ratio = (inner.bottom() - y_pos) / max(1e-9, inner.height())
        x_value = min_x + ((max_x - min_x) * x_ratio)
        y_value = min_y + ((max_y - min_y) * y_ratio)
        return x_value, y_value

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._queue_visible_tiles()

    def _satellite_tiles_for_bounds(self):
        if (
            not self.satellite_enabled
            or self.satellite_bounds is None
            or self.reference_latitude is None
            or self.reference_longitude is None
        ):
            return None, []

        min_latitude, max_latitude, min_longitude, max_longitude = self.satellite_bounds
        inner = self._inner_rect()
        if inner.width() <= 0 or inner.height() <= 0:
            return None, []

        latitude_span = max(1e-6, max_latitude - min_latitude)
        longitude_span = max(1e-6, max_longitude - min_longitude)
        mercator_top = lon_lat_to_tile_xy(0.0, max_latitude, 0)[1]
        mercator_bottom = lon_lat_to_tile_xy(0.0, min_latitude, 0)[1]
        mercator_span = max(1e-9, abs(mercator_bottom - mercator_top))
        horizontal_zoom = math.log2((360.0 * max(1.0, inner.width() / 256.0)) / longitude_span)
        vertical_zoom = math.log2(max(1.0, inner.height() / 256.0) / mercator_span)
        zoom = max(14, min(20, int(math.floor(min(horizontal_zoom, vertical_zoom)))))

        min_tile_x, max_tile_y = lon_lat_to_tile_xy(min_longitude, min_latitude, zoom)
        max_tile_x, min_tile_y = lon_lat_to_tile_xy(max_longitude, max_latitude, zoom)
        start_x = max(0, int(math.floor(min(min_tile_x, max_tile_x))))
        end_x = min((1 << zoom) - 1, int(math.floor(max(min_tile_x, max_tile_x))))
        start_y = max(0, int(math.floor(min(min_tile_y, max_tile_y))))
        end_y = min((1 << zoom) - 1, int(math.floor(max(min_tile_y, max_tile_y))))

        tile_keys = [
            (zoom, tile_x, tile_y)
            for tile_x in range(start_x, end_x + 1)
            for tile_y in range(start_y, end_y + 1)
        ]
        while len(tile_keys) > 24 and zoom > 12:
            zoom -= 1
            min_tile_x, max_tile_y = lon_lat_to_tile_xy(min_longitude, min_latitude, zoom)
            max_tile_x, min_tile_y = lon_lat_to_tile_xy(max_longitude, max_latitude, zoom)
            start_x = max(0, int(math.floor(min(min_tile_x, max_tile_x))))
            end_x = min((1 << zoom) - 1, int(math.floor(max(min_tile_x, max_tile_x))))
            start_y = max(0, int(math.floor(min(min_tile_y, max_tile_y))))
            end_y = min((1 << zoom) - 1, int(math.floor(max(min_tile_y, max_tile_y))))
            tile_keys = [
                (zoom, tile_x, tile_y)
                for tile_x in range(start_x, end_x + 1)
                for tile_y in range(start_y, end_y + 1)
            ]
        return zoom, tile_keys

    def _queue_visible_tiles(self):
        _zoom, tile_keys = self._satellite_tiles_for_bounds()
        if not tile_keys:
            return
        self.tile_generation += 1
        generation = self.tile_generation
        for zoom, tile_x, tile_y in tile_keys:
            cache_key = (zoom, tile_x, tile_y)
            if cache_key in self.tile_cache or cache_key in self.tile_requests_in_flight:
                continue
            self.tile_requests_in_flight.add(cache_key)
            tile_url = WORLD_IMAGERY_TILE_URL.format(z=zoom, x=tile_x, y=tile_y)
            task = TileFetchTask(zoom, tile_x, tile_y, tile_url, generation)
            task.signals.tile_loaded.connect(self._on_tile_loaded)
            QtCore.QThreadPool.globalInstance().start(task)

    @QtCore.Slot(int, int, int, bytes, str, int)
    def _on_tile_loaded(self, zoom, tile_x, tile_y, payload, error_message, _generation):
        cache_key = (zoom, tile_x, tile_y)
        self.tile_requests_in_flight.discard(cache_key)
        if error_message:
            self.tile_errors[cache_key] = error_message
            return
        image = QtGui.QImage.fromData(payload)
        if image.isNull():
            self.tile_errors[cache_key] = "Received an invalid tile image."
            return
        self.tile_cache[cache_key] = image
        self.tile_errors.pop(cache_key, None)
        self.update()

    def _draw_satellite_background(self, painter):
        if (
            not self.satellite_enabled
            or not self.tile_cache
            or self.reference_latitude is None
            or self.reference_longitude is None
        ):
            return

        _zoom, tile_keys = self._satellite_tiles_for_bounds()
        if not tile_keys:
            return

        painter.save()
        painter.setOpacity(0.88)
        for zoom, tile_x, tile_y in tile_keys:
            image = self.tile_cache.get((zoom, tile_x, tile_y))
            if image is None:
                continue
            west_longitude, north_latitude = tile_xy_to_lon_lat(tile_x, tile_y, zoom)
            east_longitude, south_latitude = tile_xy_to_lon_lat(tile_x + 1, tile_y + 1, zoom)
            top_left_x, top_left_y = lat_lon_to_xy(
                north_latitude,
                west_longitude,
                self.reference_latitude,
                self.reference_longitude,
            )
            bottom_right_x, bottom_right_y = lat_lon_to_xy(
                south_latitude,
                east_longitude,
                self.reference_latitude,
                self.reference_longitude,
            )
            top_left = self._world_to_screen(top_left_x, top_left_y)
            bottom_right = self._world_to_screen(bottom_right_x, bottom_right_y)
            target_rect = QtCore.QRectF(top_left, bottom_right).normalized()
            painter.drawImage(target_rect, image)
        painter.restore()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.fillRect(self.rect(), QtGui.QColor(APP_CARD))

        outer = self._outer_rect()
        painter.setPen(QtGui.QPen(QtGui.QColor(APP_BORDER), 1))
        painter.setBrush(QtGui.QColor(APP_PLOT_BG))
        painter.drawRoundedRect(outer, 12, 12)

        title_rect = QtCore.QRectF(outer.left() + 22, outer.top() + 18, outer.width() - 44, 26)
        painter.setPen(QtGui.QColor(APP_TEXT))
        title_font = painter.font()
        title_font.setPointSize(14)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.drawText(title_rect, QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, self.title)

        subtitle_rect = QtCore.QRectF(outer.left() + 22, outer.top() + 46, outer.width() - 44, 20)
        painter.setPen(QtGui.QColor(APP_MUTED))
        subtitle_font = painter.font()
        subtitle_font.setPointSize(10)
        subtitle_font.setBold(False)
        painter.setFont(subtitle_font)
        painter.drawText(subtitle_rect, QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, self.subtitle)

        plot_rect = self._plot_rect()
        painter.setPen(QtGui.QPen(QtGui.QColor(APP_BORDER_SOFT), 1))
        painter.setBrush(QtGui.QColor(APP_CARD_ALT))
        painter.drawRoundedRect(plot_rect, 10, 10)

        if not self.map_traces:
            painter.setPen(QtGui.QColor(APP_MUTED))
            painter.drawText(plot_rect, QtCore.Qt.AlignCenter, self.placeholder)
            return

        inner = self._inner_rect()
        painter.setPen(QtGui.QPen(QtGui.QColor(APP_PLOT_GRID), 1))
        for row_index in range(5):
            y_pos = inner.top() + (inner.height() * row_index / 4.0)
            painter.drawLine(QtCore.QPointF(inner.left(), y_pos), QtCore.QPointF(inner.right(), y_pos))
        for column_index in range(5):
            x_pos = inner.left() + (inner.width() * column_index / 4.0)
            painter.drawLine(QtCore.QPointF(x_pos, inner.top()), QtCore.QPointF(x_pos, inner.bottom()))

        self._draw_satellite_background(painter)

        for trace in self.map_traces:
            if len(trace["x"]) < 2:
                continue
            path = QtGui.QPainterPath()
            first_point = self._world_to_screen(trace["x"][0], trace["y"][0])
            path.moveTo(first_point)
            for x_value, y_value in zip(trace["x"][1:], trace["y"][1:]):
                path.lineTo(self._world_to_screen(x_value, y_value))

            color = QtGui.QColor(trace["color"])
            color.setAlpha(220)
            painter.setPen(QtGui.QPen(color, 1.9))
            painter.setBrush(QtCore.Qt.NoBrush)
            painter.drawPath(path)

            crossing_brush = QtGui.QBrush(QtGui.QColor(trace["color"]))
            painter.setBrush(crossing_brush)
            painter.setPen(QtCore.Qt.NoPen)
            for crossing in trace.get("crossings", []):
                if isinstance(crossing, dict):
                    crossing_x = crossing["x"]
                    crossing_y = crossing["y"]
                    crossing_color = crossing.get("color", trace["color"])
                    crossing_radius = crossing.get("radius", 4.5)
                else:
                    crossing_x, crossing_y = crossing
                    crossing_color = trace["color"]
                    crossing_radius = 4.5
                crossing_point = self._world_to_screen(crossing_x, crossing_y)
                painter.setBrush(QtGui.QColor(crossing_color))
                painter.drawEllipse(crossing_point, crossing_radius, crossing_radius)

        for overlay_line in self.overlay_lines:
            points = overlay_line["points"]
            line_color = QtGui.QColor(overlay_line.get("color", APP_WARNING))
            line_width = float(overlay_line.get("width", 3.0))
            if overlay_line.get("selected"):
                line_width += 1.6
            start_point = self._world_to_screen(points[0], points[1])
            end_point = self._world_to_screen(points[2], points[3])
            painter.setPen(QtGui.QPen(line_color, line_width))
            painter.drawLine(start_point, end_point)
            painter.setBrush(line_color)
            painter.setPen(QtCore.Qt.NoPen)
            point_radius = 5.0 if overlay_line.get("selected") else 4.0
            painter.drawEllipse(start_point, point_radius, point_radius)
            painter.drawEllipse(end_point, point_radius, point_radius)

        if self._drag_start is not None and self._drag_end is not None:
            line_points = (self._drag_start[0], self._drag_start[1], self._drag_end[0], self._drag_end[1])
            start_point = self._world_to_screen(line_points[0], line_points[1])
            end_point = self._world_to_screen(line_points[2], line_points[3])
            painter.setPen(QtGui.QPen(QtGui.QColor(self.pending_line_color), 3.0))
            painter.drawLine(start_point, end_point)
            painter.setBrush(QtGui.QColor(self.pending_line_color))
            painter.setPen(QtCore.Qt.NoPen)
            painter.drawEllipse(start_point, 4.0, 4.0)
            painter.drawEllipse(end_point, 4.0, 4.0)

        painter.setPen(QtGui.QColor(APP_MUTED))
        axis_font = painter.font()
        axis_font.setPointSize(9)
        painter.setFont(axis_font)
        painter.drawText(
            QtCore.QRectF(plot_rect.right() - 72, plot_rect.top() + 12, 60, 16),
            QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter,
            "meters",
        )
        if self.satellite_enabled:
            painter.drawText(
                QtCore.QRectF(plot_rect.left() + 14, plot_rect.top() + 12, 220, 16),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                WORLD_IMAGERY_ATTRIBUTION,
            )

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.LeftButton or not self.map_traces or self._data_bounds is None:
            return
        inner = self._inner_rect()
        if not inner.contains(event.position()):
            return
        world_point = self._screen_to_world(event.position().x(), event.position().y())
        if world_point is None:
            return
        self._drag_start = world_point
        self._drag_end = world_point
        self.update()

    def mouseMoveEvent(self, event):
        if self._drag_start is None:
            return
        world_point = self._screen_to_world(event.position().x(), event.position().y())
        if world_point is None:
            return
        self._drag_end = world_point
        self.update()

    def mouseReleaseEvent(self, _event):
        if self._drag_start is None or self._drag_end is None:
            return

        start_x, start_y = self._drag_start
        end_x, end_y = self._drag_end
        self._drag_start = None
        self._drag_end = None

        if math.hypot(end_x - start_x, end_y - start_y) < 3.0:
            self.update()
            return

        self.line_drawn.emit(start_x, start_y, end_x, end_y)
        self.update()


class PlotPreviewWidget(QtWidgets.QWidget):
    range_selected = QtCore.Signal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(420)
        self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)
        self.times = []
        self.values = []
        self.unit = ""
        self.title = "Speed Preview"
        self.subtitle = "Select a file to preview."
        self.placeholder = "Select a single file to preview."
        self.segment_ranges = []
        self.selected_segment_index = None
        self.selection_range = None
        self._drag_start = None
        self._drag_end = None

    def clear_preview(self, placeholder, subtitle=""):
        self.times = []
        self.values = []
        self.unit = ""
        self.title = "Speed Preview"
        self.subtitle = subtitle
        self.placeholder = placeholder
        self.segment_ranges = []
        self.selected_segment_index = None
        self.selection_range = None
        self._drag_start = None
        self._drag_end = None
        self.update()

    def set_preview(
        self,
        times,
        values,
        *,
        title,
        subtitle,
        unit,
        segment_ranges,
        selected_segment_index=None,
        selection_range=None,
    ):
        self.times = times
        self.values = values
        self.title = title
        self.subtitle = subtitle
        self.unit = unit
        self.placeholder = ""
        self.segment_ranges = list(segment_ranges)
        self.selected_segment_index = selected_segment_index
        self.selection_range = selection_range
        self._drag_start = None
        self._drag_end = None
        self.update()

    def _outer_rect(self):
        return self.rect().adjusted(14, 14, -14, -14)

    def _plot_rect(self):
        outer = self._outer_rect()
        return QtCore.QRectF(
            outer.left() + 22,
            outer.top() + 82,
            outer.width() - 44,
            outer.height() - 116,
        )

    def _inner_rect(self):
        return self._plot_rect().adjusted(66, 16, -26, -34)

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.fillRect(self.rect(), QtGui.QColor(APP_CARD))

        outer = self._outer_rect()
        painter.setPen(QtGui.QPen(QtGui.QColor(APP_BORDER), 1))
        painter.setBrush(QtGui.QColor(APP_PLOT_BG))
        painter.drawRoundedRect(outer, 28, 28)

        title_rect = QtCore.QRectF(outer.left() + 22, outer.top() + 18, outer.width() - 44, 26)
        painter.setPen(QtGui.QColor(APP_TEXT))
        title_font = painter.font()
        title_font.setPointSize(14)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.drawText(title_rect, QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, self.title)

        subtitle_rect = QtCore.QRectF(outer.left() + 22, outer.top() + 46, outer.width() - 44, 20)
        painter.setPen(QtGui.QColor(APP_MUTED))
        subtitle_font = painter.font()
        subtitle_font.setPointSize(10)
        subtitle_font.setBold(False)
        painter.setFont(subtitle_font)
        painter.drawText(subtitle_rect, QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, self.subtitle)

        plot_rect = self._plot_rect()
        painter.setPen(QtGui.QPen(QtGui.QColor(APP_BORDER_SOFT), 1))
        painter.setBrush(QtGui.QColor(APP_CARD_ALT))
        painter.drawRoundedRect(plot_rect, 24, 24)

        if not self.times or not self.values:
            painter.setPen(QtGui.QColor(APP_MUTED))
            painter.drawText(plot_rect, QtCore.Qt.AlignCenter, self.placeholder)
            return

        time_min = min(self.times)
        time_max = max(self.times)
        value_min = min(self.values)
        value_max = max(self.values)
        if math.isclose(time_min, time_max):
            time_max = time_min + 1.0
        if math.isclose(value_min, value_max):
            value_max = value_min + 1.0

        inner = self._inner_rect()

        def map_x(value):
            ratio = (value - time_min) / max(1e-9, (time_max - time_min))
            return inner.left() + (inner.width() * ratio)

        def map_y(value):
            ratio = (value - value_min) / max(1e-9, (value_max - value_min))
            return inner.bottom() - (inner.height() * ratio)

        painter.setPen(QtGui.QPen(QtGui.QColor(APP_PLOT_GRID), 1))
        for row_index in range(5):
            y_pos = inner.top() + (inner.height() * row_index / 4.0)
            painter.drawLine(QtCore.QPointF(inner.left(), y_pos), QtCore.QPointF(inner.right(), y_pos))
        for column_index in range(6):
            x_pos = inner.left() + (inner.width() * column_index / 5.0)
            painter.drawLine(QtCore.QPointF(x_pos, inner.top()), QtCore.QPointF(x_pos, inner.bottom()))

        for index, (start_time, end_time) in enumerate(self.segment_ranges):
            x_start = map_x(start_time)
            x_end = map_x(end_time)
            fill_color = APP_SEGMENT_SELECTED if index == self.selected_segment_index else APP_SEGMENT
            painter.fillRect(
                QtCore.QRectF(x_start, inner.top(), max(3.0, x_end - x_start), inner.height()),
                fill_color,
            )
            border_color = QtGui.QColor(SEGMENT_COLORS[index % len(SEGMENT_COLORS)])
            border_alpha = 210 if index == self.selected_segment_index else 160
            border_color.setAlpha(border_alpha)
            pen_width = 1.7 if index == self.selected_segment_index else 1.1
            painter.setPen(QtGui.QPen(border_color, pen_width))
            painter.drawLine(QtCore.QPointF(x_start, inner.top()), QtCore.QPointF(x_start, inner.bottom()))
            painter.drawLine(QtCore.QPointF(x_end, inner.top()), QtCore.QPointF(x_end, inner.bottom()))

        if self.selection_range is not None:
            x_start = map_x(self.selection_range[0])
            x_end = map_x(self.selection_range[1])
            painter.fillRect(
                QtCore.QRectF(x_start, inner.top(), max(3.0, x_end - x_start), inner.height()),
                APP_SELECTION_FILL,
            )

        if self._drag_start is not None and self._drag_end is not None:
            x_start = min(self._drag_start, self._drag_end)
            x_end = max(self._drag_start, self._drag_end)
            painter.fillRect(
                QtCore.QRectF(x_start, inner.top(), max(3.0, x_end - x_start), inner.height()),
                APP_SELECTION_FILL,
            )

        path = QtGui.QPainterPath()
        path.moveTo(map_x(self.times[0]), map_y(self.values[0]))
        for time_value, sample_value in zip(self.times[1:], self.values[1:]):
            path.lineTo(map_x(time_value), map_y(sample_value))

        painter.setPen(QtGui.QPen(QtGui.QColor(APP_ACCENT_ALT), 2.2))
        painter.setBrush(QtCore.Qt.NoBrush)
        painter.drawPath(path)

        painter.setPen(QtGui.QColor(APP_MUTED))
        axis_font = painter.font()
        axis_font.setPointSize(9)
        painter.setFont(axis_font)
        y_axis_rect = QtCore.QRectF(plot_rect.left() + 10, inner.top() - 4, inner.left() - plot_rect.left() - 18, inner.height() + 8)
        y_label_values = (
            (inner.top(), value_max),
            (inner.top() + inner.height() / 2.0, (value_max + value_min) / 2.0),
            (inner.bottom(), value_min),
        )
        for y_pos, axis_value in y_label_values:
            label_rect = QtCore.QRectF(y_axis_rect.left(), y_pos - 10, y_axis_rect.width(), 20)
            painter.drawText(
                label_rect,
                QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter,
                "%.1f" % axis_value,
            )
        painter.drawText(
            QtCore.QRectF(inner.left(), plot_rect.bottom() - 18, 120, 16),
            QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
            format_seconds(time_min),
        )
        painter.drawText(
            QtCore.QRectF(inner.right() - 130, plot_rect.bottom() - 18, 130, 16),
            QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter,
            format_seconds(time_max),
        )
        painter.drawText(
            QtCore.QRectF(plot_rect.right() - 100, plot_rect.top() + 12, 80, 16),
            QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter,
            self.unit or "value",
        )

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.LeftButton or not self.times:
            return
        plot_rect = self._inner_rect()
        if not plot_rect.contains(event.position()):
            return
        self._drag_start = event.position().x()
        self._drag_end = event.position().x()
        self.update()

    def mouseMoveEvent(self, event):
        if self._drag_start is None:
            return
        self._drag_end = event.position().x()
        self.update()

    def mouseReleaseEvent(self, _event):
        if self._drag_start is None or self._drag_end is None or not self.times:
            self._drag_start = None
            self._drag_end = None
            self.update()
            return

        inner = self._inner_rect()
        time_min = min(self.times)
        time_max = max(self.times)

        def clamp_x(value):
            return max(inner.left(), min(value, inner.right()))

        start_x = clamp_x(self._drag_start)
        end_x = clamp_x(self._drag_end)
        self._drag_start = None
        self._drag_end = None

        if abs(end_x - start_x) < 6:
            self.update()
            return

        def x_to_time(x_value):
            ratio = (x_value - inner.left()) / max(1e-9, inner.width())
            return time_min + ((time_max - time_min) * ratio)

        start_time = min(x_to_time(start_x), x_to_time(end_x))
        end_time = max(x_to_time(start_x), x_to_time(end_x))
        self.selection_range = (start_time, end_time)
        self.range_selected.emit(start_time, end_time)
        self.update()


class MetadataEditor(QtWidgets.QWidget):
    field_edited = QtCore.Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.widgets = {}
        self._loading = False
        layout = QtWidgets.QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(14)
        layout.setVerticalSpacing(12)

        half = math.ceil(len(METADATA_FIELDS) / 2)
        for index, (field_name, label_text) in enumerate(METADATA_FIELDS):
            column_group = 0 if index < half else 1
            row = index if index < half else index - half
            base_column = column_group * 2

            label = QtWidgets.QLabel(label_text)
            label.setObjectName("FieldLabel")
            layout.addWidget(label, row, base_column)

            if field_name in TEXT_EDIT_FIELDS:
                widget = QtWidgets.QPlainTextEdit()
                widget.setFixedHeight(70)
                widget.textChanged.connect(lambda name=field_name: self._emit_edit(name))
            else:
                widget = QtWidgets.QLineEdit()
                widget.textEdited.connect(lambda _text, name=field_name: self._emit_edit(name))
            widget.setObjectName("FieldInput")
            self.widgets[field_name] = widget
            layout.addWidget(widget, row, base_column + 1)

        layout.setColumnStretch(1, 1)
        layout.setColumnStretch(3, 1)

    def _emit_edit(self, field_name):
        if self._loading:
            return
        self.field_edited.emit(field_name)

    def set_values(self, values):
        self._loading = True
        try:
            for field_name, widget in self.widgets.items():
                value = values.get(field_name, "")
                if isinstance(widget, QtWidgets.QPlainTextEdit):
                    widget.setPlainText(value)
                else:
                    widget.setText(value)
        finally:
            self._loading = False

    def field_value(self, field_name):
        widget = self.widgets[field_name]
        if isinstance(widget, QtWidgets.QPlainTextEdit):
            return widget.toPlainText()
        return widget.text()

    def set_enabled(self, enabled):
        for widget in self.widgets.values():
            widget.setEnabled(enabled)


class MotecQtWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.file_items = {}
        self.row_items = {}
        self.next_item_number = 1
        self.preview_token_counter = 0
        self.preview_request_id = None
        self.current_preview_id = None
        self.metadata_dirty_fields = set()
        self.undo_stack = []
        self.max_undo_steps = 40
        self.editor_loading = False
        self.segment_table_updating = False
        self.pending_segment_active = False
        self.pending_segment_values = [None, None]
        self.beacon_draw_mode = "replace_primary"
        self.beacon_definition_rows = []
        self.beacon_definition_table_updating = False
        self.beacon_selected_key = None
        self.active_track_cut = None
        self.preview_series_cache = {}
        self.active_range_cache = {}
        self.gps_trace_cache = {}
        self.generation_running = False
        self.closed = False
        self.preview_pool = QtCore.QThreadPool(self)
        self.preview_pool.setMaxThreadCount(3)
        self.convert_pool = QtCore.QThreadPool(self)
        self.convert_pool.setMaxThreadCount(1)

        self.setWindowTitle("MoTeC Log Generator - Qt")
        self.setWindowIcon(load_app_icon())
        self.resize(1540, 980)
        self.setMinimumSize(1300, 820)
        self._apply_styles()
        self._build_ui()
        self._bind_shortcuts()
        self.statusBar().showMessage("Add logs to begin.")

    def _apply_styles(self):
        self.setStyleSheet(
            """
            QMainWindow {
                background: #0b0f14;
            }
            QWidget {
                color: #f4f7fb;
                font-family: "SF Pro Text", "Inter", "Segoe UI", "Helvetica Neue", "Arial";
                font-size: 13px;
            }
            QWidget#AppRoot {
                background: #0b0f14;
            }
            QWidget#WorkflowPage {
                background: transparent;
            }
            QFrame#FloatingCard {
                background: #161f2b;
                border: 1px solid #273647;
                border-radius: 12px;
            }
            QLabel {
                background: transparent;
            }
            QLabel#CardTitle {
                font-size: 16px;
                font-weight: 700;
                color: #f4f7fb;
            }
            QLabel#CardSubtitle {
                font-size: 11px;
                color: #94a7bd;
            }
            QLabel#SectionTitle {
                font-size: 18px;
                font-weight: 700;
                color: #f4f7fb;
            }
            QLabel#SectionSubtitle {
                font-size: 11px;
                color: #94a7bd;
            }
            QLabel#FieldLabel {
                color: #c6d2df;
                font-size: 11px;
                font-weight: 700;
            }
            QLabel#InfoChip {
                background: #1d2937;
                color: #c7d5e3;
                border: 1px solid #2f4256;
                border-radius: 8px;
                padding: 7px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QLineEdit, QPlainTextEdit, QComboBox {
                background: #1b2633;
                color: #f4f7fb;
                border: 1px solid #314356;
                border-radius: 8px;
                padding: 8px 10px;
                selection-background-color: #2f7cff;
            }
            QComboBox::drop-down {
                border: none;
                width: 28px;
            }
            QComboBox::down-arrow {
                image: none;
                width: 0;
                height: 0;
            }
            QPushButton, QToolButton {
                background: #1d2937;
                color: #f4f7fb;
                border: 1px solid #314356;
                border-radius: 8px;
                padding: 9px 12px;
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton:hover, QToolButton:hover {
                background: #243345;
            }
            QPushButton:checked, QToolButton:checked {
                background: #2f7cff;
                border-color: #2f7cff;
                color: white;
            }
            QPushButton:disabled, QToolButton:disabled {
                background: #1a2330;
                color: #6d7e92;
                border-color: #283646;
            }
            QPushButton#PrimaryButton, QToolButton#PrimaryButton {
                background: #2f7cff;
                border: 1px solid #2f7cff;
                color: white;
            }
            QPushButton#PrimaryButton:hover, QToolButton#PrimaryButton:hover {
                background: #4a91ff;
            }
            QTreeWidget#QueueTree, QTableWidget#SegmentTable {
                background: #111821;
                alternate-background-color: #111821;
                border: 1px solid #273647;
                border-radius: 8px;
                outline: none;
                gridline-color: #273647;
            }
            QHeaderView::section {
                background: #1b2633;
                color: #94a7bd;
                border: none;
                border-right: 1px solid #273647;
                border-bottom: 1px solid #273647;
                padding: 8px 10px;
                font-size: 11px;
                font-weight: 700;
            }
            QTreeWidget::item, QTableWidget::item {
                padding: 8px 8px;
                border: none;
            }
            QTreeWidget::item:selected, QTableWidget::item:selected {
                background: #203247;
                color: #f4f7fb;
            }
            QScrollArea {
                border: none;
                background: transparent;
            }
            QScrollArea > QWidget > QWidget {
                background: transparent;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 12px;
                margin: 6px 0px;
            }
            QScrollBar::handle:vertical {
                background: #40566e;
                border-radius: 6px;
                min-height: 36px;
            }
            QScrollBar:horizontal {
                background: transparent;
                height: 12px;
                margin: 0px 6px;
            }
            QScrollBar::handle:horizontal {
                background: #40566e;
                border-radius: 6px;
                min-width: 36px;
            }
            QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {
                background: transparent;
                border: none;
            }
            QProgressBar {
                border: 1px solid #273647;
                border-radius: 8px;
                background: #111821;
                text-align: center;
                min-height: 14px;
            }
            QProgressBar::chunk {
                background: #2f7cff;
                border-radius: 7px;
            }
            QCheckBox {
                spacing: 8px;
                font-weight: 700;
            }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border: 1px solid #314356;
                border-radius: 4px;
                background: #1b2633;
            }
            QCheckBox::indicator:checked {
                background: #2f7cff;
                border-color: #2f7cff;
            }
            QStatusBar {
                background: transparent;
                color: #94a7bd;
            }
            QSplitter::handle {
                background: transparent;
                width: 22px;
            }
            QTabWidget::pane {
                border: none;
                background: transparent;
            }
            QTabWidget {
                background: transparent;
            }
            QTabWidget > QWidget {
                background: transparent;
            }
            QStackedWidget {
                background: transparent;
            }
            QTabBar {
                background: transparent;
            }
            QTabBar::tab-bar {
                background: transparent;
                left: 0px;
            }
            QTabBar::scroller {
                background: transparent;
            }
            QTabBar::tear {
                background: transparent;
                border: none;
            }
            QTabBar::close-button {
                background: transparent;
            }
            QTabBar::tab {
                background: #161f2b;
                color: #94a7bd;
                border: 1px solid #273647;
                border-bottom: none;
                border-top-left-radius: 8px;
                border-top-right-radius: 8px;
                padding: 9px 18px;
                margin-right: 8px;
                font-weight: 700;
            }
            QTabBar::tab:selected {
                background: #1f2c3a;
                color: #f4f7fb;
                border-color: #314356;
            }
            """
        )

    def _build_ui(self):
        central = QtWidgets.QWidget()
        central.setObjectName("AppRoot")
        self.setCentralWidget(central)
        root_layout = QtWidgets.QHBoxLayout(central)
        root_layout.setContentsMargins(22, 22, 22, 22)
        root_layout.setSpacing(18)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(22)
        root_layout.addWidget(splitter)

        left_content = QtWidgets.QWidget()
        left_layout = QtWidgets.QVBoxLayout(left_content)
        left_layout.setContentsMargins(2, 0, 8, 0)
        left_layout.setSpacing(18)

        center_content = QtWidgets.QWidget()
        center_layout = QtWidgets.QVBoxLayout(center_content)
        center_layout.setContentsMargins(4, 0, 4, 0)
        center_layout.setSpacing(18)

        right_content = QtWidgets.QWidget()
        right_layout = QtWidgets.QVBoxLayout(right_content)
        right_layout.setContentsMargins(8, 0, 2, 0)
        right_layout.setSpacing(18)

        left_scroll = self._scroll_wrapper(left_content)
        right_scroll = self._scroll_wrapper(right_content)
        left_scroll.setMinimumWidth(440)
        right_scroll.setMinimumWidth(470)
        splitter.addWidget(left_scroll)

        self.workflow_tabs = QtWidgets.QTabWidget()
        self.workflow_tabs.setDocumentMode(True)
        self.workflow_tabs.setTabPosition(QtWidgets.QTabWidget.North)
        splitter.addWidget(self.workflow_tabs)
        splitter.setStretchFactor(0, 30)
        splitter.setStretchFactor(1, 70)
        splitter.setSizes([460, 1240])

        prepare_page = QtWidgets.QWidget()
        prepare_page.setObjectName("WorkflowPage")
        prepare_page.setAttribute(QtCore.Qt.WA_StyledBackground, False)
        prepare_page.setAutoFillBackground(False)
        prepare_layout = QtWidgets.QHBoxLayout(prepare_page)
        prepare_layout.setContentsMargins(0, 6, 0, 0)
        prepare_layout.setSpacing(18)
        prepare_splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        prepare_splitter.setChildrenCollapsible(False)
        prepare_splitter.setHandleWidth(22)
        prepare_layout.addWidget(prepare_splitter)
        prepare_splitter.addWidget(center_content)
        prepare_splitter.addWidget(right_scroll)
        prepare_splitter.setStretchFactor(0, 55)
        prepare_splitter.setStretchFactor(1, 45)
        prepare_splitter.setSizes([760, 540])
        self.workflow_tabs.addTab(prepare_page, "Prepare")

        beacon_page = QtWidgets.QWidget()
        beacon_page.setObjectName("WorkflowPage")
        beacon_page.setAttribute(QtCore.Qt.WA_StyledBackground, False)
        beacon_page.setAutoFillBackground(False)
        beacon_layout = QtWidgets.QHBoxLayout(beacon_page)
        beacon_layout.setContentsMargins(0, 6, 0, 0)
        beacon_layout.setSpacing(18)
        self.workflow_tabs.addTab(beacon_page, "Beacons")

        self.queue_card = FloatingCard(
            "Source Files",
            "Preview-first queue with auto-loaded sessions and drag-and-drop support.",
        )
        left_layout.addWidget(self.queue_card, 1)

        queue_controls = QtWidgets.QHBoxLayout()
        queue_controls.setSpacing(10)
        self.add_button = QtWidgets.QToolButton()
        self.add_button.setObjectName("PrimaryButton")
        self.add_button.setText("Add")
        self.add_button.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        add_menu = QtWidgets.QMenu(self)
        add_menu.addAction("Files...", self._add_files)
        add_menu.addAction("Folder...", self._add_folder)
        self.add_button.setMenu(add_menu)
        self.add_button.setMinimumWidth(86)

        self.undo_button = QtWidgets.QPushButton("Undo")
        self.undo_button.clicked.connect(self._on_undo)
        self.undo_button.setMinimumWidth(86)

        queue_controls.addWidget(self.add_button)
        queue_controls.addWidget(self.undo_button)
        queue_controls.addStretch(1)
        self.queue_card.add_layout(queue_controls)

        self.queue_widget = FileQueueWidget()
        self.queue_widget.itemSelectionChanged.connect(self._on_queue_selection_changed)
        self.queue_widget.files_dropped.connect(self._handle_dropped_paths)
        self.queue_widget.delete_pressed.connect(self._remove_selected_files)
        self.queue_card.add_widget(self.queue_widget, 1)

        self.queue_hint = QtWidgets.QLabel(
            "Rows dim while previews load. Delete removes selected files. Undo keeps loaded previews in memory when it can."
        )
        self.queue_hint.setObjectName("CardSubtitle")
        self.queue_hint.setWordWrap(True)
        self.queue_card.add_widget(self.queue_hint)

        self.settings_card = FloatingCard("Conversion Settings", "Shared output and decoder options for the queue.")
        left_layout.addWidget(self.settings_card)

        settings_grid = QtWidgets.QGridLayout()
        settings_grid.setHorizontalSpacing(10)
        settings_grid.setVerticalSpacing(10)
        self.settings_card.add_layout(settings_grid)

        self.frequency_edit = QtWidgets.QLineEdit("Auto")
        self.output_edit = QtWidgets.QLineEdit()
        self.dbc_edit = QtWidgets.QLineEdit()
        self.dbc_edit.textChanged.connect(self._on_dbc_path_changed)
        self.unit_chart_edit = QtWidgets.QLineEdit()
        self.unit_chart_edit.editingFinished.connect(self._on_unit_chart_path_changed)

        output_button = QtWidgets.QPushButton("...")
        output_button.setMinimumWidth(42)
        output_button.clicked.connect(self._browse_output)
        dbc_button = QtWidgets.QPushButton("...")
        dbc_button.setMinimumWidth(42)
        dbc_button.clicked.connect(self._browse_dbc)
        self.unit_chart_button = QtWidgets.QPushButton("...")
        self.unit_chart_button.setMinimumWidth(42)
        self.unit_chart_button.clicked.connect(self._browse_unit_chart)

        settings_grid.addWidget(self._label("Frequency"), 0, 0)
        settings_grid.addWidget(self.frequency_edit, 0, 1, 1, 2)
        settings_grid.addWidget(self._label("Output"), 1, 0)
        settings_grid.addWidget(self.output_edit, 1, 1)
        settings_grid.addWidget(output_button, 1, 2)
        settings_grid.addWidget(self._label("DBC"), 2, 0)
        settings_grid.addWidget(self.dbc_edit, 2, 1)
        settings_grid.addWidget(dbc_button, 2, 2)
        settings_grid.addWidget(self._label("Channel Chart"), 3, 0)
        settings_grid.addWidget(self.unit_chart_edit, 3, 1)
        settings_grid.addWidget(self.unit_chart_button, 3, 2)
        settings_grid.setColumnStretch(1, 1)

        self.progress_card = FloatingCard("Progress", "Convert the queue when your preview and metadata look right.")
        left_layout.addWidget(self.progress_card)

        self.progress_status = QtWidgets.QLabel("Ready")
        self.progress_status.setObjectName("SectionTitle")
        self.progress_summary = QtWidgets.QLabel("Add logs, preview speed, trim and split, then convert.")
        self.progress_summary.setObjectName("CardSubtitle")
        self.progress_summary.setWordWrap(True)
        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.convert_button = QtWidgets.QPushButton("Convert")
        self.convert_button.setObjectName("PrimaryButton")
        self.convert_button.setMinimumHeight(46)
        self.convert_button.clicked.connect(self._generate)

        self.progress_card.add_widget(self.progress_status)
        self.progress_card.add_widget(self.progress_summary)
        self.progress_card.add_widget(self.progress_bar)
        self.progress_card.add_widget(self.convert_button)

        self.preview_header = FloatingCard()
        center_layout.addWidget(self.preview_header)
        self.preview_title = QtWidgets.QLabel("Select a file to preview")
        self.preview_title.setObjectName("SectionTitle")
        self.preview_subtitle = QtWidgets.QLabel("The graph will default to the best speed channel it can find.")
        self.preview_subtitle.setObjectName("SectionSubtitle")
        self.preview_subtitle.setWordWrap(True)
        self.preview_header.add_widget(self.preview_title)
        self.preview_header.add_widget(self.preview_subtitle)

        self.preview_card = FloatingCard()
        center_layout.addWidget(self.preview_card, 1)

        preview_controls = QtWidgets.QGridLayout()
        preview_controls.setHorizontalSpacing(12)
        preview_controls.setVerticalSpacing(10)
        self.preview_card.add_layout(preview_controls)

        self.preview_channel_combo = QtWidgets.QComboBox()
        self.preview_channel_combo.currentTextChanged.connect(self._on_preview_channel_changed)
        self.motion_channel_combo = QtWidgets.QComboBox()
        self.motion_channel_combo.currentTextChanged.connect(self._on_motion_channel_changed)

        preview_controls.addWidget(self._label("Preview Channel"), 0, 0)
        preview_controls.addWidget(self._label("Split Source"), 0, 1)
        preview_controls.addWidget(self.preview_channel_combo, 1, 0)
        preview_controls.addWidget(self.motion_channel_combo, 1, 1)
        preview_controls.setColumnStretch(0, 1)
        preview_controls.setColumnStretch(1, 1)

        self.plot_widget = PlotPreviewWidget()
        self.plot_widget.range_selected.connect(self._on_plot_range_selected)
        self.preview_card.add_widget(self.plot_widget, 1)

        preview_footer = QtWidgets.QHBoxLayout()
        preview_footer.setSpacing(10)
        self.selection_chip = InfoChip("No range selected")
        self.motion_chip = InfoChip("Waiting for file")
        self.preview_note_chip = InfoChip("Preview hidden for multi-select.")
        preview_footer.addWidget(self.selection_chip)
        preview_footer.addWidget(self.motion_chip)
        preview_footer.addWidget(self.preview_note_chip, 1)
        self.preview_card.add_layout(preview_footer)

        self.split_card = FloatingCard(
            "Trim & Split",
            "Split defaults to the best detected drive state, RPM, or speed channel. Select a row and drag on the graph to adjust it, or use + to add one.",
        )
        right_layout.addWidget(self.split_card)

        self.segment_table = SegmentTableWidget()
        self.segment_table.itemSelectionChanged.connect(self._on_segment_selection_changed)
        self.segment_table.cellChanged.connect(self._on_segment_cell_changed)
        self.segment_table.delete_pressed.connect(self._remove_selected_segment)
        self.split_card.add_widget(self.segment_table)

        split_buttons = QtWidgets.QHBoxLayout()
        split_buttons.setSpacing(8)
        self.add_segment_button = QtWidgets.QPushButton("+")
        self.add_segment_button.setMinimumWidth(44)
        self.add_segment_button.clicked.connect(self._add_segment_row)
        self.remove_segment_button = QtWidgets.QPushButton("-")
        self.remove_segment_button.setMinimumWidth(44)
        self.remove_segment_button.clicked.connect(self._remove_selected_segment)
        self.auto_split_button = QtWidgets.QPushButton("Split")
        self.auto_split_button.setMinimumWidth(78)
        self.auto_split_button.clicked.connect(self._auto_split_selected)
        self.reset_segments_button = QtWidgets.QPushButton("Full")
        self.reset_segments_button.setMinimumWidth(70)
        self.reset_segments_button.clicked.connect(self._reset_selected_ranges)
        self.make_files_button = QtWidgets.QPushButton("Make Files")
        self.make_files_button.setObjectName("PrimaryButton")
        self.make_files_button.setMinimumWidth(110)
        self.make_files_button.clicked.connect(self._apply_segment_plan_to_queue)

        split_buttons.addWidget(self.add_segment_button)
        split_buttons.addWidget(self.remove_segment_button)
        split_buttons.addWidget(self.auto_split_button)
        split_buttons.addWidget(self.reset_segments_button)
        split_buttons.addWidget(self.make_files_button)
        self.split_card.add_layout(split_buttons)

        self.segment_hint = QtWidgets.QLabel(
            "Double-click Start or End to type exact times. The Length column updates automatically."
        )
        self.segment_hint.setObjectName("CardSubtitle")
        self.segment_hint.setWordWrap(True)
        self.split_card.add_widget(self.segment_hint)

        self.metadata_card = FloatingCard(
            "MoTeC Parameters",
            "All MoTeC metadata fields are available here. Multi-select applies edited fields to every selected file.",
        )
        right_layout.addWidget(self.metadata_card, 1)

        self.metadata_editor = MetadataEditor()
        self.metadata_editor.field_edited.connect(self._mark_metadata_dirty)
        self.metadata_card.add_widget(self.metadata_editor)

        self.metadata_apply_button = QtWidgets.QPushButton("Apply Metadata")
        self.metadata_apply_button.setObjectName("PrimaryButton")
        self.metadata_apply_button.setMinimumHeight(46)
        self.metadata_apply_button.clicked.connect(self._apply_metadata_to_selected)
        self.metadata_card.add_widget(self.metadata_apply_button)

        self.beacon_card = FloatingCard(
            "GPS Beacons",
            "Select one or more prepared files, draw one primary start-finish line, then add any number of secondary split lines for distance synchronization.",
        )
        beacon_layout.addWidget(self.beacon_card, 1)

        beacon_header = QtWidgets.QGridLayout()
        beacon_header.setHorizontalSpacing(10)
        beacon_header.setVerticalSpacing(10)
        self.beacon_primary_mode_button = QtWidgets.QPushButton("Primary")
        self.beacon_primary_mode_button.setCheckable(True)
        self._fit_button(self.beacon_primary_mode_button, "Draw or replace the start-finish lap beacon.")
        self.beacon_primary_mode_button.clicked.connect(lambda: self._set_beacon_draw_mode("replace_primary"))
        self.beacon_secondary_mode_button = QtWidgets.QPushButton("Add Split")
        self.beacon_secondary_mode_button.setCheckable(True)
        self._fit_button(self.beacon_secondary_mode_button, "Add another secondary split beacon.")
        self.beacon_secondary_mode_button.clicked.connect(lambda: self._set_beacon_draw_mode("add_secondary"))
        self.beacon_replace_button = QtWidgets.QPushButton("Replace")
        self.beacon_replace_button.setCheckable(True)
        self._fit_button(self.beacon_replace_button, "Replace the selected beacon row.")
        self.beacon_replace_button.clicked.connect(lambda: self._set_beacon_draw_mode("replace_selected"))
        self.clear_beacon_button = QtWidgets.QPushButton("Clear")
        self._fit_button(self.clear_beacon_button, "Clear all beacons from the selected files.")
        self.clear_beacon_button.clicked.connect(self._clear_selected_beacons)
        self._add_button_grid_row(
            beacon_header,
            [
                self.beacon_primary_mode_button,
                self.beacon_secondary_mode_button,
                self.beacon_replace_button,
                self.clear_beacon_button,
            ],
            0,
        )
        self.beacon_card.add_layout(beacon_header)

        self.beacon_map_widget = BeaconMapWidget()
        self.beacon_map_widget.line_drawn.connect(self._on_beacon_line_drawn)
        self.beacon_card.add_widget(self.beacon_map_widget, 1)

        self.beacon_hint = QtWidgets.QLabel(
            "Draw a short line across the track near start-finish for the primary beacon. After that, switch to secondary mode to add split beacons without replacing the lap beacon."
        )
        self.beacon_hint.setObjectName("CardSubtitle")
        self.beacon_hint.setWordWrap(True)
        self.beacon_card.body_layout.insertWidget(2, self.beacon_hint)

        beacon_stats_layout = QtWidgets.QGridLayout()
        beacon_stats_layout.setHorizontalSpacing(10)
        beacon_stats_layout.setVerticalSpacing(8)
        self.beacon_files_chip = InfoChip("Files 0")
        self.beacon_primary_chip = InfoChip("Primary 0")
        self.beacon_secondary_chip = InfoChip("Secondary 0")
        self.beacon_laps_chip = InfoChip("Full Laps 0")
        self._add_button_grid_row(
            beacon_stats_layout,
            [
                self.beacon_files_chip,
                self.beacon_primary_chip,
                self.beacon_secondary_chip,
                self.beacon_laps_chip,
            ],
            0,
        )
        self.beacon_card.body_layout.insertLayout(3, beacon_stats_layout)

        track_cut_controls = QtWidgets.QGridLayout()
        track_cut_controls.setHorizontalSpacing(10)
        track_cut_controls.setVerticalSpacing(10)
        self.new_track_cut_button = QtWidgets.QPushButton("New Cut")
        self._fit_button(self.new_track_cut_button, "Start a new beacon layout.")
        self.new_track_cut_button.clicked.connect(self._new_track_cut)
        self.load_track_cut_button = QtWidgets.QPushButton("Load Cut")
        self._fit_button(self.load_track_cut_button, "Load a saved track cut JSON file.")
        self.load_track_cut_button.clicked.connect(self._load_track_cut)
        self.save_track_cut_button = QtWidgets.QPushButton("Save Cut")
        self._fit_button(self.save_track_cut_button, "Save the shared beacon layout to JSON.")
        self.save_track_cut_button.clicked.connect(self._save_track_cut)
        self.satellite_toggle = QtWidgets.QCheckBox("Satellite")
        self.satellite_toggle.setToolTip("Show satellite imagery behind the GPS map when network access is available.")
        self.satellite_toggle.toggled.connect(self._refresh_beacon_editor)
        self._add_button_grid_row(
            track_cut_controls,
            [
                self.new_track_cut_button,
                self.load_track_cut_button,
                self.save_track_cut_button,
                self.satellite_toggle,
            ],
            0,
        )
        self.beacon_card.body_layout.insertLayout(4, track_cut_controls)

        self.track_cut_status = QtWidgets.QLabel("Track cut automation is off.")
        self.track_cut_status.setObjectName("CardSubtitle")
        self.track_cut_status.setWordWrap(True)
        self.beacon_card.body_layout.insertWidget(5, self.track_cut_status)

        beacon_sidebar = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        beacon_sidebar.setChildrenCollapsible(False)
        beacon_sidebar.setHandleWidth(18)
        beacon_layout.addWidget(beacon_sidebar)

        self.beacon_list_card = FloatingCard(
            "Beacon Lines",
            "Select a saved beacon row to replace, delete, or reorder it. The lap preview below always follows the primary start-finish beacon.",
        )
        self.beacon_list_summary = QtWidgets.QLabel("No beacons are saved yet.")
        self.beacon_list_summary.setObjectName("CardSubtitle")
        self.beacon_list_summary.setWordWrap(True)
        self.beacon_list_card.add_widget(self.beacon_list_summary)

        beacon_list_actions = QtWidgets.QGridLayout()
        beacon_list_actions.setHorizontalSpacing(10)
        beacon_list_actions.setVerticalSpacing(10)
        self.beacon_delete_button = QtWidgets.QPushButton("Delete")
        self._fit_button(self.beacon_delete_button, "Delete the selected beacon.")
        self.beacon_delete_button.clicked.connect(self._delete_selected_beacon)
        self.beacon_move_up_button = QtWidgets.QPushButton("Up")
        self._fit_button(self.beacon_move_up_button, "Move the selected secondary beacon up.", minimum_width=82)
        self.beacon_move_up_button.clicked.connect(lambda: self._move_selected_beacon(-1))
        self.beacon_move_down_button = QtWidgets.QPushButton("Down")
        self._fit_button(self.beacon_move_down_button, "Move the selected secondary beacon down.", minimum_width=82)
        self.beacon_move_down_button.clicked.connect(lambda: self._move_selected_beacon(1))
        self._add_button_grid_row(
            beacon_list_actions,
            [
                self.beacon_delete_button,
                self.beacon_move_up_button,
                self.beacon_move_down_button,
            ],
            0,
            columns=3,
        )
        self.beacon_list_card.add_layout(beacon_list_actions)

        self.beacon_definition_table = BeaconDefinitionTableWidget()
        self.beacon_definition_table.itemSelectionChanged.connect(self._on_beacon_definition_selection_changed)
        self.beacon_definition_table.delete_pressed.connect(self._delete_selected_beacon)
        self.beacon_list_card.add_widget(self.beacon_definition_table, 1)
        beacon_sidebar.addWidget(self.beacon_list_card)

        self.beacon_table_card = FloatingCard(
            "Lap Preview",
            "Rows below are full laps only: each one runs from one primary start-finish crossing to the next within a file.",
        )
        beacon_sidebar.addWidget(self.beacon_table_card)

        self.beacon_summary = QtWidgets.QLabel("Draw a primary start-finish beacon to preview laps.")
        self.beacon_summary.setObjectName("CardSubtitle")
        self.beacon_summary.setWordWrap(True)
        self.beacon_table_card.add_widget(self.beacon_summary)

        self.beacon_table = LapPreviewTableWidget()
        self.beacon_table_card.add_widget(self.beacon_table, 1)
        beacon_sidebar.setStretchFactor(0, 42)
        beacon_sidebar.setStretchFactor(1, 58)
        beacon_sidebar.setSizes([260, 420])
        beacon_layout.setStretch(0, 58)
        beacon_layout.setStretch(1, 42)

        self._set_editor_enabled(False, single_preview=False)
        self._sync_beacon_draw_mode_buttons()
        self._update_undo_button_state()

    def _scroll_wrapper(self, widget):
        scroll = QtWidgets.QScrollArea()
        scroll.setWidget(widget)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        widget.setAttribute(QtCore.Qt.WA_StyledBackground, False)
        widget.setAutoFillBackground(False)
        viewport_palette = scroll.viewport().palette()
        viewport_palette.setColor(QtGui.QPalette.Window, QtGui.QColor(APP_BG))
        scroll.viewport().setPalette(viewport_palette)
        scroll.viewport().setAutoFillBackground(True)
        return scroll

    def _label(self, text):
        label = QtWidgets.QLabel(text)
        label.setObjectName("FieldLabel")
        return label

    def _fit_button(self, button, tooltip="", minimum_width=112):
        if tooltip:
            button.setToolTip(tooltip)
        button.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        text_width = button.fontMetrics().horizontalAdvance(button.text())
        button.setMinimumWidth(max(minimum_width, text_width + 34))
        button.setMinimumHeight(40)
        return button

    def _add_button_grid_row(self, layout, widgets, row, columns=4):
        for index, widget in enumerate(widgets):
            layout.addWidget(widget, row, index % columns)
        for column in range(columns):
            layout.setColumnStretch(column, 1)

    def _bind_shortcuts(self):
        undo_shortcut = QtGui.QShortcut(QtGui.QKeySequence.Undo, self)
        undo_shortcut.activated.connect(self._on_undo)

    def _new_item_id(self):
        item_id = "qt-item-%04d" % self.next_item_number
        self.next_item_number += 1
        return item_id

    def _loaded_preview_bytes(self, items=None):
        total_bytes = 0
        for item in items or self.file_items.values():
            if item.preview_log is None:
                continue
            try:
                total_bytes += os.path.getsize(item.path)
            except OSError:
                continue
        return total_bytes

    def _capture_queue_snapshot(self):
        keep_loaded_previews = self._loaded_preview_bytes() <= UNDO_PREVIEW_LIMIT_BYTES
        ordered_items = []
        for index in range(self.queue_widget.topLevelItemCount()):
            row_item = self.queue_widget.topLevelItem(index)
            item_id = row_item.data(0, QtCore.Qt.UserRole)
            if item_id not in self.file_items:
                continue
            source_item = self.file_items[item_id]
            copied_item = copy.copy(source_item)
            copied_item.settings = source_item.settings.copy()
            copied_item.outputs = list(source_item.outputs)
            copied_item.preview_channels = list(source_item.preview_channels)
            copied_item.preview_loading = False
            copied_item.preview_token = 0
            if not keep_loaded_previews:
                copied_item.preview_log = None
                copied_item.preview_channels = []
            if copied_item.preview_log is None and not copied_item.preview_error and copied_item.status != "Done":
                copied_item.status = "Queued"
                copied_item.detail = ""
            ordered_items.append(copied_item)
        return {
            "items": ordered_items,
            "selected_ids": [row.data(0, QtCore.Qt.UserRole) for row in self.queue_widget.selectedItems()],
            "current_id": self.current_preview_id,
            "next_item_number": self.next_item_number,
            "keep_loaded_previews": keep_loaded_previews,
            "active_track_cut": copy.deepcopy(self.active_track_cut),
        }

    def _push_undo_state(self):
        self.undo_stack.append(self._capture_queue_snapshot())
        if len(self.undo_stack) > self.max_undo_steps:
            self.undo_stack = self.undo_stack[-self.max_undo_steps :]
        self._update_undo_button_state()

    def _restore_snapshot(self, snapshot):
        self.file_items.clear()
        self.row_items.clear()
        self.queue_widget.clear()
        self.next_item_number = snapshot["next_item_number"]
        self.preview_request_id = None
        self.current_preview_id = None
        self.pending_segment_active = False
        self.pending_segment_values = [None, None]
        self.active_track_cut = copy.deepcopy(snapshot.get("active_track_cut"))
        self.preview_series_cache.clear()
        self.active_range_cache.clear()
        self.gps_trace_cache.clear()

        for item in snapshot["items"]:
            self.file_items[item.item_id] = item
            row_item = QtWidgets.QTreeWidgetItem()
            row_item.setData(0, QtCore.Qt.UserRole, item.item_id)
            self.queue_widget.addTopLevelItem(row_item)
            self.row_items[item.item_id] = row_item
            self._refresh_queue_row(item.item_id)

        selected_ids = set(snapshot["selected_ids"])
        first_selected = None
        for item_id, row_item in self.row_items.items():
            if item_id in selected_ids:
                row_item.setSelected(True)
                if first_selected is None:
                    first_selected = row_item
        if first_selected is not None:
            self.queue_widget.setCurrentItem(first_selected)
            self.queue_widget.scrollToItem(first_selected)

        self._on_queue_selection_changed()
        self._update_undo_button_state()
        self._update_track_cut_status()

        if not snapshot["keep_loaded_previews"]:
            for item in self.file_items.values():
                if item.preview_log is None and not item.preview_error:
                    self._load_preview_for_item(item, show_placeholder=False)

    def _update_undo_button_state(self):
        self.undo_button.setEnabled((not self.generation_running) and bool(self.undo_stack))

    def _on_undo(self):
        focus_widget = self.focusWidget()
        if isinstance(focus_widget, (QtWidgets.QLineEdit, QtWidgets.QPlainTextEdit, QtWidgets.QComboBox)):
            return
        if not self.undo_stack:
            return
        snapshot = self.undo_stack.pop()
        self._restore_snapshot(snapshot)
        self.progress_summary.setText("Undid the last queue change.")

    def _row_state_color(self, item):
        if item.preview_loading or (item.preview_log is None and not item.preview_error):
            return APP_MUTED
        if item.status == "Error" or item.preview_error:
            return APP_ERROR
        if item.status not in {"Preview Ready", "Queued", "Done"}:
            return APP_ACCENT_ALT
        return APP_TEXT

    def _refresh_queue_row(self, item_id):
        if item_id not in self.file_items or item_id not in self.row_items:
            return
        item = self.file_items[item_id]
        row_item = self.row_items[item_id]
        row_item.setText(0, item.name)
        row_item.setText(1, item.detected_type or "-")
        row_item.setText(2, item.duration_text)
        row_item.setText(3, item.size_text)
        row_item.setToolTip(0, "%s\n%s" % (item.status, item.detail or item.path))
        color = QtGui.QColor(self._row_state_color(item))
        brush = QtGui.QBrush(color)
        for column in range(4):
            row_item.setForeground(column, brush)

    def _selected_items(self):
        selected = []
        for row_item in self.queue_widget.selectedItems():
            item_id = row_item.data(0, QtCore.Qt.UserRole)
            if item_id in self.file_items:
                selected.append(self.file_items[item_id])
        return selected

    def _handle_dropped_paths(self, paths):
        if paths:
            self._push_undo_state()
        for path in paths:
            self._add_input_path(path)

    def _add_files(self):
        paths, _selected_filter = QtWidgets.QFileDialog.getOpenFileNames(
            self,
            "Select supported logs",
            "",
            "Supported Logs (*.csv *.xrk *.xrz *.log);;CSV Logs (*.csv);;AIM Logs (*.xrk *.xrz);;CAN Logs (*.log)",
        )
        if paths:
            self._push_undo_state()
        for path in paths:
            self._add_input_path(path)

    def _add_folder(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Select a folder containing log files")
        if not folder:
            return
        self._push_undo_state()
        for file_path in flatten_input_paths([folder]):
            self._add_input_path(file_path)

    def _add_input_path(self, path):
        if not path:
            return

        expanded_path = os.path.expanduser(path)
        if os.path.isdir(expanded_path):
            for file_path in flatten_input_paths([expanded_path]):
                self._add_input_path(file_path)
            return

        if not os.path.isfile(expanded_path):
            return

        detected_type = detect_log_type(expanded_path)
        if detected_type is None:
            return

        if any(item.path == expanded_path and item.derived_from is None for item in self.file_items.values()):
            return

        item = QtFileItem(
            item_id=self._new_item_id(),
            path=expanded_path,
            detected_type=detected_type,
        )
        self.file_items[item.item_id] = item
        row_item = QtWidgets.QTreeWidgetItem()
        row_item.setData(0, QtCore.Qt.UserRole, item.item_id)
        self.queue_widget.addTopLevelItem(row_item)
        self.row_items[item.item_id] = row_item
        self._refresh_queue_row(item.item_id)

        if not self.output_edit.text().strip():
            self.output_edit.setText(os.path.dirname(expanded_path))

        self._load_preview_for_item(item, show_placeholder=False)

    def _remove_selected_files(self):
        selected_items = self._selected_items()
        if not selected_items:
            return
        self._push_undo_state()
        for item in selected_items:
            row_item = self.row_items.pop(item.item_id, None)
            if row_item is not None:
                index = self.queue_widget.indexOfTopLevelItem(row_item)
                self.queue_widget.takeTopLevelItem(index)
            self.file_items.pop(item.item_id, None)
        self._on_queue_selection_changed()

    def _browse_output(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Select output folder")
        if path:
            self.output_edit.setText(path)

    def _browse_dbc(self):
        path, _selected = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select DBC file",
            "",
            "DBC Files (*.dbc);;All Files (*.*)",
        )
        if path:
            self.dbc_edit.setText(path)

    def _browse_unit_chart(self):
        path, _selected = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select channel chart",
            "",
            "CSV Files (*.csv);;All Files (*.*)",
        )
        if path:
            self.unit_chart_edit.setText(path)
            self._on_unit_chart_path_changed()

    def _on_dbc_path_changed(self):
        dbc_path = self.dbc_edit.text().strip()
        for item in self.file_items.values():
            if item.detected_type != "CAN":
                continue
            self._clear_preview_caches_for_item(item.item_id)
            item.preview_log = None
            item.preview_channels = []
            item.preview_error = ""
            item.preview_loading = False
            item.status = "Queued"
            self._refresh_queue_row(item.item_id)
            if dbc_path:
                self._load_preview_for_item(item, force_reload=True, show_placeholder=(item.item_id == self.current_preview_id))

    def _on_unit_chart_path_changed(self):
        for item in self.file_items.values():
            self.preview_token_counter += 1
            item.preview_token = self.preview_token_counter
            self._clear_preview_caches_for_item(item.item_id)
            item.preview_log = None
            item.preview_channels = []
            item.preview_error = ""
            item.preview_loading = False
            if item.status == "Preview Ready":
                item.status = "Queued"
                item.detail = ""
            self._refresh_queue_row(item.item_id)

        selected_items = self._selected_items()
        for index, item in enumerate(selected_items):
            self._load_preview_for_item(
                item,
                force_reload=True,
                show_placeholder=(index == 0 and len(selected_items) == 1),
            )

    def _load_preview_for_item(self, item, force_reload=False, show_placeholder=True):
        if item.preview_log is not None and not force_reload:
            if show_placeholder:
                self._show_single_item_preview(item)
            return

        if item.detected_type == "CAN" and not self.dbc_edit.text().strip():
            item.preview_loading = False
            item.status = "Queued"
            if show_placeholder:
                item.preview_error = "A DBC file is required to preview CAN logs."
                self.plot_widget.clear_preview(item.preview_error, "Provide a DBC to decode CAN channels.")
                self.progress_summary.setText(item.preview_error)
            else:
                item.preview_error = ""
            self._refresh_queue_row(item.item_id)
            return

        if item.preview_loading:
            if show_placeholder:
                self.plot_widget.clear_preview("Loading preview for %s..." % item.name, item.path)
            return

        item.preview_loading = True
        item.status = "Loading Preview"
        item.preview_error = ""
        self.preview_token_counter += 1
        item.preview_token = self.preview_token_counter
        self._clear_preview_caches_for_item(item.item_id)
        self._refresh_queue_row(item.item_id)

        if show_placeholder:
            self.preview_request_id = item.item_id
            self.plot_widget.clear_preview("Loading preview for %s..." % item.name, item.path)

        task = PreviewLoadTask(
            item.item_id,
            item.preview_token,
            item.path,
            item.detected_type,
            self.dbc_edit.text().strip(),
            self.unit_chart_edit.text().strip(),
        )
        task.signals.preview_finished.connect(self._finish_preview_load)
        self.preview_pool.start(task)

    @QtCore.Slot(str, int, object, str)
    def _finish_preview_load(self, item_id, preview_token, preview_log, error_message):
        if self.closed or item_id not in self.file_items:
            return

        item = self.file_items[item_id]
        if item.preview_token != preview_token:
            return

        item.preview_loading = False
        if error_message:
            item.preview_log = None
            item.preview_channels = []
            item.preview_error = error_message
            item.status = "Error"
            self._refresh_queue_row(item_id)
            if self.preview_request_id == item_id:
                self.plot_widget.clear_preview(error_message, item.path)
                self.progress_summary.setText(error_message)
            if any(selected_item.item_id == item_id for selected_item in self._selected_items()):
                self._refresh_beacon_editor()
            return

        item.preview_log = preview_log
        item.preview_channels = preview_log.channel_names()
        item.duration = preview_log.duration()
        item.status = "Preview Ready"
        item.preview_error = ""
        self._clear_preview_caches_for_item(item_id)

        if item.settings.preview_channel not in item.preview_channels:
            item.settings.preview_channel = preview_log.infer_speed_channel() or (item.preview_channels[0] if item.preview_channels else "")
        if item.settings.motion_channel not in item.preview_channels:
            item.settings.motion_channel = preview_log.infer_split_channel() or item.settings.preview_channel
        if not item.settings.segment_ranges and item.derived_from is not None:
            item.settings.segment_ranges = [(preview_log.start(), preview_log.end())]
        if self.active_track_cut is not None:
            self._apply_track_cut_to_items(self.active_track_cut, [item], refresh=False)

        self._refresh_queue_row(item_id)
        selected_items = self._selected_items()
        if len(selected_items) == 1 and selected_items[0].item_id == item_id:
            self._populate_metadata_editor(selected_items)
            self._show_single_item_preview(item)
        if any(selected_item.item_id == item_id for selected_item in selected_items):
            self._refresh_beacon_editor()

    def _set_editor_enabled(self, enabled, single_preview):
        trim_enabled = enabled and single_preview
        metadata_enabled = enabled
        preview_enabled = enabled and single_preview
        beacon_enabled = enabled

        self.metadata_editor.set_enabled(metadata_enabled)
        self.metadata_apply_button.setEnabled(metadata_enabled)
        self.preview_channel_combo.setEnabled(preview_enabled)
        self.motion_channel_combo.setEnabled(preview_enabled)
        for button in (
            self.add_segment_button,
            self.remove_segment_button,
            self.auto_split_button,
            self.reset_segments_button,
            self.make_files_button,
        ):
            button.setEnabled(trim_enabled)
        self.segment_table.setEnabled(trim_enabled)
        self.beacon_primary_mode_button.setEnabled(beacon_enabled)
        self.beacon_secondary_mode_button.setEnabled(beacon_enabled)
        self.beacon_replace_button.setEnabled(beacon_enabled)
        self.beacon_delete_button.setEnabled(beacon_enabled)
        self.beacon_move_up_button.setEnabled(beacon_enabled)
        self.beacon_move_down_button.setEnabled(beacon_enabled)
        self.beacon_definition_table.setEnabled(beacon_enabled)
        self.clear_beacon_button.setEnabled(beacon_enabled)
        self.new_track_cut_button.setEnabled(beacon_enabled)
        self.load_track_cut_button.setEnabled(True)
        self.save_track_cut_button.setEnabled(beacon_enabled)
        self.satellite_toggle.setEnabled(beacon_enabled)
        self._refresh_beacon_action_state()

    def _mark_metadata_dirty(self, field_name):
        self.metadata_dirty_fields.add(field_name)

    def _populate_metadata_editor(self, selected_items):
        self.editor_loading = True
        try:
            if not selected_items:
                self.metadata_editor.set_values({field_name: "" for field_name, _label in METADATA_FIELDS})
                self.preview_channel_combo.blockSignals(True)
                self.motion_channel_combo.blockSignals(True)
                self.preview_channel_combo.clear()
                self.motion_channel_combo.clear()
                self.preview_channel_combo.blockSignals(False)
                self.motion_channel_combo.blockSignals(False)
                self.pending_segment_active = False
                self.pending_segment_values = [None, None]
                self._populate_segment_table([])
                return

            values = {}
            for field_name, _label in METADATA_FIELDS:
                unique_values = {getattr(item.settings, field_name) for item in selected_items}
                values[field_name] = unique_values.pop() if len(unique_values) == 1 else ""
            self.metadata_editor.set_values(values)

            if len(selected_items) == 1:
                item = selected_items[0]
                self.preview_channel_combo.blockSignals(True)
                self.motion_channel_combo.blockSignals(True)
                self.preview_channel_combo.clear()
                self.motion_channel_combo.clear()
                self.preview_channel_combo.addItems(item.preview_channels)
                self.motion_channel_combo.addItems(item.preview_channels)
                if item.settings.preview_channel:
                    self.preview_channel_combo.setCurrentText(item.settings.preview_channel)
                if item.settings.motion_channel:
                    self.motion_channel_combo.setCurrentText(item.settings.motion_channel)
                self.preview_channel_combo.blockSignals(False)
                self.motion_channel_combo.blockSignals(False)
                self._populate_segment_table(item.settings.segment_ranges)
            else:
                self.pending_segment_active = False
                self.pending_segment_values = [None, None]
                self.preview_channel_combo.blockSignals(True)
                self.motion_channel_combo.blockSignals(True)
                self.preview_channel_combo.clear()
                self.motion_channel_combo.clear()
                self.preview_channel_combo.blockSignals(False)
                self.motion_channel_combo.blockSignals(False)
                self._populate_segment_table([])
        finally:
            self.editor_loading = False

    def _clear_preview_caches_for_item(self, item_id):
        self.preview_series_cache = {
            cache_key: value
            for cache_key, value in self.preview_series_cache.items()
            if cache_key[0] != item_id
        }
        self.active_range_cache = {
            cache_key: value
            for cache_key, value in self.active_range_cache.items()
            if cache_key[0] != item_id
        }
        self.gps_trace_cache.pop(item_id, None)

    def _cached_preview_series(self, item, channel_name):
        if item.preview_log is None or not channel_name:
            return [], []
        cache_key = (item.item_id, item.preview_token, channel_name)
        cached = self.preview_series_cache.get(cache_key)
        if cached is not None:
            return cached
        channel = item.preview_log.get_channel(channel_name)
        series = preview_series_for_channel(channel)
        self.preview_series_cache[cache_key] = series
        return series

    def _cached_active_range(self, item, channel_name):
        if item.preview_log is None or not channel_name:
            return None, None
        cache_key = (item.item_id, item.preview_token, channel_name)
        cached = self.active_range_cache.get(cache_key)
        if cached is not None:
            return cached
        channel = item.preview_log.get_channel(channel_name)
        active_range = detect_active_range(channel)
        self.active_range_cache[cache_key] = active_range
        return active_range

    def _gps_trace_for_item(self, item):
        if item.preview_log is None:
            raise ValueError("Preview is still loading.")
        cached = self.gps_trace_cache.get(item.item_id)
        if cached is not None and cached[0] == item.preview_token:
            if cached[2]:
                raise ValueError(cached[2])
            return cached[1]
        try:
            gps_trace = build_gps_trace(item.preview_log)
        except Exception as exc:
            error_message = str(exc)
            self.gps_trace_cache[item.item_id] = (item.preview_token, None, error_message)
            raise ValueError(error_message) from exc
        self.gps_trace_cache[item.item_id] = (item.preview_token, gps_trace, "")
        return gps_trace

    def _selected_track_cut_name(self):
        if self.active_track_cut is None:
            return ""
        track_cut_name = self.active_track_cut.get("name", "").strip()
        if track_cut_name:
            return track_cut_name
        track_cut_path = self.active_track_cut.get("path", "").strip()
        if track_cut_path:
            return Path(track_cut_path).stem
        return "Unsaved Track Cut"

    def _update_track_cut_status(self):
        if self.active_track_cut is None:
            self.track_cut_status.setText("Track cut automation is off.")
            return
        track_cut_name = self._selected_track_cut_name()
        secondary_count = len(self.active_track_cut.get("secondary_lines", []) or [])
        self.track_cut_status.setText(
            "%s is active and will auto-apply to newly loaded files. Primary plus %d secondary split line(s)."
            % (track_cut_name, secondary_count)
        )

    def _shared_track_cut_definition(self, items):
        shared_primary = self._shared_beacon_line(items)
        if shared_primary is None:
            return None
        shared_secondary = self._shared_secondary_beacon_lines(items)
        if shared_secondary is None:
            return None
        return {
            "version": 1,
            "name": self._selected_track_cut_name(),
            "primary_line": shared_primary,
            "secondary_lines": list(shared_secondary),
        }

    def _sync_active_track_cut_from_selection(self, items=None):
        selected_items = items if items is not None else self._selected_items()
        if not selected_items:
            self._update_track_cut_status()
            return
        shared_track_cut = self._shared_track_cut_definition(selected_items)
        if shared_track_cut is not None:
            if self.active_track_cut is not None:
                shared_track_cut["path"] = self.active_track_cut.get("path", "")
                if not shared_track_cut["name"]:
                    shared_track_cut["name"] = self.active_track_cut.get("name", "")
            self.active_track_cut = shared_track_cut
        self._update_track_cut_status()

    def _apply_track_cut_to_items(self, track_cut, items, *, push_undo=False, refresh=True):
        if not items:
            return 0, 0
        gps_pairs, _skipped = self._gps_traces_for_items(items)
        if not gps_pairs:
            return 0, 0
        if push_undo:
            self._push_undo_state()

        primary_line = tuple(track_cut["primary_line"])
        secondary_lines = [tuple(geo_line) for geo_line in track_cut.get("secondary_lines", []) or []]
        traces = [trace for _item, trace in gps_pairs]
        _preview_rows, primary_crossings = beacon_preview_rows(traces, primary_line)
        secondary_crossings = self._secondary_crossings_for_lines(traces, secondary_lines) if secondary_lines else {}

        total_primary = 0
        total_secondary = 0
        for item, trace in gps_pairs:
            item.settings.beacon_line = primary_line
            item.settings.beacon_markers = [crossing.time for crossing in primary_crossings.get(trace.name, [])]
            item.settings.secondary_beacon_lines = list(secondary_lines)
            item.settings.secondary_beacon_markers = []
            for line_index in range(len(secondary_lines)):
                markers = [
                    crossing.time
                    for crossing_index, crossing in secondary_crossings.get(trace.name, [])
                    if crossing_index == line_index
                ]
                item.settings.secondary_beacon_markers.append(markers)
                total_secondary += len(markers)
            total_primary += len(item.settings.beacon_markers)

        self.active_track_cut = {
            "version": track_cut.get("version", 1),
            "name": track_cut.get("name", "").strip(),
            "path": track_cut.get("path", "").strip(),
            "primary_line": primary_line,
            "secondary_lines": list(secondary_lines),
        }
        self._update_track_cut_status()
        if refresh:
            self._refresh_beacon_editor()
        return total_primary, total_secondary

    def _new_track_cut(self):
        selected_items = self._selected_items()
        if selected_items:
            self._push_undo_state()
            for item in selected_items:
                item.settings.beacon_line = None
                item.settings.beacon_markers = []
                item.settings.secondary_beacon_lines = []
                item.settings.secondary_beacon_markers = []
            self.beacon_selected_key = None
            self.beacon_draw_mode = "replace_primary"
            self._sync_beacon_draw_mode_buttons()
            self._refresh_beacon_editor()
        self.active_track_cut = None
        self._update_track_cut_status()
        self.progress_summary.setText("Started a new track cut. Draw a new primary line or load a saved config.")

    def _load_track_cut(self):
        path, _selected = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Load track cut",
            "",
            TRACK_CUT_FILE_FILTER,
        )
        if not path:
            return
        track_cut = load_track_cut_config(path)
        self.active_track_cut = track_cut
        self._update_track_cut_status()
        selected_items = self._selected_items()
        if selected_items:
            primary_count, secondary_count = self._apply_track_cut_to_items(track_cut, selected_items, push_undo=True)
            self.progress_summary.setText(
                "Loaded %s and applied %d primary plus %d secondary crossing(s)."
                % (self._selected_track_cut_name(), primary_count, secondary_count)
            )
        else:
            self.active_track_cut = track_cut
            self._update_track_cut_status()
            self.progress_summary.setText(
                "Loaded %s. It will auto-apply to newly loaded files with GPS."
                % self._selected_track_cut_name()
            )

    def _save_track_cut(self):
        selected_items = self._selected_items()
        shared_track_cut = self._shared_track_cut_definition(selected_items)
        if shared_track_cut is None:
            QtWidgets.QMessageBox.warning(
                self,
                "No Shared Track Cut",
                "Select file(s) that share one primary beacon and one shared secondary set before saving a track cut.",
            )
            return
        default_name = self._selected_track_cut_name() or "track_cut"
        default_path = str(Path(self.output_edit.text().strip() or os.getcwd()) / ("%s.json" % default_name.replace(" ", "_")))
        path, _selected = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Save track cut",
            default_path,
            TRACK_CUT_FILE_FILTER,
        )
        if not path:
            return
        saved_path = save_track_cut_config(
            path,
            shared_track_cut["primary_line"],
            shared_track_cut["secondary_lines"],
            name=default_name,
            source_path=selected_items[0].path if selected_items else "",
        )
        self.active_track_cut = build_track_cut_config(
            shared_track_cut["primary_line"],
            shared_track_cut["secondary_lines"],
            name=default_name,
            source_path=selected_items[0].path if selected_items else "",
        )
        self.active_track_cut["path"] = saved_path
        self._update_track_cut_status()
        self.progress_summary.setText("Saved %s." % saved_path)

    def _gps_traces_for_items(self, items):
        gps_pairs = []
        skipped = []
        for item in items:
            if item.preview_log is None:
                skipped.append((item.name, "Preview is still loading."))
                continue
            try:
                gps_trace = self._gps_trace_for_item(item)
            except Exception as exc:
                skipped.append((item.name, str(exc)))
                continue
            gps_trace.name = item.item_id
            gps_trace.display_name = item.name
            gps_pairs.append((item, gps_trace))
        return gps_pairs, skipped

    def _current_beacon_mode(self):
        return self.beacon_draw_mode

    def _current_beacon_line_color(self):
        if self._current_beacon_mode() == "add_secondary":
            return APP_SUCCESS
        if self._current_beacon_mode() == "replace_selected":
            selected_definition = self._selected_beacon_definition()
            if selected_definition is not None and selected_definition.key[0] == "secondary":
                return APP_SUCCESS
        return APP_WARNING

    def _sync_beacon_draw_mode_buttons(self):
        mode = self._current_beacon_mode()
        self.beacon_primary_mode_button.setChecked(mode == "replace_primary")
        self.beacon_secondary_mode_button.setChecked(mode == "add_secondary")
        self.beacon_replace_button.setChecked(mode == "replace_selected")

    def _selected_beacon_definition(self):
        row_index = self.beacon_definition_table.currentRow()
        if 0 <= row_index < len(self.beacon_definition_rows):
            return self.beacon_definition_rows[row_index]
        selected_key = self.beacon_selected_key
        if selected_key is None:
            return None
        for row in self.beacon_definition_rows:
            if row.key == selected_key:
                return row
        return None

    def _set_beacon_draw_mode(self, mode):
        if mode == "replace_selected" and self._selected_beacon_definition() is None:
            self.progress_summary.setText("Select a saved beacon row first, then choose Replace Selected.")
            return
        self.beacon_draw_mode = mode
        self._sync_beacon_draw_mode_buttons()
        self._refresh_beacon_action_state()
        self._refresh_beacon_editor()

    def _refresh_beacon_action_state(self):
        selected_definition = self._selected_beacon_definition()
        has_selected_definition = selected_definition is not None
        selected_items = self._selected_items()
        has_selected_items = bool(selected_items)
        self.beacon_replace_button.setEnabled(has_selected_items and has_selected_definition)
        self.beacon_delete_button.setEnabled(has_selected_items and has_selected_definition)
        can_reorder_secondary = (
            has_selected_items
            and selected_definition is not None
            and selected_definition.key[0] == "secondary"
            and self._shared_secondary_beacon_lines(selected_items) is not None
        )
        secondary_count = len(self._shared_secondary_beacon_lines(selected_items) or [])
        secondary_index = selected_definition.key[1] if can_reorder_secondary else None
        self.beacon_move_up_button.setEnabled(can_reorder_secondary and secondary_index is not None and secondary_index > 0)
        self.beacon_move_down_button.setEnabled(
            can_reorder_secondary and secondary_index is not None and secondary_index < (secondary_count - 1)
        )
        self.save_track_cut_button.setEnabled(self._shared_track_cut_definition(selected_items) is not None)
        if not has_selected_definition and self._current_beacon_mode() == "replace_selected":
            self.beacon_draw_mode = "replace_primary"
            self._sync_beacon_draw_mode_buttons()

    def _shared_beacon_line(self, items):
        lines = [item.settings.beacon_line for item in items if item.settings.beacon_line is not None]
        if not lines or len(lines) != len(items):
            return None
        first_line = lines[0]
        if all(line == first_line for line in lines[1:]):
            return first_line
        return None

    def _shared_secondary_beacon_lines(self, items):
        if not items:
            return []

        line_sets = [list(getattr(item.settings, "secondary_beacon_lines", []) or []) for item in items]
        first_lines = line_sets[0]
        if all(lines == first_lines for lines in line_sets[1:]):
            return first_lines
        return None

    def _beacon_reference(self, gps_pairs):
        latitudes = [trace.latitudes[0] for _item, trace in gps_pairs]
        longitudes = [trace.longitudes[0] for _item, trace in gps_pairs]
        return (
            sum(latitudes) / max(1, len(latitudes)),
            sum(longitudes) / max(1, len(longitudes)),
        )

    def _satellite_bounds(self, gps_pairs):
        latitudes = []
        longitudes = []
        for _item, trace in gps_pairs:
            latitudes.extend(trace.latitudes)
            longitudes.extend(trace.longitudes)
        if not latitudes or not longitudes:
            return None
        return (
            min(latitudes),
            max(latitudes),
            min(longitudes),
            max(longitudes),
        )

    def _secondary_crossings_for_lines(self, traces, geo_lines):
        crossings_by_file = {}
        for trace in traces:
            if not geo_lines:
                crossings_by_file[trace.name] = []
                continue
            reference_latitude = (
                sum(trace.latitudes[: min(12, len(trace.latitudes))]) / max(1, min(12, len(trace.latitudes)))
            )
            reference_longitude = (
                sum(trace.longitudes[: min(12, len(trace.longitudes))]) / max(1, min(12, len(trace.longitudes)))
            )
            projected_x, projected_y = project_trace(trace, reference_latitude, reference_longitude)
            crossings = []
            for line_index, geo_line in enumerate(geo_lines or []):
                crossings.extend(
                    (line_index, crossing)
                    for crossing in detect_projected_beacon_crossings(
                        trace,
                        projected_x,
                        projected_y,
                        geo_line,
                        reference_latitude,
                        reference_longitude,
                    )
                )
            crossings_by_file[trace.name] = crossings
        return crossings_by_file

    def _secondary_crossing_totals(self, secondary_lines, secondary_crossings_by_file):
        totals = [0 for _unused in secondary_lines or []]
        for crossings in secondary_crossings_by_file.values():
            for line_index, _crossing in crossings:
                if 0 <= line_index < len(totals):
                    totals[line_index] += 1
        return totals

    def _crossing_consistency_note(self, counts, *, require_full_lap=False):
        if not counts:
            return "No crossings detected yet."
        minimum_count = min(counts)
        maximum_count = max(counts)
        if minimum_count == maximum_count:
            if require_full_lap and minimum_count < 2:
                return "Crossings match, but each file still needs at least two primary hits for full laps."
            return "Crossings are consistent across the current selection."
        return "Crossings vary by file from %d to %d. Reposition this line for a more consistent cut." % (
            minimum_count,
            maximum_count,
        )

    def _build_beacon_definition_rows(
        self,
        gps_pairs,
        primary_line,
        secondary_lines,
        primary_crossings_by_file,
        secondary_crossings_by_file,
    ):
        rows = []
        file_count = len(gps_pairs)
        if primary_line is not None:
            primary_counts = [len(primary_crossings_by_file.get(trace.name, [])) for _item, trace in gps_pairs]
            rows.append(
                BeaconDefinitionRow(
                    key=("primary", None),
                    label="Start/Finish",
                    role="Primary",
                    file_count=file_count,
                    crossing_count=sum(len(crossings) for crossings in primary_crossings_by_file.values()),
                    notes=self._crossing_consistency_note(primary_counts, require_full_lap=True),
                )
            )

        for line_index, crossing_total in enumerate(
            self._secondary_crossing_totals(secondary_lines or [], secondary_crossings_by_file),
            start=1,
        ):
            split_counts = []
            for _item, trace in gps_pairs:
                split_counts.append(
                    sum(1 for crossing_index, _crossing in secondary_crossings_by_file.get(trace.name, []) if crossing_index == (line_index - 1))
                )
            rows.append(
                BeaconDefinitionRow(
                    key=("secondary", line_index - 1),
                    label="Split %d" % line_index,
                    role="Secondary",
                    file_count=file_count,
                    crossing_count=crossing_total,
                    notes=self._crossing_consistency_note(split_counts),
                )
            )
        return rows

    def _populate_beacon_definition_table(self, rows):
        selected_key = self.beacon_selected_key
        current_row = self.beacon_definition_table.currentRow()
        if 0 <= current_row < len(self.beacon_definition_rows):
            selected_key = self.beacon_definition_rows[current_row].key

        self.beacon_definition_rows = list(rows)
        self.beacon_definition_table_updating = True
        self.beacon_definition_table.blockSignals(True)
        try:
            self.beacon_definition_table.setRowCount(0)
            for row_index, row in enumerate(rows):
                self.beacon_definition_table.insertRow(row_index)
                values = [
                    row.label,
                    row.role,
                    str(row.file_count),
                    str(row.crossing_count),
                    row.notes,
                ]
                for column, text in enumerate(values):
                    self.beacon_definition_table.setItem(row_index, column, QtWidgets.QTableWidgetItem(text))
            target_row = None
            if selected_key is not None:
                for row_index, row in enumerate(rows):
                    if row.key == selected_key:
                        target_row = row_index
                        break
            if target_row is None and rows:
                target_row = 0
            if target_row is not None:
                self.beacon_definition_table.setCurrentCell(target_row, 0)
                self.beacon_definition_table.selectRow(target_row)
                self.beacon_selected_key = rows[target_row].key
            else:
                self.beacon_selected_key = None
        finally:
            self.beacon_definition_table.blockSignals(False)
            self.beacon_definition_table_updating = False
        self._refresh_beacon_action_state()

    def _on_beacon_definition_selection_changed(self):
        if self.beacon_definition_table_updating:
            return
        selected_definition = self._selected_beacon_definition()
        self.beacon_selected_key = selected_definition.key if selected_definition is not None else None
        self._refresh_beacon_action_state()
        self._refresh_beacon_editor()

    def _populate_beacon_table(self, preview_rows):
        self.beacon_table.setRowCount(0)
        for row_index, row in enumerate(preview_rows):
            self.beacon_table.insertRow(row_index)
            values = [
                row.file_label,
                row.lap_label,
                format_lap_time(row.start_time),
                format_lap_time(row.end_time),
                format_lap_time(row.duration),
            ]
            for column, text in enumerate(values):
                self.beacon_table.setItem(row_index, column, QtWidgets.QTableWidgetItem(text))
        if preview_rows:
            self.beacon_table.setCurrentCell(0, 0)

    def _render_beacon_preview(
        self,
        selected_items,
        gps_pairs,
        skipped,
        primary_line,
        secondary_lines,
        preview_rows,
        primary_crossings_by_file,
        secondary_crossings_by_file,
    ):
        current_mode = self._current_beacon_mode()
        selected_key = self.beacon_selected_key
        if current_mode == "add_secondary":
            active_placeholder = "Draw a short line across the track to add a secondary split beacon."
            self.beacon_hint.setText(
                "Secondary mode adds another split line without replacing the primary start-finish beacon. "
                "Set a shared primary line first, then keep drawing additional split lines as needed."
            )
        elif current_mode == "replace_selected":
            if selected_key == ("primary", None):
                active_placeholder = "Draw a new line to replace the selected primary start-finish beacon."
                self.beacon_hint.setText(
                    "Replace Selected mode is active for the primary start-finish beacon. "
                    "Draw a new line on the map to move that lap beacon."
                )
            elif selected_key and selected_key[0] == "secondary":
                active_placeholder = "Draw a new line to replace the selected secondary split beacon."
                self.beacon_hint.setText(
                    "Replace Selected mode is active for the highlighted secondary split beacon. "
                    "Draw a new line on the map to move that split."
                )
            else:
                active_placeholder = "Select a saved beacon row first, then draw a replacement line."
                self.beacon_hint.setText(
                    "Select a saved beacon row in the Beacon Lines table, then draw a new line to replace it."
                )
        else:
            active_placeholder = "Draw a short line across the track to set the primary lap beacon."
            self.beacon_hint.setText(
                "Primary mode replaces the shared start-finish beacon for every selected file. "
                "Use secondary mode after that to add split beacons while keeping the lap beacon in place."
            )

        if not selected_items:
            self.beacon_map_widget.clear_map(
                "Select one or more prepared files with GPS to place beacons.",
                "The beacon workflow follows the queue selection.",
            )
            self.beacon_summary.setText("Draw a primary start-finish beacon to preview laps.")
            self.beacon_list_summary.setText("No beacons are saved yet.")
            self.beacon_files_chip.setText("Files 0")
            self.beacon_primary_chip.setText("Primary 0")
            self.beacon_secondary_chip.setText("Secondary 0")
            self.beacon_laps_chip.setText("Full Laps 0")
            self._populate_beacon_definition_table([])
            self._populate_beacon_table([])
            return

        if not gps_pairs:
            skipped_detail = skipped[0][1] if skipped else "No GPS traces are available for the current selection."
            self.beacon_map_widget.clear_map(
                "The selected files do not have usable Latitude/Longitude data yet.",
                skipped_detail,
            )
            self.beacon_summary.setText(skipped_detail)
            self.beacon_list_summary.setText(skipped_detail)
            self.beacon_files_chip.setText("Files %d" % len(selected_items))
            self.beacon_primary_chip.setText("Primary 0")
            self.beacon_secondary_chip.setText("Secondary 0")
            self.beacon_laps_chip.setText("Full Laps 0")
            self._populate_beacon_definition_table([])
            self._populate_beacon_table([])
            return

        primary_mismatch = primary_line is None and any(item.settings.beacon_line for item in selected_items)
        secondary_mismatch = secondary_lines is None and any(
            getattr(item.settings, "secondary_beacon_lines", []) for item in selected_items
        )

        reference_latitude, reference_longitude = self._beacon_reference(gps_pairs)
        satellite_bounds = self._satellite_bounds(gps_pairs)
        map_traces = []
        primary_crossings_total = 0
        secondary_crossings_total = 0
        palette = ("#5aa6ff", "#49c075", "#ffb14a", "#ff6b6b", "#9d7dff", "#45c3ff")
        secondary_palette = ("#49c075", "#40b36f", "#45c3ff", "#9d7dff", "#5aa6ff", "#ffb14a")
        for index, (_item, trace) in enumerate(gps_pairs):
            x_values, y_values = project_trace(trace, reference_latitude, reference_longitude)
            x_values, y_values = downsample_points(x_values, y_values)
            crossings = []
            for crossing in primary_crossings_by_file.get(trace.name, []):
                crossing_x, crossing_y = lat_lon_to_xy(
                    crossing.latitude,
                    crossing.longitude,
                    reference_latitude,
                    reference_longitude,
                )
                crossings.append(
                    {
                        "x": crossing_x,
                        "y": crossing_y,
                        "color": APP_WARNING,
                        "radius": 4.8,
                    }
                )
            primary_crossings_total += len(primary_crossings_by_file.get(trace.name, []))

            for line_index, crossing in secondary_crossings_by_file.get(trace.name, []):
                crossing_x, crossing_y = lat_lon_to_xy(
                    crossing.latitude,
                    crossing.longitude,
                    reference_latitude,
                    reference_longitude,
                )
                crossings.append(
                    {
                        "x": crossing_x,
                        "y": crossing_y,
                        "color": secondary_palette[line_index % len(secondary_palette)],
                        "radius": 4.0,
                    }
                )
            secondary_crossings_total += len(secondary_crossings_by_file.get(trace.name, []))

            map_traces.append(
                {
                    "name": trace.name,
                    "x": x_values,
                    "y": y_values,
                    "color": palette[index % len(palette)],
                    "crossings": crossings,
                }
            )

        overlay_lines = []
        if primary_line is not None:
            overlay_lines.append(
                {
                    "points": project_geo_line(primary_line, reference_latitude, reference_longitude),
                    "color": APP_WARNING,
                    "width": 3.4,
                    "selected": selected_key == ("primary", None),
                }
            )
        if secondary_lines not in (None, []):
            for line_index, geo_line in enumerate(secondary_lines):
                overlay_lines.append(
                    {
                        "points": project_geo_line(geo_line, reference_latitude, reference_longitude),
                        "color": secondary_palette[line_index % len(secondary_palette)],
                        "width": 2.8,
                        "selected": selected_key == ("secondary", line_index),
                    }
                )

        beacon_definition_rows = self._build_beacon_definition_rows(
            gps_pairs,
            primary_line,
            secondary_lines,
            primary_crossings_by_file,
            secondary_crossings_by_file,
        )

        if primary_line is not None:
            subtitle = "One shared primary line is applied across %d selected file(s)." % len(gps_pairs)
            if secondary_lines is None:
                subtitle += "  •  Secondary split lines are not shared across the current selection."
            elif secondary_lines:
                subtitle += "  •  %d shared secondary line(s)." % len(secondary_lines)
            else:
                subtitle += "  •  No secondary split lines saved yet."
        elif primary_mismatch:
            subtitle = "Selected files do not share one saved primary line. Draw a new primary line to replace them."
        else:
            subtitle = "Draw a primary start-finish line once and every selected file will preview against it."
        if skipped:
            subtitle += "  •  Skipped %d file(s) without GPS." % len(skipped)

        self.beacon_map_widget.set_map(
            map_traces,
            title="GPS Beacon Map",
            subtitle=subtitle,
            placeholder=active_placeholder,
            overlay_lines=overlay_lines,
            pending_line_color=self._current_beacon_line_color(),
            satellite_enabled=self.satellite_toggle.isChecked(),
            satellite_bounds=satellite_bounds,
            reference_latitude=reference_latitude,
            reference_longitude=reference_longitude,
        )

        full_lap_count = len(preview_rows)
        if primary_line is None:
            if primary_mismatch:
                summary = "Selected files do not share a primary start-finish beacon. Draw a new primary line to replace them."
            elif current_mode == "add_secondary":
                summary = "Draw a primary start-finish line before adding secondary split beacons."
            else:
                summary = "Draw a primary line on the map to preview lap lengths and save the MoTeC lap beacon."
        elif preview_rows:
            summary = "Previewing %d full lap(s) from %d primary crossing(s) across %d file(s)." % (
                full_lap_count,
                primary_crossings_total,
                len(gps_pairs),
            )
        else:
            summary = "The current primary line did not create any full laps yet. You may only have one primary crossing per file."
        if secondary_lines:
            summary += " %d shared secondary line(s) produced %d split crossing(s)." % (
                len(secondary_lines),
                secondary_crossings_total,
            )
        elif secondary_mismatch:
            summary += " Secondary split lines are not shared across the current selection."
        if skipped:
            summary += " %d selected file(s) were skipped because GPS was unavailable." % len(skipped)
        lap_counts = {}
        for row in preview_rows:
            lap_counts[row.file_label] = lap_counts.get(row.file_label, 0) + 1
        if lap_counts and len(lap_counts) <= 4:
            summary += " " + "  •  ".join(
                "%s: %d lap(s)" % (file_label, lap_count)
                for file_label, lap_count in lap_counts.items()
            )

        if primary_mismatch:
            beacon_list_summary = (
                "Selected files do not share the same primary beacon yet. Draw a new primary line to bring them back into sync."
            )
        elif secondary_mismatch:
            beacon_list_summary = (
                "Selected files do not share the same secondary beacon set. Replace or clear them from a shared selection first."
            )
        elif not beacon_definition_rows:
            beacon_list_summary = "No beacons are saved yet. Start by drawing a primary start-finish line."
        else:
            beacon_list_summary = (
                "Select a beacon row to highlight it on the map, then use Replace Selected, Delete, or Move Up/Down to fine tune it."
            )

        self.beacon_summary.setText(summary)
        self.beacon_list_summary.setText(beacon_list_summary)
        self.beacon_files_chip.setText("Files %d" % len(gps_pairs))
        self.beacon_primary_chip.setText("Primary %d" % primary_crossings_total)
        self.beacon_secondary_chip.setText("Secondary %d" % secondary_crossings_total)
        self.beacon_laps_chip.setText("Full Laps %d" % full_lap_count)
        self._populate_beacon_definition_table(beacon_definition_rows)
        self._populate_beacon_table(preview_rows)
        self._update_track_cut_status()

    def _refresh_beacon_editor(self):
        selected_items = self._selected_items()
        gps_pairs, skipped = self._gps_traces_for_items(selected_items)
        shared_primary_line = self._shared_beacon_line(selected_items)
        shared_secondary_lines = self._shared_secondary_beacon_lines(selected_items)
        preview_rows = []
        primary_crossings_by_file = {}
        secondary_crossings_by_file = {}
        traces = [trace for _item, trace in gps_pairs]
        if shared_primary_line is not None and gps_pairs:
            preview_rows, primary_crossings_by_file = beacon_preview_rows(
                traces,
                shared_primary_line,
            )
        if shared_secondary_lines not in (None, []) and gps_pairs:
            secondary_crossings_by_file = self._secondary_crossings_for_lines(traces, shared_secondary_lines)
        self._render_beacon_preview(
            selected_items,
            gps_pairs,
            skipped,
            shared_primary_line,
            shared_secondary_lines,
            preview_rows,
            primary_crossings_by_file,
            secondary_crossings_by_file,
        )

    def _apply_primary_beacon_line_to_selected(self, geo_line):
        selected_items = self._selected_items()
        gps_pairs, skipped = self._gps_traces_for_items(selected_items)
        if not gps_pairs:
            self._render_beacon_preview(selected_items, gps_pairs, skipped, None, [], [], {}, {})
            return

        _preview_rows, primary_crossings_by_file = beacon_preview_rows(
            [trace for _item, trace in gps_pairs],
            geo_line,
        )
        for item, trace in gps_pairs:
            item.settings.beacon_line = geo_line
            item.settings.beacon_markers = [crossing.time for crossing in primary_crossings_by_file.get(trace.name, [])]

        self._refresh_beacon_editor()
        self._sync_active_track_cut_from_selection(selected_items)
        applied_files = len(gps_pairs)
        applied_beacons = sum(len(item.settings.beacon_markers) for item, _trace in gps_pairs)
        self.progress_summary.setText(
            "Applied %d primary beacon crossing(s) across %d selected file(s)." % (applied_beacons, applied_files)
        )

    def _add_secondary_beacon_line_to_selected(self, geo_line):
        selected_items = self._selected_items()
        gps_pairs, skipped = self._gps_traces_for_items(selected_items)
        if not gps_pairs:
            self._render_beacon_preview(selected_items, gps_pairs, skipped, None, [], [], {}, {})
            return

        crossings_by_file = self._secondary_crossings_for_lines(
            [trace for _item, trace in gps_pairs],
            [geo_line],
        )
        for item, trace in gps_pairs:
            item.settings.secondary_beacon_lines = list(getattr(item.settings, "secondary_beacon_lines", []) or [])
            item.settings.secondary_beacon_markers = [
                list(beacon_times) for beacon_times in (getattr(item.settings, "secondary_beacon_markers", []) or [])
            ]
            item.settings.secondary_beacon_lines.append(geo_line)
            item.settings.secondary_beacon_markers.append(
                [crossing.time for _line_index, crossing in crossings_by_file.get(trace.name, [])]
            )

        self._refresh_beacon_editor()
        self._sync_active_track_cut_from_selection(selected_items)
        applied_files = len(gps_pairs)
        applied_beacons = sum(len(crossings_by_file.get(trace.name, [])) for _item, trace in gps_pairs)
        self.progress_summary.setText(
            "Added %d secondary beacon crossing(s) across %d selected file(s)." % (applied_beacons, applied_files)
        )

    def _replace_selected_beacon_line_on_selected(self, geo_line):
        selected_definition = self._selected_beacon_definition()
        if selected_definition is None:
            self.progress_summary.setText("Select a saved beacon row first, then draw a replacement line.")
            self._refresh_beacon_editor()
            return

        if selected_definition.key == ("primary", None):
            self._apply_primary_beacon_line_to_selected(geo_line)
            return

        if selected_definition.key[0] != "secondary" or selected_definition.key[1] is None:
            self.progress_summary.setText("The selected beacon row could not be replaced.")
            self._refresh_beacon_editor()
            return

        secondary_index = int(selected_definition.key[1])
        selected_items = self._selected_items()
        gps_pairs, skipped = self._gps_traces_for_items(selected_items)
        if not gps_pairs:
            self._render_beacon_preview(selected_items, gps_pairs, skipped, None, [], [], {}, {})
            return

        if self._shared_secondary_beacon_lines(selected_items) is None:
            self.progress_summary.setText(
                "Selected files do not share the same secondary beacon set. Align them before replacing one."
            )
            self._refresh_beacon_editor()
            return

        crossings_by_file = self._secondary_crossings_for_lines(
            [trace for _item, trace in gps_pairs],
            [geo_line],
        )
        for item, trace in gps_pairs:
            secondary_lines = list(getattr(item.settings, "secondary_beacon_lines", []) or [])
            secondary_markers = [
                list(beacon_times) for beacon_times in (getattr(item.settings, "secondary_beacon_markers", []) or [])
            ]
            if secondary_index >= len(secondary_lines):
                continue
            secondary_lines[secondary_index] = geo_line
            while len(secondary_markers) < len(secondary_lines):
                secondary_markers.append([])
            secondary_markers[secondary_index] = [crossing.time for _line_index, crossing in crossings_by_file.get(trace.name, [])]
            item.settings.secondary_beacon_lines = secondary_lines
            item.settings.secondary_beacon_markers = secondary_markers

        self._refresh_beacon_editor()
        self._sync_active_track_cut_from_selection(selected_items)
        self.progress_summary.setText("Replaced %s across %d selected file(s)." % (selected_definition.label, len(gps_pairs)))

    def _delete_selected_beacon(self):
        selected_definition = self._selected_beacon_definition()
        selected_items = self._selected_items()
        if selected_definition is None or not selected_items:
            return

        if selected_definition.key[0] == "secondary" and self._shared_secondary_beacon_lines(selected_items) is None:
            self.progress_summary.setText(
                "Selected files do not share the same secondary beacon set. Align them before deleting one."
            )
            self._refresh_beacon_editor()
            return

        self._push_undo_state()
        if selected_definition.key == ("primary", None):
            for item in selected_items:
                item.settings.beacon_line = None
                item.settings.beacon_markers = []
            self.beacon_selected_key = None
            self.beacon_draw_mode = "replace_primary"
            self._sync_beacon_draw_mode_buttons()
            self._refresh_beacon_editor()
            self._sync_active_track_cut_from_selection(selected_items)
            self.progress_summary.setText("Deleted the shared primary start-finish beacon.")
            return

        secondary_index = int(selected_definition.key[1])
        for item in selected_items:
            secondary_lines = list(getattr(item.settings, "secondary_beacon_lines", []) or [])
            secondary_markers = [
                list(beacon_times) for beacon_times in (getattr(item.settings, "secondary_beacon_markers", []) or [])
            ]
            if secondary_index < len(secondary_lines):
                secondary_lines.pop(secondary_index)
            if secondary_index < len(secondary_markers):
                secondary_markers.pop(secondary_index)
            item.settings.secondary_beacon_lines = secondary_lines
            item.settings.secondary_beacon_markers = secondary_markers
        self.beacon_selected_key = None
        self._refresh_beacon_editor()
        self._sync_active_track_cut_from_selection(selected_items)
        self.progress_summary.setText("Deleted %s from the selected file(s)." % selected_definition.label)

    def _move_selected_beacon(self, step):
        selected_definition = self._selected_beacon_definition()
        selected_items = self._selected_items()
        if selected_definition is None or not selected_items:
            return
        if selected_definition.key[0] != "secondary" or selected_definition.key[1] is None:
            self.progress_summary.setText("Only secondary split beacons can be rearranged.")
            return
        if self._shared_secondary_beacon_lines(selected_items) is None:
            self.progress_summary.setText(
                "Selected files do not share the same secondary beacon set. Align them before rearranging splits."
            )
            self._refresh_beacon_editor()
            return

        source_index = int(selected_definition.key[1])
        target_index = source_index + int(step)
        shared_lines = self._shared_secondary_beacon_lines(selected_items) or []
        if not (0 <= target_index < len(shared_lines)):
            return

        self._push_undo_state()
        for item in selected_items:
            secondary_lines = list(getattr(item.settings, "secondary_beacon_lines", []) or [])
            secondary_markers = [
                list(beacon_times) for beacon_times in (getattr(item.settings, "secondary_beacon_markers", []) or [])
            ]
            secondary_lines[source_index], secondary_lines[target_index] = (
                secondary_lines[target_index],
                secondary_lines[source_index],
            )
            if len(secondary_markers) < len(secondary_lines):
                secondary_markers.extend([[] for _unused in range(len(secondary_lines) - len(secondary_markers))])
            secondary_markers[source_index], secondary_markers[target_index] = (
                secondary_markers[target_index],
                secondary_markers[source_index],
            )
            item.settings.secondary_beacon_lines = secondary_lines
            item.settings.secondary_beacon_markers = secondary_markers

        self.beacon_selected_key = ("secondary", target_index)
        self._refresh_beacon_editor()
        self._sync_active_track_cut_from_selection(selected_items)
        direction_label = "up" if step < 0 else "down"
        self.progress_summary.setText("Moved %s %s in the secondary beacon order." % (selected_definition.label, direction_label))

    def _clear_selected_beacons(self):
        selected_items = self._selected_items()
        if not selected_items:
            return
        self._push_undo_state()
        for item in selected_items:
            item.settings.beacon_markers = []
            item.settings.beacon_line = None
            item.settings.secondary_beacon_markers = []
            item.settings.secondary_beacon_lines = []
        self.beacon_selected_key = None
        self.beacon_draw_mode = "replace_primary"
        self._sync_beacon_draw_mode_buttons()
        self._refresh_beacon_editor()
        self.active_track_cut = None
        self._update_track_cut_status()
        self.progress_summary.setText("Cleared saved beacons from %d selected file(s)." % len(selected_items))

    def _on_beacon_line_drawn(self, start_x, start_y, end_x, end_y):
        selected_items = self._selected_items()
        gps_pairs, skipped = self._gps_traces_for_items(selected_items)
        if not gps_pairs:
            self._render_beacon_preview(selected_items, gps_pairs, skipped, None, [], [], {}, {})
            return

        current_mode = self._current_beacon_mode()
        selected_definition = self._selected_beacon_definition()
        if current_mode == "add_secondary":
            if self._shared_beacon_line(selected_items) is None:
                self.progress_summary.setText("Draw a shared primary start-finish beacon before adding secondary beacons.")
                self._refresh_beacon_editor()
                return
            if self._shared_secondary_beacon_lines(selected_items) is None:
                self.progress_summary.setText(
                    "Selected files do not share the same secondary beacon set. Align them before adding another."
                )
                self._refresh_beacon_editor()
                return
        elif current_mode == "replace_selected":
            if selected_definition is None:
                self.progress_summary.setText("Select a saved beacon row first, then draw a replacement line.")
                self._refresh_beacon_editor()
                return
            if selected_definition.key[0] == "secondary" and self._shared_secondary_beacon_lines(selected_items) is None:
                self.progress_summary.setText(
                    "Selected files do not share the same secondary beacon set. Align them before replacing one."
                )
                self._refresh_beacon_editor()
                return

        self._push_undo_state()
        reference_latitude, reference_longitude = self._beacon_reference(gps_pairs)
        start_latitude, start_longitude = xy_to_lat_lon(
            start_x,
            start_y,
            reference_latitude,
            reference_longitude,
        )
        end_latitude, end_longitude = xy_to_lat_lon(
            end_x,
            end_y,
            reference_latitude,
            reference_longitude,
        )
        geo_line = (start_latitude, start_longitude, end_latitude, end_longitude)
        if current_mode == "add_secondary":
            self._add_secondary_beacon_line_to_selected(geo_line)
        elif current_mode == "replace_selected":
            self._replace_selected_beacon_line_on_selected(geo_line)
        else:
            self._apply_primary_beacon_line_to_selected(geo_line)

    def _on_queue_selection_changed(self):
        selected_items = self._selected_items()
        self.metadata_dirty_fields.clear()

        if len(selected_items) != 1:
            self.current_preview_id = None
        if len(selected_items) != 1:
            self.pending_segment_active = False
            self.pending_segment_values = [None, None]

        if not selected_items:
            self.preview_title.setText("Select a file to preview")
            self.preview_subtitle.setText("The graph will default to the best speed channel it can find.")
            self.preview_note_chip.setText("Select one file to preview.")
            self.motion_chip.setText("Waiting for file")
            self.selection_chip.setText("No range selected")
            self._populate_metadata_editor([])
            self.plot_widget.clear_preview("Select one file to preview.", "Preview is hidden until one file is selected.")
            self._set_editor_enabled(False, single_preview=False)
            self._refresh_beacon_editor()
            return

        self._populate_metadata_editor(selected_items)

        if len(selected_items) > 1:
            self.preview_title.setText("%d files selected" % len(selected_items))
            self.preview_subtitle.setText("Preview is hidden while multiple files are selected. Metadata edits apply to every selected file.")
            self.preview_note_chip.setText("Multi-select metadata mode")
            self.motion_chip.setText("Preview hidden")
            self.selection_chip.setText("No range selected")
            self.plot_widget.clear_preview(
                "%d files selected." % len(selected_items),
                "Preview is hidden while you batch-edit metadata.",
            )
            self._set_editor_enabled(True, single_preview=False)
            self._refresh_beacon_editor()
            return

        item = selected_items[0]
        self.preview_title.setText(item.name)
        self.preview_subtitle.setText(item.path)
        self.preview_note_chip.setText("Single-file preview mode")
        self._set_editor_enabled(True, single_preview=True)
        self._load_preview_for_item(item, show_placeholder=True)
        self._refresh_beacon_editor()

    def _selected_segment_descriptor(self):
        row = self.segment_table.currentRow()
        if row < 0:
            return None
        segment_count = len(self._current_item_segment_ranges())
        if self.pending_segment_active and row == segment_count:
            return ("pending", None)
        if row >= segment_count:
            return None
        return ("existing", row)

    def _current_item_segment_ranges(self):
        selected_items = self._selected_items()
        if len(selected_items) != 1:
            return []
        return list(selected_items[0].settings.segment_ranges)

    def _populate_segment_table(self, segment_ranges):
        selected_descriptor = self._selected_segment_descriptor()
        self.segment_table_updating = True
        self.segment_table.blockSignals(True)
        self.segment_table.setRowCount(0)
        try:
            for row_index, (start_time, end_time) in enumerate(segment_ranges):
                self.segment_table.insertRow(row_index)
                self._set_segment_row_values(row_index, start_time, end_time)

            if self.pending_segment_active:
                row_index = self.segment_table.rowCount()
                self.segment_table.insertRow(row_index)
                start_value, end_value = self.pending_segment_values
                self._set_segment_row_values(row_index, start_value, end_value, allow_blank=True)
        finally:
            self.segment_table.blockSignals(False)
            self.segment_table_updating = False

        if selected_descriptor is not None:
            if selected_descriptor[0] == "pending" and self.pending_segment_active:
                target_row = len(segment_ranges)
            else:
                target_row = selected_descriptor[1]
            if 0 <= target_row < self.segment_table.rowCount():
                self.segment_table.setCurrentCell(target_row, 0)
                self.segment_table.selectRow(target_row)
                return

        if self.segment_table.rowCount() > 0:
            self.segment_table.setCurrentCell(0, 0)
            self.segment_table.selectRow(0)

    def _set_segment_row_values(self, row_index, start_time, end_time, allow_blank=False):
        values = [start_time, end_time]
        for column, raw_value in enumerate(values):
            if raw_value is None and allow_blank:
                text = ""
            elif raw_value is None:
                text = "-"
            else:
                text = "%.2f" % float(raw_value)
            item = QtWidgets.QTableWidgetItem(text)
            if column == 2:
                item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
            self.segment_table.setItem(row_index, column, item)

        if start_time is None or end_time is None:
            length_text = ""
        else:
            length_text = "%.2f" % abs(float(end_time) - float(start_time))
        length_item = QtWidgets.QTableWidgetItem(length_text)
        length_item.setFlags(length_item.flags() & ~QtCore.Qt.ItemIsEditable)
        self.segment_table.setItem(row_index, 2, length_item)

    def _parse_segment_cell(self, row, column):
        item = self.segment_table.item(row, column)
        if item is None:
            return None
        text = item.text().strip()
        if not text:
            return None
        return float(text)

    def _row_index_for_range(self, segment_ranges, target_range):
        if not segment_ranges:
            return None
        best_index = min(
            range(len(segment_ranges)),
            key=lambda index: (
                abs(segment_ranges[index][0] - target_range[0])
                + abs(segment_ranges[index][1] - target_range[1])
            ),
        )
        return best_index

    def _apply_segment_range(self, item, descriptor, new_range, summary_message):
        if item.preview_log is None:
            return

        start_time, end_time = sorted((float(new_range[0]), float(new_range[1])))
        self._push_undo_state()

        segment_ranges = list(item.settings.segment_ranges)
        if descriptor is None or descriptor[0] == "pending":
            segment_ranges.append((start_time, end_time))
        else:
            segment_ranges[descriptor[1]] = (start_time, end_time)

        item.settings.segment_ranges = normalize_segment_ranges(
            segment_ranges,
            item.preview_log.start(),
            item.preview_log.end(),
        )
        self.pending_segment_active = False
        self.pending_segment_values = [None, None]
        self._populate_segment_table(item.settings.segment_ranges)
        nearest_row = self._row_index_for_range(item.settings.segment_ranges, (start_time, end_time))
        if nearest_row is not None and nearest_row < self.segment_table.rowCount():
            self.segment_table.setCurrentCell(nearest_row, 0)
            self.segment_table.selectRow(nearest_row)
        self._show_single_item_preview(item)
        self.progress_summary.setText(summary_message)
        self.selection_chip.setText("Selection %s - %s" % (format_seconds(start_time), format_seconds(end_time)))

    def _on_segment_selection_changed(self):
        selected_items = self._selected_items()
        if len(selected_items) != 1:
            return
        item = selected_items[0]
        if item.preview_log is None:
            return
        self._show_single_item_preview(item)

    def _on_segment_cell_changed(self, row, column):
        if self.segment_table_updating or column not in (0, 1):
            return

        selected_items = self._selected_items()
        if len(selected_items) != 1 or selected_items[0].preview_log is None:
            return
        item = selected_items[0]
        descriptor = self._selected_segment_descriptor()
        if descriptor is None:
            return

        try:
            value = self._parse_segment_cell(row, column)
        except ValueError:
            self.progress_summary.setText("Segment times must be numeric seconds.")
            self._populate_segment_table(item.settings.segment_ranges)
            return

        if descriptor[0] == "pending":
            self.pending_segment_active = True
            self.pending_segment_values[column] = value
            if None not in self.pending_segment_values:
                self._apply_segment_range(item, descriptor, tuple(self.pending_segment_values), "Added a new segment.")
            else:
                self._populate_segment_table(item.settings.segment_ranges)
                pending_row = self.segment_table.rowCount() - 1
                if pending_row >= 0:
                    self.segment_table.setCurrentCell(pending_row, column)
            return

        if value is None:
            self.progress_summary.setText("Existing segments need both a start and an end.")
            self._populate_segment_table(item.settings.segment_ranges)
            return

        current_range = list(item.settings.segment_ranges[descriptor[1]])
        current_range[column] = value
        self._apply_segment_range(item, descriptor, tuple(current_range), "Updated the selected segment.")

    def _add_segment_row(self):
        selected_items = self._selected_items()
        if len(selected_items) != 1 or selected_items[0].preview_log is None:
            return
        self.pending_segment_active = True
        self.pending_segment_values = [None, None]
        self._populate_segment_table(selected_items[0].settings.segment_ranges)
        pending_row = self.segment_table.rowCount() - 1
        if pending_row >= 0:
            self.segment_table.setCurrentCell(pending_row, 0)
            self.segment_table.selectRow(pending_row)
        self.progress_summary.setText("New segment row added. Drag on the graph or type times directly into Start and End.")

    def _remove_selected_segment(self):
        selected_items = self._selected_items()
        if len(selected_items) != 1 or selected_items[0].preview_log is None:
            return
        item = selected_items[0]
        descriptor = self._selected_segment_descriptor()
        if descriptor is None:
            return

        if descriptor[0] == "pending":
            self.pending_segment_active = False
            self.pending_segment_values = [None, None]
            self._populate_segment_table(item.settings.segment_ranges)
            self._show_single_item_preview(item)
            self.progress_summary.setText("Cleared the pending segment row.")
            return

        if descriptor[1] >= len(item.settings.segment_ranges):
            return

        self._push_undo_state()
        item.settings.segment_ranges.pop(descriptor[1])
        self._populate_segment_table(item.settings.segment_ranges)
        self._show_single_item_preview(item)
        self.progress_summary.setText("Removed one planned segment.")

    def _auto_split_selected(self):
        selected_items = self._selected_items()
        if len(selected_items) != 1 or selected_items[0].preview_log is None:
            return
        item = selected_items[0]
        if not item.settings.motion_channel or item.settings.motion_channel not in item.preview_channels:
            item.settings.motion_channel = item.preview_log.infer_split_channel() or item.settings.preview_channel
        motion_channel = item.preview_log.get_channel(item.settings.motion_channel)
        split_ranges = detect_split_ranges(motion_channel)
        if not split_ranges:
            self.progress_summary.setText("No motion data was found for an automatic split.")
            return
        self._push_undo_state()
        self.pending_segment_active = False
        self.pending_segment_values = [None, None]
        item.settings.segment_ranges = split_ranges
        self._populate_segment_table(item.settings.segment_ranges)
        self._show_single_item_preview(item)
        self.progress_summary.setText(
            "Split found %d segment(s) using %s." % (len(split_ranges), item.settings.motion_channel or "the selected source")
        )

    def _reset_selected_ranges(self):
        selected_items = self._selected_items()
        if len(selected_items) != 1 or selected_items[0].preview_log is None:
            return
        item = selected_items[0]
        self._push_undo_state()
        self.pending_segment_active = False
        self.pending_segment_values = [None, None]
        item.settings.segment_ranges = []
        self._populate_segment_table(item.settings.segment_ranges)
        self._show_single_item_preview(item)
        self.progress_summary.setText("Reset the file to the full session.")

    def _apply_segment_plan_to_queue(self):
        selected_items = self._selected_items()
        if len(selected_items) != 1 or selected_items[0].preview_log is None:
            return
        item = selected_items[0]
        segment_ranges = normalize_segment_ranges(
            item.settings.segment_ranges or [(item.preview_log.start(), item.preview_log.end())],
            item.preview_log.start(),
            item.preview_log.end(),
        )
        if not segment_ranges:
            self.progress_summary.setText("There are no valid segments to create.")
            return

        self._push_undo_state()
        source_row = self.row_items[item.item_id]
        insertion_index = self.queue_widget.indexOfTopLevelItem(source_row)
        created_ids = []

        for segment_number, (start_time, end_time) in enumerate(segment_ranges, start=1):
            segment_log = item.preview_log.extract_segment(start_time, end_time, rebase_time=True)
            segment_settings = item.settings.copy()
            segment_settings.segment_ranges = [(segment_log.start(), segment_log.end())]
            segment_settings.beacon_markers = [
                beacon_time - start_time
                for beacon_time in item.settings.beacon_markers
                if start_time <= beacon_time <= end_time
            ]
            segment_settings.secondary_beacon_markers = [
                [
                    beacon_time - start_time
                    for beacon_time in beacon_times
                    if start_time <= beacon_time <= end_time
                ]
                for beacon_times in (getattr(item.settings, "secondary_beacon_markers", []) or [])
            ]
            output_stem = "%s_part%d" % ((item.output_stem or Path(item.path).stem), segment_number)
            display_base = Path(item.name).stem if "." in item.name else item.name
            display_name = "%s %d" % (display_base, segment_number) if len(segment_ranges) > 1 else "%s Trim" % display_base
            estimated_size_bytes = None
            try:
                source_size_bytes = os.path.getsize(item.path)
            except OSError:
                source_size_bytes = None
            if source_size_bytes is not None and item.duration and item.duration > 0:
                duration_ratio = max(0.0, min(1.0, segment_log.duration() / item.duration))
                estimated_size_bytes = max(1, int(round(source_size_bytes * duration_ratio)))

            new_item = QtFileItem(
                item_id=self._new_item_id(),
                path=item.path,
                detected_type=item.detected_type,
                status="Preview Ready",
                duration=segment_log.duration(),
                preview_log=segment_log,
                preview_channels=segment_log.channel_names(),
                settings=segment_settings,
                display_name=display_name,
                output_stem=output_stem,
                derived_from=item.path,
                display_size_bytes=estimated_size_bytes,
            )
            self.file_items[new_item.item_id] = new_item
            row_item = QtWidgets.QTreeWidgetItem()
            row_item.setData(0, QtCore.Qt.UserRole, new_item.item_id)
            self.queue_widget.insertTopLevelItem(insertion_index + len(created_ids), row_item)
            self.row_items[new_item.item_id] = row_item
            self._refresh_queue_row(new_item.item_id)
            created_ids.append(new_item.item_id)

        original_row = self.row_items.pop(item.item_id, None)
        if original_row is not None:
            original_index = self.queue_widget.indexOfTopLevelItem(original_row)
            self.queue_widget.takeTopLevelItem(original_index)
        self.file_items.pop(item.item_id, None)

        self.queue_widget.clearSelection()
        first_row = None
        for created_id in created_ids:
            row_item = self.row_items[created_id]
            row_item.setSelected(True)
            if first_row is None:
                first_row = row_item
        if first_row is not None:
            self.queue_widget.setCurrentItem(first_row)
            self.queue_widget.scrollToItem(first_row)
        self._on_queue_selection_changed()
        self.progress_summary.setText("Created %d queue item(s) from %s." % (len(created_ids), item.name))

    def _show_single_item_preview(self, item):
        if item.preview_log is None:
            if item.preview_error:
                self.plot_widget.clear_preview(item.preview_error, item.path)
            return

        preview_channel = item.preview_log.get_channel(item.settings.preview_channel)
        motion_channel = item.preview_log.get_channel(item.settings.motion_channel)
        times, values = self._cached_preview_series(item, item.settings.preview_channel)

        selected_descriptor = self._selected_segment_descriptor()
        selected_segment_index = None
        if selected_descriptor is not None and selected_descriptor[0] == "existing":
            selected_segment_index = selected_descriptor[1]

        active_start, active_end = self._cached_active_range(item, item.settings.motion_channel)
        subtitle = (
            "Split source: %s  •  Active window: %s"
            % (
                item.settings.motion_channel or item.settings.preview_channel,
                "waiting"
                if active_start is None or active_end is None
                else "%s - %s" % (format_seconds(active_start), format_seconds(active_end)),
            )
        )
        self.plot_widget.set_preview(
            times,
            values,
            title=item.settings.preview_channel or "Preview",
            subtitle=subtitle,
            unit=preview_channel.units if preview_channel and preview_channel.units else "value",
            segment_ranges=item.settings.segment_ranges,
            selected_segment_index=selected_segment_index,
            selection_range=self.plot_widget.selection_range,
        )
        self.current_preview_id = item.item_id
        self.motion_chip.setText(
            "Segments %d  •  Active %s"
            % (
                max(1, len(item.settings.segment_ranges)),
                "waiting"
                if active_start is None or active_end is None
                else "%s - %s" % (format_seconds(active_start), format_seconds(active_end)),
            )
        )
        if self.pending_segment_active:
            self.preview_note_chip.setText("Pending row selected")
        elif selected_segment_index is not None:
            self.preview_note_chip.setText("Selected row follows graph drag")
        else:
            self.preview_note_chip.setText("Drag on the graph to define a range")

    def _on_preview_channel_changed(self, text):
        if self.editor_loading or not text:
            return
        selected_items = self._selected_items()
        if len(selected_items) != 1:
            return
        item = selected_items[0]
        item.settings.preview_channel = text
        self._show_single_item_preview(item)

    def _on_motion_channel_changed(self, text):
        if self.editor_loading or not text:
            return
        selected_items = self._selected_items()
        if len(selected_items) != 1:
            return
        item = selected_items[0]
        item.settings.motion_channel = text
        self._show_single_item_preview(item)

    def _on_plot_range_selected(self, start_time, end_time):
        selected_items = self._selected_items()
        if len(selected_items) != 1 or selected_items[0].preview_log is None:
            return
        item = selected_items[0]
        descriptor = self._selected_segment_descriptor()
        if descriptor is None:
            self.pending_segment_active = True
            self.pending_segment_values = [None, None]
            descriptor = ("pending", None)
        message = "Adjusted the selected segment." if descriptor[0] == "existing" else "Added a new segment."
        self._apply_segment_range(item, descriptor, (start_time, end_time), message)

    def _apply_metadata_to_selected(self):
        selected_items = self._selected_items()
        if not selected_items or not self.metadata_dirty_fields:
            return
        self._push_undo_state()
        for item in selected_items:
            for field_name in self.metadata_dirty_fields:
                setattr(item.settings, field_name, self.metadata_editor.field_value(field_name))
        self.metadata_dirty_fields.clear()
        self.progress_summary.setText("Applied metadata to %d file(s)." % len(selected_items))

    def _update_item_status(self, item_id, status_text):
        if item_id not in self.file_items:
            return
        item = self.file_items[item_id]
        item.status = status_text
        self._refresh_queue_row(item_id)
        self.progress_summary.setText("%s: %s" % (item.name, status_text))

    def _mark_item_complete(self, item_id, outputs):
        if item_id not in self.file_items:
            return
        item = self.file_items[item_id]
        item.outputs = list(outputs)
        item.status = "Done"
        item.detail = ", ".join(outputs)
        self._refresh_queue_row(item_id)

    def _mark_item_error(self, item_id, error_message):
        if item_id not in self.file_items:
            return
        item = self.file_items[item_id]
        item.status = "Error"
        item.detail = error_message
        self._refresh_queue_row(item_id)
        self.progress_summary.setText("%s failed: %s" % (item.name, error_message))

    def _validate_before_generate(self):
        if not self.file_items:
            QtWidgets.QMessageBox.warning(self, "No Files", "Add at least one file before converting.")
            return False

        try:
            resolve_frequency(self.frequency_edit.text())
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Invalid Frequency", str(exc))
            return False

        can_items = [item for item in self.file_items.values() if item.detected_type == "CAN"]
        if can_items and not self.dbc_edit.text().strip():
            QtWidgets.QMessageBox.warning(self, "DBC Required", "A DBC file is required when CAN logs are in the queue.")
            return False

        try:
            load_channel_unit_chart_cached(self.unit_chart_edit.text().strip())
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Invalid Channel Chart", str(exc))
            return False

        self._apply_metadata_to_selected()
        return True

    def _set_running_state(self, running):
        self.generation_running = running
        enabled = not running
        self.add_button.setEnabled(enabled)
        self.convert_button.setEnabled(enabled)
        self.undo_button.setEnabled(enabled and bool(self.undo_stack))
        self.frequency_edit.setEnabled(enabled)
        self.output_edit.setEnabled(enabled)
        self.dbc_edit.setEnabled(enabled)
        self.unit_chart_edit.setEnabled(enabled)
        self.unit_chart_button.setEnabled(enabled)
        self.metadata_apply_button.setEnabled(enabled and bool(self._selected_items()))
        if running:
            self._set_editor_enabled(False, single_preview=False)
        else:
            selected_items = self._selected_items()
            self._set_editor_enabled(bool(selected_items), single_preview=(len(selected_items) == 1))

    def _generate(self):
        if self.generation_running or not self._validate_before_generate():
            return

        items = list(self.file_items.values())
        self._set_running_state(True)
        self.progress_bar.setValue(0)
        self.progress_status.setText("Preparing queue...")
        self.progress_summary.setText("Building the conversion queue.")

        task = ConvertQueueTask(
            items,
            self.output_edit.text().strip(),
            self.frequency_edit.text(),
            self.dbc_edit.text().strip(),
            self.unit_chart_edit.text().strip(),
        )
        task.signals.convert_item_status.connect(self._update_item_status)
        task.signals.convert_item_complete.connect(self._mark_item_complete)
        task.signals.convert_item_error.connect(self._mark_item_error)
        task.signals.convert_progress.connect(self._update_generation_progress)
        task.signals.convert_finished.connect(self._finish_generation)
        task.signals.convert_fatal_error.connect(self._finish_generation_with_error)
        self.convert_pool.start(task)

    def _update_generation_progress(self, completed, total):
        progress = int((completed / max(1, total)) * 100)
        self.progress_bar.setValue(progress)
        self.progress_status.setText("Converted %d of %d file(s)" % (completed, total))

    def _finish_generation_with_error(self, error_message):
        self._set_running_state(False)
        self.progress_status.setText("Generation stopped")
        self.progress_summary.setText(error_message)
        QtWidgets.QMessageBox.warning(self, "Generation Error", error_message)

    def _finish_generation(self):
        self._set_running_state(False)
        done_count = sum(1 for item in self.file_items.values() if item.status == "Done")
        error_count = sum(1 for item in self.file_items.values() if item.status == "Error")
        self.progress_bar.setValue(100)
        self.progress_status.setText("Finished")
        self.progress_summary.setText("Completed %d file(s) with %d error(s)." % (done_count, error_count))

    def closeEvent(self, event):
        self.closed = True
        self.preview_pool.clear()
        self.convert_pool.clear()
        self.preview_pool.waitForDone(50)
        self.convert_pool.waitForDone(50)
        super().closeEvent(event)


def create_application():
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(sys.argv)
    icon = load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    return app


def build_argument_parser():
    parser = argparse.ArgumentParser(description="PySide6-based MoTeC log converter UI.")
    parser.add_argument("files", nargs="*", help="Optional log files to preload into the UI.")
    parser.add_argument(
        "--quit-after-ms",
        type=int,
        default=0,
        help="Automatically quit after the given number of milliseconds. Useful for smoke tests.",
    )
    return parser


def main(argv=None):
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    app = create_application()
    window = MotecQtWindow()
    window.show()

    for file_path in args.files:
        window._add_input_path(file_path)

    if args.quit_after_ms > 0:
        QtCore.QTimer.singleShot(args.quit_after_ms, app.quit)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
