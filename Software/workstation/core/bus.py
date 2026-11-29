from queue import Queue, Full, Empty
from threading import Lock
from weakref import ref
import traceback
from .messages import SignalBlock


class SignalBus:
    """Broadcast signal blocks to independent subscriber queues."""

    def __init__(self):
        self._subscribers = []
        self._lock = Lock()

    def subscribe(self):
        subscriber = Queue(maxsize=100)
        with self._lock:
            self._subscribers = [
                subscriber_ref
                for subscriber_ref in self._subscribers
                if subscriber_ref() is not None
            ]
            self._subscribers.append(ref(subscriber))
        return subscriber

    def publish(self, block: SignalBlock):
        with self._lock:
            subscribers = [
                subscriber
                for subscriber_ref in self._subscribers
                if (subscriber := subscriber_ref()) is not None
            ]
            self._subscribers = [
                ref(subscriber) 
                for subscriber in subscribers
            ]
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(block)
            except Full:
                try:
                    subscriber.get_nowait()
                except Empty:
                    pass

                try:
                    subscriber.put_nowait(block)
                except Full:
                    pass
