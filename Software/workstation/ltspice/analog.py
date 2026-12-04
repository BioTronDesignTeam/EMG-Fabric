import numpy as np
from scipy import signal


class AnalogFrontEnd:
    """Behavioral Python model of the LTspice EMG analog front-end."""

    def __init__(
        self,
        fs: float = 2000.0,
        ina_gain: float = 41.0,
        hp_fc: float = 10.61,
        hp_gain: float = -20.0,
        lp_fc: float = 482.29,
        lp_gain: float = -3.0,
        out_gain: float = -0.62,
        v_ref: float = 1.02,
        v_min: float = 0.0,
        v_max: float = 3.3,
    ):
        self.fs = fs
        self.ina_gain = ina_gain
        self.hp_gain = hp_gain
        self.lp_gain = lp_gain
        self.out_gain = out_gain
        self.v_ref = v_ref
        self.v_min = v_min
        self.v_max = v_max

        # 1st-order Butterworth HPF (10.61 Hz) and LPF (482.29 Hz)
        self.b_hp, self.a_hp = signal.butter(1, hp_fc / (0.5 * fs), btype="high")
        self.b_lp, self.a_lp = signal.butter(1, lp_fc / (0.5 * fs), btype="low")

        # Filter states (zi) for causal chunk-by-chunk streaming
        self._zi_hp = signal.lfilter_zi(self.b_hp, self.a_hp) * 0.0
        self._zi_lp = signal.lfilter_zi(self.b_lp, self.a_lp) * 0.0

    def reset_state(self):
        self._zi_hp = signal.lfilter_zi(self.b_hp, self.a_hp) * 0.0
        self._zi_lp = signal.lfilter_zi(self.b_lp, self.a_lp) * 0.0

    def process_chunk(self, v1: np.ndarray, v2: np.ndarray) -> np.ndarray:
        v1 = np.asarray(v1, dtype=float)
        v2 = np.asarray(v2, dtype=float)

        # Stage 1: Instrumentation amplifier differential gain
        v_ina = self.ina_gain * (v1 - v2)

        # Stage 2: High-pass filter (~10.6 Hz) + gain (-20)
        v_hp_norm, self._zi_hp = signal.lfilter(self.b_hp, self.a_hp, v_ina, zi=self._zi_hp)
        v_hp = v_hp_norm * abs(self.hp_gain)

        # Stage 3: Low-pass filter (~482 Hz) + gain (-3)
        v_lp_norm, self._zi_lp = signal.lfilter(self.b_lp, self.a_lp, v_hp, zi=self._zi_lp)
        v_lp = v_lp_norm * abs(self.lp_gain)

        # Stage 4: Inverting output stage with non-inverting bias V_ref
        # v_out = out_gain * v_lp + (1 - out_gain) * v_ref
        bias_gain = 1.0 - self.out_gain
        v_out = self.out_gain * v_lp + bias_gain * self.v_ref

        # Clamp to ADC supply rails (0 - 3.3 V)
        return np.clip(v_out, self.v_min, self.v_max)