"""Shared metric display widget for session views."""

from __future__ import annotations

from typing import TYPE_CHECKING

import gi

from fitness_tracker.core.sensor_status import SensorKind

if TYPE_CHECKING:
    from cairo import Context

    from fitness_tracker.core.sensor_status import SensorStatus

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango  # noqa: E402  # ty:ignore[missing-module-member]

_BATTERY_LOW_PERCENT = 20
_BATTERY_MEDIUM_PERCENT = 50


class BatteryGauge(Gtk.DrawingArea):
    """Draw a compact battery with a proportional, color-coded charge level."""

    def __init__(self) -> None:
        super().__init__()
        self.percent = 0
        self.set_content_width(16)
        self.set_content_height(10)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._draw)

    def set_percent(self, percent: int) -> None:
        """Update the charge fill and its theme-aware warning color."""
        self.percent = percent
        for css in ("battery-high", "battery-medium", "battery-low"):
            self.remove_css_class(css)
        level = (
            "low"
            if percent <= _BATTERY_LOW_PERCENT
            else "medium"
            if percent <= _BATTERY_MEDIUM_PERCENT
            else "high"
        )
        self.add_css_class(f"battery-{level}")
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, context: Context, _width: int, _height: int) -> None:
        color = self.get_color()
        context.set_source_rgba(color.red, color.green, color.blue, color.alpha)
        context.set_line_width(1)
        context.rectangle(0.5, 0.5, 13, 9)
        context.stroke()
        context.rectangle(14, 3, 2, 4)
        context.fill()
        context.rectangle(2, 2, 10 * self.percent / 100, 6)
        context.fill()


class MetricTile(Gtk.Frame):
    """Display a metric value, label, unit, and connection status."""

    def __init__(
        self,
        title: str,
        unit: str | None = None,
        *,
        sensor: SensorKind | None = None,
    ) -> None:
        """Build a live metric value, caption, unit, and source-status indicator."""
        super().__init__()
        self.sensor = sensor
        self._connected = False
        self._status_display: tuple[bool, str | None, int | None] | None = None
        self._last_text = "—"
        self.set_hexpand(True)
        self.set_size_request(100, -1)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        inner.set_margin_top(4)
        inner.set_margin_bottom(4)
        inner.set_margin_start(8)
        inner.set_margin_end(8)
        inner.set_valign(Gtk.Align.CENTER)

        self.label = Gtk.Label(label=title, xalign=0.0)
        self.label.add_css_class("caption")
        self.label.set_ellipsize(Pango.EllipsizeMode.END)
        self.label.set_max_width_chars(12)
        self.label.set_hexpand(True)

        self.value = Gtk.Label(label="—")
        self.value.add_css_class("metric-value")
        self.value.add_css_class("numeric")
        self.value.set_xalign(0.0)
        self.value.set_ellipsize(Pango.EllipsizeMode.END)
        self.value.set_max_width_chars(7)
        self.value.set_hexpand(True)

        self.unit = Gtk.Label(label=unit or "", xalign=0.0)
        self.unit.add_css_class("dim-label")
        self.unit.add_css_class("caption")
        self.unit.set_valign(Gtk.Align.CENTER)
        self.unit.set_visible(bool(unit))
        details = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        details.append(self.label)
        details.append(self.unit)
        inner.append(details)
        self.dot = Gtk.Label(label="○ Dead", xalign=0.0)
        self.dot.add_css_class("metric-status")
        self.battery = BatteryGauge()
        self.status_indicator = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        self.status_indicator.append(self.battery)
        self.status_indicator.append(self.dot)
        reading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._reading = reading
        reading.append(self.value)
        reading.append(self.status_indicator)
        inner.append(reading)
        self.set_child(inner)
        self.set_status(connected=False)

    def set_status_inline(self, *, inline: bool) -> None:
        """Place connection text beside portrait values and below wider-layout values."""
        self._reading.set_orientation(
            Gtk.Orientation.HORIZONTAL if inline else Gtk.Orientation.VERTICAL,
        )
        self._reading.set_spacing(4 if inline else 0)
        self.status_indicator.set_valign(Gtk.Align.CENTER if inline else Gtk.Align.FILL)
        self.get_child().set_margin_start(4 if inline else 8)
        self.get_child().set_margin_end(4 if inline else 8)

    def set_value(self, text: str) -> None:
        """Update the displayed metric value."""
        self._last_text = text
        self.value.set_text(text if self._connected or self.sensor is SensorKind.DISTANCE else "—")

    def set_unit(self, text: str) -> None:
        """Update and show or hide the metric unit."""
        self.unit.set_text(text)
        self.unit.set_visible(bool(text))

    def set_status(
        self,
        *,
        connected: bool,
        tooltip: str | None = None,
        battery_percent: int | None = None,
    ) -> None:
        """Update the connection indicator and disconnected-value styling."""
        status_display = (connected, tooltip, battery_percent if connected else None)
        if status_display == self._status_display:
            return
        self._status_display = status_display
        self._connected = connected
        self.set_value(self._last_text)
        show_battery = connected and battery_percent is not None
        self.battery.set_visible(show_battery)
        if show_battery:
            self.battery.set_percent(battery_percent)
            self.dot.set_text(f"{battery_percent}%")
            tooltip = f"{tooltip or 'Sensor connected'} · Battery {battery_percent}%"
        else:
            self.dot.set_text("● Live" if connected else "○ Dead")
        if connected and not show_battery:
            self.dot.add_css_class("metric-live")
        else:
            self.dot.remove_css_class("metric-live")
        self.dot.set_tooltip_text(tooltip or None)
        self.status_indicator.set_tooltip_text(tooltip or None)
        self.set_tooltip_text(tooltip or None)
        self.dot.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [tooltip or ("Sensor connected" if connected else "Sensor not connected")],
        )
        opacity = 1.0 if connected else 0.55
        self.value.set_opacity(opacity)
        self.unit.set_opacity(opacity)

    def apply_status(self, status: SensorStatus) -> None:
        """Apply the connection status for this tile's bound sensor."""
        sensor = self.sensor
        if sensor is None:
            return
        connected = status.is_connected(sensor)
        self.set_status(
            connected=connected,
            tooltip=sensor.tooltip(connected=connected),
            battery_percent=status.battery_for(sensor),
        )
