import dataclasses
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty

import numpy as np
from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot, QUrl

from ..core.messages import SignalBlock
from .inference import EMG_SAMPLE_RATE, EXPERIMENTS, load_streaming_engine

# FileSource (ml/data.py) divides the emg2pose recordings by 4000 for display. The
# checkpoints were trained on the raw values, so the model input is scaled back.
EMG_INPUT_SCALE = 4000.0


def _block_end(block: SignalBlock) -> int:
    return block.start_sample + block.samples.shape[1]


class MLController(QObject):
    """Streaming emg2pose inference between ``input_bus`` and ``output_bus``.

    A worker thread takes every block from ``input_bus`` (40 samples at 2 kHz) and
    republishes it on ``output_bus``. While inference is enabled and a model is loaded the
    republished block also carries the new predictions (``SignalBlock.predictions`` and
    ``SignalBlock.prediction_samples``); otherwise the block is passed through unchanged.
    Predictions follow the schedule of ``emg2pose_realtime``: the first one after 1791
    samples of context, then 50 Hz (two predictions every other 40-sample block).
    """

    input_bus = None
    output_bus = None
    modelchanged = Signal()
    inferchanged = Signal()
    statuschanged = Signal()

    def __init__(self, device="auto", reset_interval_s=5.0):
        super().__init__()
        self._models = list(EXPERIMENTS)
        self._model_id = "regression_vemg2pose"
        self._modelIndex = self._models.index(self._model_id)
        self._ckpt = ""
        self._device = device
        self._reset_interval_s = float(reset_interval_s)
        self._channel_count = 16
        self.sample_rate = EMG_SAMPLE_RATE
        self.input_scale = EMG_INPUT_SCALE

        # Shared with the worker thread, guarded by _lock.
        self._lock = threading.Lock()
        self._engine = None
        self._get_inference = False
        self._reset_pending = False
        self._worker_note = ""
        self._warmup = 0.0
        self._timing = deque(maxlen=500)  # (time, compute s, data s)
        self._gaps = 0  # input gaps since inference was enabled (each restarts the stream)

        # Worker thread only.
        self._expected_sample = None

        # GUI thread only.
        self._model_info = None
        self._load_future = None
        self._load_message = "No model loaded"
        self._status = self._load_message

        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ml-model-loader")
        self._queue = self.input_bus.subscribe()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="ml-inference", daemon=True)
        self._thread.start()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(250)

    # ------------------------------------------------------------ worker thread
    def _run(self):
        while not self._stop.is_set():
            try:
                blocks = [self._queue.get(timeout=0.1)]
            except Empty:
                continue
            # Take everything that queued up while the last call ran, so a backlog is
            # computed in one network call instead of one call per 40-sample block
            # (same as the pending-chunk merge in emg2pose_realtime).
            while True:
                try:
                    blocks.append(self._queue.get_nowait())
                except Empty:
                    break
            for block in self._process(blocks):
                self.output_bus.publish(block)

    def _process(self, blocks: list[SignalBlock]) -> list[SignalBlock]:
        with self._lock:
            engine = self._engine
            infer = self._get_inference
            reset, self._reset_pending = self._reset_pending, False
        if engine is None:
            return blocks
        if reset:
            engine.reset()
            self._expected_sample = None
        if not infer:
            return blocks

        out = list(blocks)
        run: list[int] = []  # positions in `out` of contiguous, valid blocks
        for i, block in enumerate(blocks):
            problem = self._check_block(block, engine)
            if problem:
                self._note(problem)
                self._infer_run(engine, run, out)
                run = []
                continue
            if run and block.start_sample != _block_end(out[run[-1]]):
                self._infer_run(engine, run, out)
                run = []
            run.append(i)
        self._infer_run(engine, run, out)
        return out

    def _check_block(self, block: SignalBlock, engine) -> str:
        if block.sample_rate != self.sample_rate:
            return f"Input is {block.sample_rate} Hz, the model needs {self.sample_rate} Hz"
        if block.samples.shape[0] != engine.n_channels:
            return f"Input has {block.samples.shape[0]} channels, the model needs {engine.n_channels}"
        return ""

    def _infer_run(self, engine, run: list[int], out: list[SignalBlock]):
        """Run the engine once on contiguous blocks; the last block carries the predictions."""
        if not run:
            return
        blocks = [out[i] for i in run]
        start = blocks[0].start_sample
        if self._expected_sample is not None and start != self._expected_sample:
            # The engine restarts on a gap: 0.9 s without output, then a fresh zero pose.
            with self._lock:
                self._gaps += 1
        self._expected_sample = _block_end(blocks[-1])

        samples = blocks[0].samples if len(blocks) == 1 else np.concatenate([b.samples for b in blocks], axis=1)
        emg = samples.T.astype(np.float32) * self.input_scale
        labels = None
        if all(b.labels is not None for b in blocks):
            labels = np.concatenate([b.labels for b in blocks], axis=1).T
        t0 = time.perf_counter()
        try:
            indices, angles = engine.push(start, emg, labels)
        except Exception as exc:
            engine.reset()
            self._expected_sample = None
            self._note(f"Inference error: {type(exc).__name__}: {exc}")
            return
        now = time.perf_counter()
        with self._lock:
            self._worker_note = ""
            self._warmup = engine.warmup_fraction
            self._timing.append((now, now - t0, emg.shape[0] / self.sample_rate))
        if len(indices) == 0:
            return
        predictions = np.ascontiguousarray(angles.T)  # (20, k), channel-major like labels
        predictions.setflags(write=False)
        indices.setflags(write=False)
        out[run[-1]] = dataclasses.replace(blocks[-1], predictions=predictions, prediction_samples=indices)

    def _note(self, message: str):
        with self._lock:
            self._worker_note = message

    # --------------------------------------------------------------- GUI thread
    def _poll(self):
        future = self._load_future
        if future is not None and future.done():
            self._load_future = None
            try:
                engine, info = future.result()
            except Exception as exc:
                self._load_message = f"Load failed: {type(exc).__name__}: {exc}"
            else:
                self._model_info = info
                self._load_message = (
                    f"{info['name']} ({info['experiment']}) on {info['device']}, "
                    f"{info['parameters'] / 1e6:.1f} M parameters"
                )
                with self._lock:
                    self._engine = engine
                    # Fresh engine: the worker must also forget the expected next sample.
                    self._reset_pending = True
                    self._gaps = 0
                    self._worker_note = ""
                    self._warmup = 0.0
                    self._timing.clear()
        self._set_status(self._compose_status())

    def _compose_status(self) -> str:
        if self._load_future is not None or self._model_info is None:
            return self._load_message
        with self._lock:
            infer = self._get_inference
            note = self._worker_note
            warmup = self._warmup
            gaps = self._gaps
            now = time.perf_counter()
            recent = [(c, d) for t, c, d in self._timing if now - t < 2.0]
        if not infer:
            return f"{self._load_message}. Inference paused"
        if note:
            return note
        if not recent:
            return "Waiting for EMG input"
        if warmup < 1.0:
            return f"Collecting EMG context: {100 * warmup:.0f} % of {self._model_info['receptive_field']} samples"
        compute = sum(c for c, _ in recent)
        data = sum(d for _, d in recent)
        load = f", compute {100 * compute / data:.0f} % of real time" if data > 0 else ""
        restarts = f", {gaps} restarts after input gaps" if gaps else ""
        return f"Predicting at {self._model_info['rollout_freq']} Hz{load}{restarts}"

    def _set_status(self, status: str):
        if status != self._status:
            self._status = status
            self.statuschanged.emit()

    @Property(int, notify=modelchanged)
    def modelIndex(self):
        return self._modelIndex

    @Property(str, notify=modelchanged)
    def model_id(self):
        return self._model_id

    @Property(list, constant=True)
    def models(self):
        return self._models

    @Property(str, notify=modelchanged)
    def checkpoint(self):
        return self._ckpt

    @Property(bool, notify=inferchanged)
    def get_inference(self):
        return self._get_inference

    @Property(int, constant=True)
    def channel_count(self):
        return self._channel_count

    @Property(str, notify=statuschanged)
    def status(self):
        return self._status

    @Slot()
    def toggle_inference(self):
        with self._lock:
            self._get_inference = not self._get_inference
            self._reset_pending = True
            self._worker_note = ""
            self._warmup = 0.0
            self._gaps = 0
            self._timing.clear()
        self.inferchanged.emit()
        self._set_status(self._compose_status())

    @Slot(str)
    def setModel(self, model_id):
        if model_id not in self._models or model_id == self._model_id:
            return
        self._model_id = model_id
        self._modelIndex = self._models.index(model_id)
        self.modelchanged.emit()
        self.load_model()

    @Slot(str)
    def loadcheckpointFile(self, url):
        self._ckpt = QUrl(url).toLocalFile()
        self.modelchanged.emit()
        self.load_model()

    def load_model(self):
        """Load the selected model in the background; the worker passes blocks through meanwhile."""
        with self._lock:
            self._engine = None
        self._model_info = None
        if not self._ckpt:
            self._load_message = "Choose a checkpoint file"
        else:
            self._load_message = f"Loading {Path(self._ckpt).name}…"
            # A newer request replaces the pending one; the older result is ignored.
            self._load_future = self._pool.submit(
                load_streaming_engine, self._ckpt, self._model_id, self._device, self._reset_interval_s
            )
        self._set_status(self._compose_status())

    def close(self):
        self._timer.stop()
        self._stop.set()
        self._thread.join(timeout=2)
        self._pool.shutdown(wait=False, cancel_futures=True)
