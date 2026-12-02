"""Streaming emg2pose inference for the workstation.

The network of a ``regression_vemg2pose`` or ``tracking_vemg2pose`` Lightning checkpoint is
rebuilt from the vendored ``emg2pose_main/emg2pose`` package and its weights are loaded
from the checkpoint. Only ``emg2pose.networks``, ``emg2pose.pose_modules`` and
``emg2pose.constants`` are imported, so hydra and pytorch-lightning are not needed at run
time (omegaconf is used if installed to read the checkpoint hyper-parameters).

``StreamingPoseEngine`` runs the model causally on EMG that arrives in small blocks, with
the same schedule as ``emg2pose_realtime.ml_inference.StreamingVEMG2Pose``:

1. The TDS featurizer is a strided, unpadded convolution stack, so feature frame ``k``
   depends only on samples ``[s0 + 80 k, s0 + 80 k + 1790]`` (left context 1790, total
   stride 80 samples = 25 Hz). Each frame is computed as soon as its last sample arrives.
2. Features are resampled to the 50 Hz rollout rate: each new frame yields two decoder
   steps, the midpoint with the previous frame and then the frame itself.
3. One decoder step is the loop body of ``_predict_pose`` of the pose module:
   - ``VEMG2PoseWithInitialState`` (regression): the LSTM outputs position and velocity;
     position is used for the first ``round(500 * 50 / 2000) = 12`` steps after a
     (re)initialisation, then the velocity is integrated.
   - ``StatePoseModule`` (tracking): the LSTM output is added to the previous pose
     (``predict_vel``).
   The previous pose starts at zero, or at the ground-truth label when the checkpoint was
   trained with ``provide_initial_pos`` (tracking), in which case labels must be streamed.
4. The models were trained on 5 s windows, so the decoder is re-initialised every 5 s
   (``reset_interval_s``; 0 disables it).

With 40-sample input blocks the first prediction comes once 1791 samples have arrived,
then blocks alternately produce zero and two predictions (50 Hz on average).
"""

from __future__ import annotations

import pickle
import types
from pathlib import Path
from typing import Any

import numpy as np
import torch

from .emg2pose_main.emg2pose.constants import EMG_SAMPLE_RATE, JOINTS, NUM_JOINTS
from .emg2pose_main.emg2pose.networks import Conv1dBlock, SequentialLSTM, TdsNetwork, TdsStage
from .emg2pose_main.emg2pose.pose_modules import StatePoseModule, VEMG2PoseWithInitialState

JOINT_NAMES = tuple(joint.name for joint in JOINTS)

# Experiment name -> pose module class it instantiates (config/experiment/*.yaml).
EXPERIMENTS = {
    "regression_vemg2pose": "VEMG2PoseWithInitialState",
    "tracking_vemg2pose": "StatePoseModule",
}

TDS_FEATURES = 64  # out_channels of the last TdsStage in config/network/tds.yaml


# --------------------------------------------------------------------------- loading
class _MissingClass:
    """Stand-in for classes that cannot be imported while unpickling checkpoint metadata."""

    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(self, *args, **kwargs):
        pass

    def __setstate__(self, state):
        self.__dict__["_state"] = state


class _LenientUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        try:
            return super().find_class(module, name)
        except (ImportError, AttributeError):
            return type(name, (_MissingClass,), {"__module__": module})


_lenient_pickle = types.ModuleType("lenient_pickle")
_lenient_pickle.Unpickler = _LenientUnpickler
_lenient_pickle.load = pickle.load
_lenient_pickle.loads = pickle.loads
_lenient_pickle.dump = pickle.dump
_lenient_pickle.dumps = pickle.dumps


def _torch_load(path: Path) -> Any:
    try:
        return torch.load(path, map_location="cpu", weights_only=False)
    except (ImportError, AttributeError, pickle.UnpicklingError):
        # Hyper-parameters reference classes that are not importable here (usually
        # omegaconf). Only the tensors and plain values are needed.
        return torch.load(path, map_location="cpu", weights_only=False, pickle_module=_lenient_pickle)


