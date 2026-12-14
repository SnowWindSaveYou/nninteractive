from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any

import numpy as np

from .image_loader import load_volume_zyx
from .models import ImageMetadata, PromptRecord
from .transforms import (
    box_zyx_to_xyz_pairs,
    mask_zyx_to_nninteractive_target,
    nninteractive_target_to_mask_zyx,
    point_zyx_to_xyz,
    volume_zyx_to_nninteractive_image,
)


logger = logging.getLogger(__name__)


@dataclass
class InferenceContext:
    session_id: str
    case_id: str
    image_uri: str
    image: ImageMetadata


class InferenceEngine(ABC):
    def startup(self) -> None:
        """Initialize process-wide inference resources before serving requests."""

    def shutdown(self) -> None:
        """Release process-wide and per-session inference resources."""

    def readiness(self) -> dict[str, object]:
        return {"ready": True, "state": "ready"}

    @abstractmethod
    def create_session(self, context: InferenceContext) -> None:
        pass

    @abstractmethod
    def load_model(self, session_id: str) -> None:
        pass

    @abstractmethod
    def load_image(self, session_id: str, shape_zyx: list[int]) -> None:
        pass

    @abstractmethod
    def close_session(self, session_id: str) -> None:
        pass

    @abstractmethod
    def reset_segment(self, session_id: str, segment_id: str, shape_zyx: list[int]) -> np.ndarray:
        pass

    @abstractmethod
    def run_prompts(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        pass

    @abstractmethod
    def restore_state(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        """Rebuild the engine's interaction state for ``prompts`` without inference.

        Used by server-side undo: the session is reset, the target buffer is seeded
        with the mask the segment is being restored to, and every remaining prompt is
        re-applied with prediction disabled. Returns the mask matching that state.
        """
        pass


class MockInferenceEngine(InferenceEngine):
    """Deterministic lightweight engine for API and Unity integration testing.

    It does not perform AI inference. It writes simple geometric blobs from point/box prompts
    into a uint8 [Z,Y,X] mask so the frontend can validate the complete data path.
    """

    def __init__(self) -> None:
        self.sessions: dict[str, InferenceContext] = {}

    def startup(self) -> None:
        pass

    def shutdown(self) -> None:
        self.sessions.clear()

    def readiness(self) -> dict[str, object]:
        return {"ready": True, "state": "ready", "artifacts_loaded": True, "warmed_up": True}

    def create_session(self, context: InferenceContext) -> None:
        self.sessions[context.session_id] = context

    def load_model(self, session_id: str) -> None:
        if session_id not in self.sessions:
            raise RuntimeError(f"Unknown mock nnInteractive session: {session_id}")

    def load_image(self, session_id: str, shape_zyx: list[int]) -> None:
        if session_id not in self.sessions:
            raise RuntimeError(f"Unknown mock nnInteractive session: {session_id}")

    def close_session(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)
    def reset_segment(self, session_id: str, segment_id: str, shape_zyx: list[int]) -> np.ndarray:
        return np.zeros(shape_zyx, dtype=np.uint8)

    def run_prompts(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        mask = np.zeros(shape_zyx, dtype=np.uint8) if previous_mask is None else previous_mask.copy()
        for prompt in prompts:
            if prompt.type == "point":
                self._apply_point(mask, prompt.payload["point"], prompt.polarity == "positive")
            elif prompt.type == "box":
                self._apply_box(mask, prompt.payload["box"], prompt.polarity == "positive")
        return mask

    def restore_state(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        # The mock engine has no hidden state: applying every remaining prompt to an
        # empty mask reproduces the mask of the revision being restored.
        return self.run_prompts(session_id, segment_id, shape_zyx, prompts, None)

    def _apply_point(self, mask: np.ndarray, point_zyx: list[int], positive: bool) -> None:
        z, y, x = point_zyx
        radius = 4
        z0, z1 = max(0, z - radius), min(mask.shape[0], z + radius + 1)
        y0, y1 = max(0, y - radius), min(mask.shape[1], y + radius + 1)
        x0, x1 = max(0, x - radius), min(mask.shape[2], x + radius + 1)
        zz, yy, xx = np.ogrid[z0:z1, y0:y1, x0:x1]
        sphere = (zz - z) ** 2 + (yy - y) ** 2 + (xx - x) ** 2 <= radius**2
        region = mask[z0:z1, y0:y1, x0:x1]
        region[sphere] = 1 if positive else 0

    def _apply_box(self, mask: np.ndarray, box: list[int], positive: bool) -> None:
        z0, z1, y0, y1, x0, x1 = box
        z1 += 1
        y1 += 1
        x1 += 1
        mask[z0:z1, y0:y1, x0:x1] = 1 if positive else 0


class LocalNNInteractiveEngine(InferenceEngine):
    """Local nnInteractive adapter skeleton.

    This class performs the project-specific protocol conversion and dependency wiring.
    It is intentionally conservative: without a configured image loader and model folder it
    raises clear runtime errors instead of silently pretending to run real inference.
    """

    def __init__(self, model_dir: str | None = None, device: str = "cuda") -> None:
        self.model_dir = model_dir
        self.device = device
        self.sessions: dict[str, Any] = {}
        self._artifacts: dict[str, Any] | None = None
        self._model_state = "not_loaded"
        self._model_error: str | None = None
        self._model_lock = threading.RLock()
        try:
            import torch  # type: ignore
            from nnInteractive.inference.inference_session import nnInteractiveInferenceSession  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "Local nnInteractive engine requires torch and nnInteractive. "
                "Install backend real dependencies or use engine=mock."
            ) from exc
        self._torch = torch
        self._session_cls = nnInteractiveInferenceSession

    def startup(self) -> None:
        if self._artifacts is not None:
            return
        if not self.model_dir:
            raise RuntimeError("NNInteractive model_dir is required for local engine")
        with self._model_lock:
            if self._artifacts is not None:
                return
            self._model_state = "loading"
            self._model_error = None
            started = time.perf_counter()
            loader = self._session_cls(device=self._torch.device(self.device))
            warmup = None
            try:
                artifacts = loader._load_model_artifacts_from_disk(self.model_dir)
                warmup = self._session_cls(device=self._torch.device(self.device))
                warmup.initialize_from_loaded_artifacts(artifacts)
                warmup.warmup()
                artifacts["network"] = warmup.network
                self._artifacts = artifacts
                self._model_state = "ready"
                logger.info(
                    "nnInteractive shared model ready model_dir=%s elapsed_ms=%.1f",
                    self.model_dir,
                    (time.perf_counter() - started) * 1000,
                )
            except Exception as exc:
                self._model_state = "error"
                self._model_error = str(exc)
                raise
            finally:
                try:
                    loader.executor.shutdown(wait=False)
                except Exception:
                    pass
                try:
                    if warmup is not None:
                        warmup.executor.shutdown(wait=False)
                except Exception:
                    pass

    def shutdown(self) -> None:
        for session_id in list(self.sessions):
            self.close_session(session_id)
        self._artifacts = None
        self._model_state = "not_loaded"

    def readiness(self) -> dict[str, object]:
        body: dict[str, object] = {
            "ready": self._model_state == "ready",
            "state": self._model_state,
            "artifacts_loaded": self._artifacts is not None,
            "warmed_up": self._artifacts is not None,
        }
        if self._model_error is not None:
            body["error"] = self._model_error
        return body

    def create_session(self, context: InferenceContext) -> None:
        if self._artifacts is None:
            raise RuntimeError("Local nnInteractive model is not ready")
        self.sessions[context.session_id] = {
            "context": context,
            "session": self._session_cls(device=self._torch.device(self.device)),
            "image_loaded": False,
        }
        self.sessions[context.session_id]["session"].initialize_from_loaded_artifacts(self._artifacts)

    def load_model(self, session_id: str) -> None:
        self._entry(session_id)
        if self._artifacts is None:
            raise RuntimeError("Local nnInteractive model is not ready")

    def load_image(self, session_id: str, shape_zyx: list[int]) -> None:
        entry = self._entry(session_id)
        if entry["image_loaded"]:
            return
        self.load_model(session_id)
        started = time.perf_counter()
        self._ensure_image_loaded(entry, shape_zyx)
        logger.info(
            "nnInteractive image loaded session_id=%s shape_zyx=%s elapsed_ms=%.1f",
            session_id,
            shape_zyx,
            (time.perf_counter() - started) * 1000,
        )

    def close_session(self, session_id: str) -> None:
        entry = self.sessions.pop(session_id, None)
        if entry:
            try:
                entry["session"]._reset_session()
            except Exception:
                pass

    def reset_segment(self, session_id: str, segment_id: str, shape_zyx: list[int]) -> np.ndarray:
        entry = self._entry(session_id)
        entry["session"].reset_interactions()
        return np.zeros(shape_zyx, dtype=np.uint8)

    def run_prompts(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        entry = self._entry(session_id)
        self.load_image(session_id, shape_zyx)
        session = entry["session"]
        target = np.zeros(tuple(reversed(shape_zyx)), dtype=np.uint8)
        if previous_mask is not None:
            target[:] = mask_zyx_to_nninteractive_target(previous_mask)
        session.set_target_buffer(target)

        for prompt in prompts:
            include = prompt.polarity == "positive"
            if prompt.type == "point":
                session.add_point_interaction(point_zyx_to_xyz(prompt.payload["point"]), include_interaction=include)
            elif prompt.type == "box":
                session.add_bbox_interaction(box_zyx_to_xyz_pairs(prompt.payload["box"]), include_interaction=include)
            else:
                raise RuntimeError(f"Unsupported prompt type for local engine: {prompt.type}")
        return nninteractive_target_to_mask_zyx(target).astype(np.uint8, copy=False)

    def restore_state(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        entry = self._entry(session_id)
        self.load_image(session_id, shape_zyx)
        session = entry["session"]
        session.reset_interactions()
        target = np.zeros(tuple(reversed(shape_zyx)), dtype=np.uint8)
        if previous_mask is not None:
            target[:] = mask_zyx_to_nninteractive_target(previous_mask)
        session.set_target_buffer(target)

        # Re-adding the prompts is bookkeeping: coordinates, polarity and the running
        # interaction intensity (prompt decay) come out exactly as they would have
        # while the clicks were originally submitted. The SDK's own single-level undo
        # is unused by this backend, so suppress its per-interaction snapshots — each
        # one is a full synchronous blosc2 compression of the interaction tensor.
        saved_supports_undo = getattr(session, "supports_undo", None)
        if saved_supports_undo is not None:
            session.supports_undo = False
        try:
            for prompt in prompts:
                include = prompt.polarity == "positive"
                if prompt.type == "point":
                    session.add_point_interaction(
                        point_zyx_to_xyz(prompt.payload["point"]),
                        include_interaction=include,
                        run_prediction=False,
                    )
                elif prompt.type == "box":
                    session.add_bbox_interaction(
                        box_zyx_to_xyz_pairs(prompt.payload["box"]),
                        include_interaction=include,
                        run_prediction=False,
                    )
                else:
                    raise RuntimeError(f"Unsupported prompt type for local engine: {prompt.type}")
        finally:
            if saved_supports_undo is not None:
                session.supports_undo = saved_supports_undo
        return nninteractive_target_to_mask_zyx(target).astype(np.uint8, copy=False)

    def _entry(self, session_id: str) -> dict[str, Any]:
        entry = self.sessions.get(session_id)
        if entry is None:
            raise RuntimeError(f"Unknown local nnInteractive session: {session_id}")
        return entry

    def _ensure_image_loaded(self, entry: dict[str, Any], shape_zyx: list[int]) -> None:
        if entry["image_loaded"]:
            return
        context = entry["context"]
        volume_zyx = load_volume_zyx(context.image_uri, shape_zyx)
        image_cxyz = volume_zyx_to_nninteractive_image(volume_zyx)
        entry["session"].set_image(image_cxyz, image_properties={
            "spacing_xyz": context.image.spacing_xyz,
            "origin_xyz": context.image.origin_xyz,
            "direction_3x3": context.image.direction_3x3,
        })
        entry["image_loaded"] = True


class RemoteNNInteractiveEngine(InferenceEngine):
    """Adapter for official nnInteractiveRemoteInferenceSession.

    The remote session already manages the official server lease and target buffer.
    This adapter keeps the Unity-facing protocol stable by converting all project
    coordinates/layouts before calling the official client API.
    """

    def __init__(
        self,
        server_url: str | None = None,
        api_key: str | None = None,
        session_factory: Any | None = None,
    ) -> None:
        self.server_url = server_url
        self.api_key = api_key
        self.session_factory = session_factory or self._load_default_session_factory()
        self.sessions: dict[str, dict[str, Any]] = {}

    def create_session(self, context: InferenceContext) -> None:
        if not self.server_url and self.session_factory is None:
            raise RuntimeError("server_url is required for remote nnInteractive engine")
        remote = self.session_factory(self.server_url, api_key=self.api_key)
        self.sessions[context.session_id] = {
            "context": context,
            "session": remote,
            "image_loaded": False,
        }

    def load_model(self, session_id: str) -> None:
        if session_id not in self.sessions:
            raise RuntimeError(f"Unknown remote nnInteractive session: {session_id}")

    def load_image(self, session_id: str, shape_zyx: list[int]) -> None:
        entry = self._entry(session_id)
        if entry["image_loaded"]:
            return
        started = time.perf_counter()
        context = entry["context"]
        volume_zyx = load_volume_zyx(context.image_uri, shape_zyx)
        image_cxyz = volume_zyx_to_nninteractive_image(volume_zyx)
        entry["session"].set_image(image_cxyz, image_properties={
            "spacing_xyz": context.image.spacing_xyz,
            "origin_xyz": context.image.origin_xyz,
            "direction_3x3": context.image.direction_3x3,
        })
        entry["image_loaded"] = True
        logger.info(
            "nnInteractive image loaded session_id=%s shape_zyx=%s elapsed_ms=%.1f",
            session_id,
            shape_zyx,
            (time.perf_counter() - started) * 1000,
        )

    def close_session(self, session_id: str) -> None:
        entry = self.sessions.pop(session_id, None)
        if entry is not None and hasattr(entry["session"], "close"):
            entry["session"].close()

    def reset_segment(self, session_id: str, segment_id: str, shape_zyx: list[int]) -> np.ndarray:
        entry = self._entry(session_id)
        entry["session"].reset_interactions()
        return np.zeros(shape_zyx, dtype=np.uint8)

    def run_prompts(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        entry = self._entry(session_id)
        self.load_image(session_id, shape_zyx)
        remote = entry["session"]
        target = np.zeros(tuple(reversed(shape_zyx)), dtype=np.uint8)
        if previous_mask is not None:
            target[:] = mask_zyx_to_nninteractive_target(previous_mask)
        remote.set_target_buffer(target)

        for prompt in prompts:
            include = prompt.polarity == "positive"
            if prompt.type == "point":
                remote.add_point_interaction(point_zyx_to_xyz(prompt.payload["point"]), include_interaction=include)
            elif prompt.type == "box":
                remote.add_bbox_interaction(box_zyx_to_xyz_pairs(prompt.payload["box"]), include_interaction=include)
            else:
                raise RuntimeError(f"Unsupported prompt type for remote engine: {prompt.type}")
        return nninteractive_target_to_mask_zyx(target).astype(np.uint8, copy=False)

    def restore_state(
        self,
        session_id: str,
        segment_id: str,
        shape_zyx: list[int],
        prompts: list[PromptRecord],
        previous_mask: np.ndarray | None,
    ) -> np.ndarray:
        entry = self._entry(session_id)
        self.load_image(session_id, shape_zyx)
        remote = entry["session"]
        remote.reset_interactions()
        target = np.zeros(tuple(reversed(shape_zyx)), dtype=np.uint8)
        if previous_mask is not None:
            target[:] = mask_zyx_to_nninteractive_target(previous_mask)
        remote.set_target_buffer(target)
        for prompt in prompts:
            include = prompt.polarity == "positive"
            if prompt.type == "point":
                remote.add_point_interaction(
                    point_zyx_to_xyz(prompt.payload["point"]),
                    include_interaction=include,
                    run_prediction=False,
                )
            elif prompt.type == "box":
                remote.add_bbox_interaction(
                    box_zyx_to_xyz_pairs(prompt.payload["box"]),
                    include_interaction=include,
                    run_prediction=False,
                )
            else:
                raise RuntimeError(f"Unsupported prompt type for remote engine: {prompt.type}")
        return nninteractive_target_to_mask_zyx(target).astype(np.uint8, copy=False)

    def _entry(self, session_id: str) -> dict[str, Any]:
        entry = self.sessions.get(session_id)
        if entry is None:
            raise RuntimeError(f"Unknown remote nnInteractive session: {session_id}")
        return entry

    def _ensure_image_loaded(self, entry: dict[str, Any], shape_zyx: list[int]) -> None:
        if entry["image_loaded"]:
            return
        context = entry["context"]
        volume_zyx = load_volume_zyx(context.image_uri, shape_zyx)
        image_cxyz = volume_zyx_to_nninteractive_image(volume_zyx)
        entry["session"].set_image(image_cxyz, image_properties={
            "spacing_xyz": context.image.spacing_xyz,
            "origin_xyz": context.image.origin_xyz,
            "direction_3x3": context.image.direction_3x3,
        })
        entry["image_loaded"] = True

    def _load_default_session_factory(self):
        try:
            from nnInteractive.inference.remote import nnInteractiveRemoteInferenceSession  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "Remote nnInteractive engine requires nninteractive-client. "
                "Install remote dependencies or use engine=mock."
            ) from exc
        return nnInteractiveRemoteInferenceSession


def create_engine(
    name: str,
    *,
    local_model_dir: str | None = None,
    local_device: str = "cuda",
    remote_server_url: str | None = None,
    remote_api_key: str | None = None,
) -> InferenceEngine:
    if name == "mock":
        return MockInferenceEngine()
    if name == "local":
        return LocalNNInteractiveEngine(model_dir=local_model_dir, device=local_device)
    if name == "remote":
        return RemoteNNInteractiveEngine(server_url=remote_server_url, api_key=remote_api_key)
    raise ValueError(f"Unsupported inference engine: {name}")
