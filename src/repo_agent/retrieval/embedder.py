"""Turning text into vectors: the ``Embedder`` port and its local adapter.

The adapter runs a small static embedding model trained on code, on the CPU.
Repository text never leaves the machine to be embedded and nothing is billed.
The model files are downloaded once from the Hugging Face Hub, pinned to an
exact revision so that the same code always produces the same vectors.
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

MODEL_REPOSITORY = "minishlab/potion-code-16M"
MODEL_REVISION = "1b0ff71095656b23306542bbad34a09109673720"
MODEL_FILES = ("config.json", "model.safetensors", "tokenizer.json")

Vectors = NDArray[np.float32]


class EmbedderUnavailableError(RuntimeError):
    """The optional embedding package is missing or its model cannot be loaded."""


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> Vectors:
        """One row per text. Texts with similar meaning get similar rows."""
        ...


def _model_directory(hub: Any) -> str:
    """The pinned model on disk. The network is used only if it is not there yet."""
    wanted: dict[str, Any] = {
        "repo_id": MODEL_REPOSITORY,
        "revision": MODEL_REVISION,
        "allow_patterns": list(MODEL_FILES),
    }
    try:
        cached = Path(hub.snapshot_download(**wanted, local_files_only=True))
        if all((cached / name).is_file() for name in MODEL_FILES):
            return str(cached)
    except FileNotFoundError:  # the hub's "not cached" error is a subclass
        pass
    return str(hub.snapshot_download(**wanted))


class StaticEmbedder:
    """Local embeddings from a pinned Model2Vec model."""

    def __init__(self, model: Any) -> None:
        self._model = model

    @classmethod
    def load(cls) -> StaticEmbedder:
        try:
            hub = importlib.import_module("huggingface_hub")
            model2vec = importlib.import_module("model2vec")
        except ImportError as error:
            raise EmbedderUnavailableError(
                'code search needs an extra package: pip install -e ".[search]"'
            ) from error
        try:
            return cls(model2vec.StaticModel.from_pretrained(_model_directory(hub)))
        except Exception as error:  # network, disk or format: all mean "no model"
            raise EmbedderUnavailableError(
                f"cannot load the embedding model: {type(error).__name__}"
            ) from error

    def embed(self, texts: Sequence[str]) -> Vectors:
        return np.asarray(self._model.encode(list(texts)), dtype=np.float32)
