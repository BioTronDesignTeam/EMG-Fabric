from queue import Empty
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot, QUrl
from .inference import VEMG2POSEInference

class MLController(QObject):
    bus = None
    modelchanged = Signal()
    inferchanged = Signal()
    def __init__(self):
        super().__init__()
        self._model_id:str = "tracking_vemg2pose"
        self._ckpt = ""
        self._models = ["tracking_vemg2pose","regression_vemg2pose"]
        self._modelIndex: int = 0
        self.module = VEMG2POSEInference()
        self._queue = self.bus.subscribe()
        self._get_inference = False
        self._prediction: np.ndarray = None
        self._channel_count = 16
        self._write = 0
        self._infer = True
        self._time_sample = 2000
        self.data = np.zeros((self._channel_count, self._time_sample))
        self._filled = 0
        # self._pool = ThreadPoolExecutor(
        #     max_workers=1,
        #     thread_name_prefix='ml-inference'
        # ) idk what this is used for
        self._timer=QTimer(self);self._timer.timeout.connect(self.consume);self._timer.start(33)

    def consume(self):
        while True:
            try:
                block = self._queue.get_nowait()
            except Empty:
                break
            if self._get_inference:
                samples = block.samples[:, -self._time_sample:]
            else: 
                continue
            # Discard queued blocks from the previous channel layout.
            if samples.shape[0] != self._channel_count:
                continue
            self._infer = not self._infer
            n = samples.shape[1]
            self._filled += n
            first = min(n, self._time_sample-self._write)
            self.data[:, self._write:self._write+first] = samples[:, :first]
            if first < n:
                self.data[:, :n-first] = samples[:, first:]
            self._write = (self._write+n) % self._time_sample
            if self._infer and self._filled > self._time_sample:
                ordered = np.concatenate((self.data[:, self._write:], self.data[:, :self._write]), axis=1)
                self._prediction = self.module.predict(ordered)
                print(self._prediction.shape)


    @Property(int,notify=modelchanged)
    def modelIndex(self):
        return self._modelIndex
    @Property(str,notify=modelchanged)
    def model_id(self):
        return self._model_id
    @Property(list,constant=True)
    def models(self):
        return self._models
    @Property(str,notify=modelchanged)
    def checkpoint(self):
        return self._ckpt
    @Property(bool,notify=inferchanged)
    def get_inference(self):
        return self._get_inference
    @Property(int,constant=True)
    def channel_count(self):
        return self._channel_count

    @Slot()
    def toggle_inference(self):
        self._get_inference = not self._get_inference
        self.inferchanged.emit()
        if self.module:
            self.module.reset() 
        
    @Slot(str)
    def setModel(self,model_id):        
        self._model_id = model_id
        self._modelIndex = self._models.index(model_id)
        self.modelchanged.emit()
        self.load_model()

    @Slot(str)
    def loadcheckpointFile(self,url):
            self._ckpt = QUrl(url).toLocalFile()
            self.modelchanged.emit()
            self.load_model()

    def load_model(self):
        self.module.load_model(self._model_id,self._ckpt)

    
    def close(self):
        self._timer.stop()
        #self._pool.shutdown(wait=True, cancel_futures=True)