def _cfg_get(cfg: Any, key: str, default: Any) -> Any:
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default) if hasattr(cfg, "get") else getattr(cfg, key, default)
    except Exception:
        return default
    return default if value is None else value


def resolve_device(device: str | torch.device | None) -> torch.device:
    if device is None or str(device) in ("", "auto"):
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    return torch.device(device)


def _build_tds_network() -> TdsNetwork:
    """``config/network/tds.yaml``."""
    return TdsNetwork(
        conv_blocks=[
            Conv1dBlock(in_channels=16, out_channels=256, kernel_size=11, stride=5),
            Conv1dBlock(in_channels=256, out_channels=256, kernel_size=5, stride=2),
        ],
        tds_stages=[
            TdsStage(
                in_channels=256,
                in_conv_kernel_width=17,
                in_conv_stride=4,
                num_blocks=2,
                channels=16,
                feature_width=16,
                kernel_width=9,
            ),
            TdsStage(
                in_channels=256,
                in_conv_kernel_width=9,
                in_conv_stride=2,
                num_blocks=2,
                channels=16,
                feature_width=16,
                kernel_width=5,
                out_channels=TDS_FEATURES,
            ),
        ],
    )


def load_pose_model(
    checkpoint_path: str | Path,
    experiment: str = "regression_vemg2pose",
    device: str | torch.device | None = "auto",
) -> tuple[torch.nn.Module, dict[str, Any]]:
    """Build the pose module of ``experiment`` and load the checkpoint weights.

    Returns the model in eval mode on ``device`` and a dictionary describing it
    (``provide_initial_pos`` tells whether the decoder starts from the ground truth).
    """
    if experiment not in EXPERIMENTS:
        raise ValueError(f"Unknown model '{experiment}', expected one of: {', '.join(EXPERIMENTS)}")
    path = Path(checkpoint_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Checkpoint not found: {path}")
    checkpoint = _torch_load(path)
    if not isinstance(checkpoint, dict):
        raise ValueError(f"{path.name} is not a PyTorch Lightning checkpoint")
    state_dict = checkpoint.get("state_dict", checkpoint)
    hparams = checkpoint.get("hyper_parameters") or {}

    pose_conf = _cfg_get(hparams, "network_conf", None)
    target = str(_cfg_get(pose_conf, "_target_", "")).rsplit(".", 1)[-1]
    if target:
        found = next((name for name, cls in EXPERIMENTS.items() if cls == target), None)
        if found is None:
            raise ValueError(f"{path.name} contains '{target}', which cannot be streamed")
        if found != experiment:
            raise ValueError(f"{path.name} is a {found} checkpoint, but {experiment} is selected")

    tracking = experiment == "tracking_vemg2pose"
    provide_initial_pos = bool(_cfg_get(hparams, "provide_initial_pos", tracking))
    state_condition = bool(_cfg_get(pose_conf, "state_condition", True))
    rollout_freq = int(_cfg_get(pose_conf, "rollout_freq", 50))
    decoder_conf = _cfg_get(pose_conf, "decoder", None)
    decoder = SequentialLSTM(
        in_channels=TDS_FEATURES + (NUM_JOINTS if state_condition else 0),
        out_channels=NUM_JOINTS if tracking else 2 * NUM_JOINTS,
        hidden_size=int(_cfg_get(decoder_conf, "hidden_size", 512)),
        num_layers=int(_cfg_get(decoder_conf, "num_layers", 2)),
        scale=float(_cfg_get(decoder_conf, "scale", 0.01)),
    )
    if tracking:
        predict_vel = bool(_cfg_get(pose_conf, "predict_vel", True))
        num_position_steps = 0
        model = StatePoseModule(
            network=_build_tds_network(),
            decoder=decoder,
            state_condition=state_condition,
            predict_vel=predict_vel,
            rollout_freq=rollout_freq,
        )
    else:
        predict_vel = False
        num_position_steps = int(_cfg_get(pose_conf, "num_position_steps", 500))
        model = VEMG2PoseWithInitialState(
            network=_build_tds_network(),
            decoder=decoder,
            num_position_steps=num_position_steps,
            state_condition=state_condition,
            rollout_freq=rollout_freq,
        )

    # Lightning stores the pose module under "model." (Emg2PoseModule.model); detect the
    # prefix from the first parameter name in case another wrapper was used.
    anchor = next(iter(model.state_dict()))
    prefixes = sorted({k[: -len(anchor)] for k in state_dict if k.endswith(anchor)})
    prefix = "model." if "model." in prefixes else (prefixes[0] if prefixes else "")
    weights = {k[len(prefix) :]: v for k, v in state_dict.items() if k.startswith(prefix)}
    try:
        model.load_state_dict(weights, strict=True)
    except RuntimeError as exc:
        raise ValueError(f"{path.name} does not match the {experiment} architecture:\n{exc}") from exc

    device = resolve_device(device)
    model.to(device).eval()
    info = {
        "checkpoint": str(path),
        "name": path.stem,
        "experiment": experiment,
        "device": str(device),
        "parameters": int(sum(p.numel() for p in model.parameters())),
        "left_context": int(model.left_context),
        "num_position_steps": num_position_steps,
        "predict_vel": predict_vel,
        "provide_initial_pos": provide_initial_pos,
        "rollout_freq": rollout_freq,
        "state_condition": state_condition,
        "epoch": checkpoint.get("epoch"),
        "hparams_found": hasattr(pose_conf, "get"),
    }
    return model, info


# ------------------------------------------------------------------------- streaming
class StreamingPoseEngine:
    """Causal block-by-block inference for ``VEMG2PoseWithInitialState`` and ``StatePoseModule``.

    Not thread-safe: call every method from the same thread.
    """

    def __init__(
        self,
        model: torch.nn.Module,
        reset_interval_s: float = 5.0,
        initial_pose_from_labels: bool = False,
    ):
        if int(getattr(model, "right_context", 0)) != 0:
            raise ValueError("streaming needs a causal network (right_context == 0)")
        if not isinstance(model, (VEMG2PoseWithInitialState, StatePoseModule)):
            raise TypeError(f"cannot stream {type(model).__name__}")
        self.model = model.eval()
        self.network = model.network
        self.decoder = model.decoder
        self.device = next(model.parameters()).device
        self.left_context = int(model.left_context)  # 1790 samples
        self.receptive_field = self.left_context + 1  # samples behind one feature frame
        self.stride = int(np.prod([m.stride for m in self.network.modules() if isinstance(m, Conv1dBlock)]))
        self.rollout_freq = float(model.rollout_freq)
        self.steps_per_frame = max(1, int(round(self.rollout_freq * self.stride / EMG_SAMPLE_RATE)))
        self.state_condition = bool(model.state_condition)
        self.integrate_position = isinstance(model, VEMG2PoseWithInitialState)
        if self.integrate_position:
            # Same expression as VEMG2PoseWithInitialState._predict_pose (round(12.5) == 12).
            self.num_position_steps = round(model.num_position_steps * (model.rollout_freq / EMG_SAMPLE_RATE))
            self.predict_vel = False
        else:
            self.num_position_steps = 0
            self.predict_vel = bool(model.predict_vel)
        self.initial_pose_from_labels = bool(initial_pose_from_labels)
        self.n_channels = next(m for m in self.network.modules() if isinstance(m, torch.nn.Conv1d)).in_channels
        out_features = [m for m in self.decoder.modules() if isinstance(m, torch.nn.Linear)][-1].out_features
        self.n_joints = out_features // 2 if self.integrate_position else out_features
        self._check_frame_geometry()
        self.set_reset_interval(reset_interval_s)
        self.reset()

    @torch.inference_mode()
    def _check_frame_geometry(self) -> None:
        for n_frames in (1, 3):
            length = self.receptive_field + (n_frames - 1) * self.stride
            out = self.network(torch.zeros(1, self.n_channels, length, device=self.device))
            if out.shape[-1] != n_frames:
                raise RuntimeError(
                    f"network returned {out.shape[-1]} frames for {length} samples, expected {n_frames}"
                )

    def set_reset_interval(self, seconds: float) -> None:
        """Re-initialise the decoder every ``seconds`` of output (0 = never)."""
        self.reset_interval_s = max(0.0, float(seconds))
        self._reset_steps = int(round(self.reset_interval_s * self.rollout_freq))

    def reset(self) -> None:
        """Forget the stream (call on seeks or when the input is not contiguous)."""
        self._stream_start: int | None = None
        self._buffer = np.zeros((0, self.n_channels), dtype=np.float32)
        self._labels: np.ndarray | None = None
        self._buffer_start = 0
        self._received = 0
        self._next_frame = 0
        self._last_feature: torch.Tensor | None = None
        self._steps_since_reset = 0
        self._prev_pose: torch.Tensor | None = None
        self.decoder.reset_state()

    @property
    def warmup_fraction(self) -> float:
        """Share of the 1791-sample context collected since the stream (re)started."""
        return min(1.0, self._received / self.receptive_field)

    @property
    def latency_samples(self) -> int:
        """Worst-case samples between an EMG sample and the first prediction that uses it."""
        return self.stride - 1

    def _empty(self) -> tuple[np.ndarray, np.ndarray]:
        return np.zeros(0, dtype=np.int64), np.zeros((0, self.n_joints), dtype=np.float32)

    @torch.inference_mode()
    def push(
        self, start_index: int, emg: np.ndarray, labels: np.ndarray | None = None
    ) -> tuple[np.ndarray, np.ndarray]:
        """Add EMG samples ``(n, 16)`` starting at absolute index ``start_index``.

        ``labels`` ``(n, 20)`` are the ground-truth joint angles, required only when the
        decoder starts from the ground truth (``initial_pose_from_labels``).

        Returns ``(indices, angles)``: the absolute sample index each new prediction refers
        to and the predicted joint angles ``(k, 20)`` in radians. A gap or overlap with the
        previous block restarts the stream.
        """
        emg = np.asarray(emg, dtype=np.float32)
        if emg.ndim != 2 or emg.shape[1] != self.n_channels:
            raise ValueError(f"expected EMG of shape (n, {self.n_channels}), got {emg.shape}")
        if self.initial_pose_from_labels:
            if labels is None:
                raise ValueError("this model starts from the ground-truth pose, but the input has no joint angles")
            labels = np.nan_to_num(np.asarray(labels, dtype=np.float32))
            if labels.shape != (len(emg), self.n_joints):
                raise ValueError(f"expected joint angles of shape ({len(emg)}, {self.n_joints}), got {labels.shape}")
        if len(emg) == 0:
            return self._empty()
        start_index = int(start_index)
        if self._stream_start is not None and start_index != self._buffer_start + len(self._buffer):
            self.reset()
        if self._stream_start is None:
            self._stream_start = start_index
            self._buffer_start = start_index
            self._buffer = emg.copy()
            self._labels = labels.copy() if self.initial_pose_from_labels else None
        else:
            self._buffer = np.concatenate([self._buffer, emg], axis=0)
            if self.initial_pose_from_labels:
                self._labels = np.concatenate([self._labels, labels], axis=0)
        self._received = self._buffer_start + len(self._buffer) - self._stream_start

        if self._received < self.receptive_field:
            return self._empty()
        available = (self._received - self.receptive_field) // self.stride + 1
        if available <= self._next_frame:
            return self._empty()

        k0, k1 = self._next_frame, available
        first = self._stream_start + k0 * self.stride
        stop = self._stream_start + (k1 - 1) * self.stride + self.receptive_field
        window = self._buffer[first - self._buffer_start : stop - self._buffer_start]
        x = torch.from_numpy(np.ascontiguousarray(window.T)).unsqueeze(0).to(self.device)
        features = self.network(x)[0]  # (feature_dim, k1 - k0)
        if features.shape[-1] != k1 - k0:
            raise RuntimeError(f"expected {k1 - k0} feature frames, got {features.shape[-1]}")

        r = self.steps_per_frame
        sub_step = self.stride // r
        indices: list[int] = []
        poses: list[torch.Tensor] = []
        for j in range(k1 - k0):
            feature = features[:, j]
            frame_end = self._stream_start + (k0 + j) * self.stride + self.left_context
            if self._last_feature is None:
                steps = [(feature, frame_end)]
            else:
                steps = [
                    (torch.lerp(self._last_feature, feature, (i + 1) / r), frame_end - (r - 1 - i) * sub_step)
                    for i in range(r)
                ]
            for value, index in steps:
                poses.append(self._decode(value, index))
                indices.append(index)
            self._last_feature = feature

        self._next_frame = k1
        keep_from = self._stream_start + k1 * self.stride
        self._buffer = self._buffer[keep_from - self._buffer_start :]
        if self._labels is not None:
            self._labels = self._labels[keep_from - self._buffer_start :]
        self._buffer_start = keep_from
        return np.asarray(indices, dtype=np.int64), torch.stack(poses).float().cpu().numpy()

    def _initial_pose(self, index: int, dtype: torch.dtype) -> torch.Tensor:
        if self.initial_pose_from_labels:
            label = self._labels[index - self._buffer_start]
            return torch.from_numpy(label.copy()).to(self.device, dtype).unsqueeze(0)
        return torch.zeros(1, self.n_joints, device=self.device, dtype=dtype)

    def _decode(self, feature: torch.Tensor, index: int) -> torch.Tensor:
        """One iteration of the rollout loop in the pose module's ``_predict_pose``."""
        if self._steps_since_reset == 0:
            self.decoder.reset_state()
            self._prev_pose = self._initial_pose(index, feature.dtype)
        inputs = feature.unsqueeze(0)
        if self.state_condition:
            inputs = torch.cat([inputs, self._prev_pose], dim=-1)
        output = self.decoder(inputs)
        if self.integrate_position:
            pos, vel = torch.split(output, output.shape[1] // 2, dim=1)
            pose = pos if self._steps_since_reset < self.num_position_steps else self._prev_pose + vel
        else:
            pose = output + self._prev_pose if self.predict_vel else output
        self._prev_pose = pose
        self._steps_since_reset += 1
        if self._reset_steps > 0 and self._steps_since_reset >= self._reset_steps:
            self._steps_since_reset = 0
        return pose[0]


def load_streaming_engine(
    checkpoint_path: str | Path,
    experiment: str = "regression_vemg2pose",
    device: str | torch.device | None = "auto",
    reset_interval_s: float = 5.0,
) -> tuple[StreamingPoseEngine, dict[str, Any]]:
    """Load a checkpoint and wrap it in a ``StreamingPoseEngine``."""
    model, info = load_pose_model(checkpoint_path, experiment, device)
    engine = StreamingPoseEngine(
        model,
        reset_interval_s=reset_interval_s,
        initial_pose_from_labels=info["provide_initial_pos"],
    )
    info.update(
        receptive_field=engine.receptive_field,
        stride=engine.stride,
        steps_per_frame=engine.steps_per_frame,
        position_steps=engine.num_position_steps,
        n_channels=engine.n_channels,
        n_joints=engine.n_joints,
        reset_interval_s=engine.reset_interval_s,
    )
    return engine, info
