from dataclasses import dataclass
import numpy as np


@dataclass(frozen=True)
class SignalBlock:
    """Channel-major samples with a monotonic source sample index.

    ``labels`` are ground-truth joint angles ``(20, n)`` aligned with ``samples``.
    ``predictions`` are model joint angles ``(20, k)`` in radians, produced at the model's
    rollout rate; ``prediction_samples`` ``(k,)`` holds the absolute sample index each
    prediction column refers to. Both are None when the block carries no new predictions.
    """

    start_sample: int
    sample_rate: int
    samples: np.ndarray
    labels: np.ndarray = None
    predictions: np.ndarray = None
    source: str = None
    prediction_samples: np.ndarray = None
