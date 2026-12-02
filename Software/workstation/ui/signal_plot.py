from queue import Empty

import numpy as np
from PySide6.QtCore import QPointF, Property, QRectF, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF
from PySide6.QtQuick import QQuickPaintedItem

DATA_TYPES = ["emg","joint_angle"]

PREDICTION_COLOR = "#FF8C00"
# A prediction is held on screen until the next one arrives, for at most this long.
PREDICTION_HOLD_S = 0.5

class SignalPlot(QQuickPaintedItem):
    """Vectorized peak decimation on the GUI thread; cheap render-thread blit.

    The render callback must never run thousands of Python/NumPy reductions:
    Python paint callbacks contend with GUI slots for the GIL in Qt's renderer.

    With ``data_type: "joint_angles"`` the labels are drawn per channel and, when
    ``showPrediction`` is set and blocks carry ``predictions``, the model output is
    drawn on top in ``PREDICTION_COLOR``.
    """
    bus = None
    channelCountChanged = Signal()
    showPredictionChanged = Signal()
    predictionAvailableChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data = np.zeros((4, 4000))
        # Predictions aligned sample-by-sample with self.data (NaN = no prediction).
        self.pred = np.full((4, 4000), np.nan)
        self._show_prediction = True
        self._pred_hold = None
        self._pred_hold_sample = 0
        self._next_sample = None
        self._channel_count = 4
        self._data_type = "emg"
        self._write = 0
        self._image = QImage()
        self._dirty = True
        self._queue = self.bus.subscribe()
        self.widthChanged.connect(self._invalidate)
        self.heightChanged.connect(self._invalidate)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.consume)
        self.timer.start(33)

    def _invalidate(self):
        self._dirty = True

    @Property(str, constant=True)
    def data_type(self):
        return self._data_type
    
    @data_type.setter
    def data_type(self, data_type): 
        self._data_type = data_type
        if self._data_type == "joint_angles":
            self.channelCount = 20

        
    @Property(int, notify=channelCountChanged)
    def channelCount(self):
        return self._channel_count

    @channelCount.setter
    def channelCount(self, count):
        #if count not in (2, 4, 8, 16) or count == self._channel_count:
        #    return
        self._channel_count = count
        self.data = np.zeros((count, 4000))
        self.pred = np.full((count, 4000), np.nan)
        self._set_prediction_hold(None)
        self._next_sample = None
        self._write = 0
        self._dirty = True
        self.channelCountChanged.emit()

    @Property(bool, notify=showPredictionChanged)
    def showPrediction(self):
        return self._show_prediction

    @showPrediction.setter
    def showPrediction(self, show):
        if bool(show) == self._show_prediction:
            return
        self._show_prediction = bool(show)
        self._dirty = True
        self.showPredictionChanged.emit()

    @Property(bool, notify=predictionAvailableChanged)
    def predictionAvailable(self):
        """True while the incoming blocks carry model predictions."""
        return self._pred_hold is not None

    def _set_prediction_hold(self, values, sample=0):
        was_available = self._pred_hold is not None
        self._pred_hold = values
        self._pred_hold_sample = sample
        if was_available != (values is not None):
            self.predictionAvailableChanged.emit()

    def _fill_prediction(self, end, first, stop, values):
        """Write ``values`` (channels,) or NaN for absolute samples [first, stop).

        ``end`` is the absolute sample index at the write head ``self._write``.
        """
        first = max(first, end - 4000)
        if stop <= first:
            return
        positions = (self._write - (end - np.arange(first, stop))) % 4000
        self.pred[:, positions] = np.nan if values is None else values[:, None]

    def _fill_ramp(self, end, first, stop, first_values, stop_values):
        """Linearly interpolate from ``first_values`` at ``first`` towards ``stop_values`` at ``stop``."""
        samples = np.arange(max(first, end - 4000), stop)
        if len(samples) == 0:
            return
        weight = (samples - first) / (stop - first)
        positions = (self._write - (end - samples)) % 4000
        self.pred[:, positions] = first_values[:, None] + (stop_values - first_values)[:, None] * weight

    def _write_predictions(self, block, n):
        """Align ``block.predictions`` with the labels just written to the ring buffer."""
        start = block.start_sample
        end = start + n
        if self._next_sample != start:
            # Gap, seek or loop of the recording: the held prediction is stale.
            self._set_prediction_hold(None)
        self._next_sample = end
        predictions = block.predictions
        if predictions is not None and predictions.shape[0] == self._channel_count and predictions.shape[1]:
            indices = np.asarray(block.prediction_samples, dtype=np.int64)
            # Connect consecutive predictions with straight lines (like a line plot of the
            # 50 Hz points); only the newest one is held until the next arrives.
            prev_value, prev_index = self._pred_hold, self._pred_hold_sample
            for j, index in enumerate(indices):
                index = int(index)
                value = np.asarray(predictions[:, j], dtype=float)
                if prev_value is not None and prev_index < index:
                    self._fill_ramp(end, prev_index, index, prev_value, value)
                prev_value, prev_index = value, index
            self._fill_prediction(end, prev_index, end, prev_value)
            self._set_prediction_hold(prev_value, prev_index)
        else:
            if self._pred_hold is not None and end - self._pred_hold_sample > PREDICTION_HOLD_S * block.sample_rate:
                self._set_prediction_hold(None)
            self._fill_prediction(end, start, end, self._pred_hold)

    def consume(self):
        changed = False
        while True:
            try:
                block = self._queue.get_nowait()
            except Empty:
                break
            if self._data_type == "joint_angles":
                if block.labels is None:
                    continue
                samples = block.labels[:, -4000:]
            else:
                samples = block.samples[:, -4000:]
            # Discard queued blocks from the previous channel layout.
            if samples.shape[0] != self._channel_count:
                continue
            n = samples.shape[1]
            first = min(n, 4000-self._write)
            self.data[:, self._write:self._write+first] = samples[:, :first]
            if first < n:
                self.data[:, :n-first] = samples[:, first:]
            self._write = (self._write+n) % 4000
            if self._data_type == "joint_angles":
                self._write_predictions(block, block.labels.shape[1])
            changed = True
        if (changed or self._dirty) and self.isVisible():
            self.prepare_image()
            self.update()
            self._dirty = False

    def prepare_image(self):
        w, h = int(self.width()), int(self.height())
        if w < 2 or h < 2:
            return
        ordered = np.concatenate((self.data[:, self._write:], self.data[:, :self._write]), axis=1)
        channels = self._channel_count
        # Bound total polygon vertices as channel count grows. Min/max buckets
        # preserve peaks while keeping the 16-channel monitor responsive.
        count = max(1, min(w//2, 2000//channels))
        starts = np.linspace(0, 4000, count+1, dtype=int)[:-1]
        # One native NumPy pass per bound, across all channels.
        low = np.minimum.reduceat(ordered, starts, axis=1)
        high = np.maximum.reduceat(ordered, starts, axis=1)
        xs = np.repeat(np.linspace(0, w-1, count), 2)
        extrema = np.stack((low, high), axis=-1).reshape(channels, -1)
        pred_extrema = None
        if self._data_type == "joint_angles" and self._show_prediction:
            pred = np.concatenate((self.pred[:, self._write:], self.pred[:, :self._write]), axis=1)
            if np.isfinite(pred).any():
                # fmin/fmax skip NaN, so buckets that are partly predicted still draw.
                pred_low = np.fmin.reduceat(pred, starts, axis=1)
                pred_high = np.fmax.reduceat(pred, starts, axis=1)
                pred_extrema = np.stack((pred_low, pred_high), axis=-1).reshape(channels, -1)
        image = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        image.fill(QColor('#141e29'))
        painter = QPainter(image)
        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setPen(QPen(QColor('#23323e'), 1))
        for x in range(0, w, 80):
            painter.drawLine(x, 0, x, h)
        colors = [
            "#FFB3BA", "#FFDFBA", "#FFFFBA", "#BAFFC9", "#BAE1FF",
            "#D7BAFF", "#FFC4E1", "#C4F0FF", "#D5F5C8", "#F5D0A9",
            "#F6C6D8", "#C9C9FF", "#B8E0D2", "#FFE5B4", "#DCC6E0",
            "#A8DADC", "#F4ACB7", "#CDEAC0", "#F9D5E5", "#BDE0FE",
            "#E2C2FF", "#FFD6A5", "#CAFFBF", "#FDFFB6", "#9BF6FF",
            "#FFC6FF", "#E4C1F9", "#C1FBA4", "#FAD2E1", "#CDE7F0"
        ]
        for channel in range(channels):
            color = colors[channel]
            center = (channel+.5)*h/channels
            painter.save()
            painter.setClipRect(QRectF(0, channel*h/channels, w, h/channels))
            painter.setPen(QPen(QColor('#283641'), 1))
            painter.drawLine(0, int(center), w, int(center))
            if self._data_type == "emg":
                ys = center - extrema[channel]*h/(2*channels*0.025)
            else:
                ys = center - extrema[channel]*h/(2*channels*2)
            polygon = QPolygonF([QPointF(float(x), float(y)) for x, y in zip(xs, ys)])
            painter.setPen(QPen(QColor(color), 1))
            painter.drawPolyline(polygon)
            if pred_extrema is not None:
                pred_ys = center - pred_extrema[channel]*h/(2*channels*2)
                painter.setPen(QPen(QColor(PREDICTION_COLOR), 1))
                self._draw_finite_runs(painter, xs, pred_ys)
            painter.restore()
        painter.end()
        self._image = image

    @staticmethod
    def _draw_finite_runs(painter, xs, ys):
        """Draw a polyline per run of finite values (NaN = no prediction there)."""
        finite = np.isfinite(ys).astype(np.int8)
        edges = np.flatnonzero(np.diff(np.concatenate(([0], finite, [0]))))
        for first, stop in zip(edges[::2], edges[1::2]):
            if stop - first < 2:
                continue
            painter.drawPolyline(QPolygonF([
                QPointF(float(x), float(y)) for x, y in zip(xs[first:stop], ys[first:stop])
            ]))

    def paint(self, painter: QPainter):
        if not self._image.isNull():
            painter.drawImage(QPointF(0, 0), self._image)
