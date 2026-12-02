"""CLIP ViT-B/32 (OpenAI weights, MIT) as int8 ONNX: image and text embeddings on the CPU.

Files are pinned by repo revision and sha256 and live in ``~/.cache/hutch/models``; :func:`pull` fetches them.
On a 2-core laptop CPU a 10-crop page takes about 4 s under load (int8, two threads). Text embeddings are
cached on disk, so a family's label set costs nothing after its first page.
"""

import functools
import hashlib
import json
import os
import urllib.request

import numpy as np
from PIL import Image

ROOT = os.path.expanduser("~/.cache/hutch/models")
MODEL = {
    "name": "clip-b32",
    "url": "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/6b7c523703ae26e39be4b03774966f8571c7f523/",
    "files": {
        "onnx/vision_model_quantized.onnx": "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299",
        "onnx/text_model_quantized.onnx": "73baab855d406190da9faa498cfedf65f15cf309f4cc7385b7b032e6d08e5c3a",
        "tokenizer.json": "f7f3b7af117d467b58374797691a6438d3e6b9e9cef800dfd5dced7f697a90cd",
    },
}
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], np.float32)


def _path(name, root=ROOT):
    return os.path.join(root, MODEL["name"], os.path.basename(name))


def _sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def pull(root=ROOT):
    """Download any missing or mismatched model file; returns the paths. Raises on a checksum mismatch."""
    os.makedirs(os.path.join(root, MODEL["name"]), exist_ok=True)
    out = []
    for name, sha in MODEL["files"].items():
        path = _path(name, root)
        if not (os.path.isfile(path) and _sha(path) == sha):
            urllib.request.urlretrieve(MODEL["url"] + name, path + ".part")
            if _sha(path + ".part") != sha:
                os.remove(path + ".part")
                raise RuntimeError(f"checksum mismatch for {name}")
            os.replace(path + ".part", path)
        out.append(path)
    return out


def ready(root=ROOT):
    return all(os.path.isfile(_path(name, root)) for name in MODEL["files"])


def _unit(v):
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


class Embedder:
    """Lazy ONNX sessions for the image and text towers, kept warm for the life of the process."""

    def __init__(self, root=ROOT, threads=2):
        self.root, self.threads = root, threads
        self._cache_path = os.path.join(root, MODEL["name"], "text-cache.json")

    def _session(self, name):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads, opts.inter_op_num_threads = self.threads, 1
        return ort.InferenceSession(_path(name, self.root), opts, providers=["CPUExecutionProvider"])

    @functools.cached_property
    def _vision(self):
        return self._session("onnx/vision_model_quantized.onnx")

    @functools.cached_property
    def _text(self):
        return self._session("onnx/text_model_quantized.onnx")

    @functools.cached_property
    def _tokenizer(self):
        from tokenizers import Tokenizer
        return Tokenizer.from_file(_path("tokenizer.json", self.root))

    @functools.cached_property
    def _cache(self):
        try:
            with open(self._cache_path) as f:
                return {k: np.array(v, np.float32) for k, v in json.load(f).items()}
        except (OSError, ValueError):
            return {}

    def images(self, crops):
        """Unit embeddings ``(n, 512)`` for PIL images, each squashed to 224x224 (crops are near square)."""
        if not crops:
            return np.zeros((0, 512), np.float32)
        batch = np.stack([np.asarray(c.convert("RGB").resize((224, 224), Image.BICUBIC), np.float32) / 255
                          for c in crops])
        pixels = ((batch - MEAN) / STD).transpose(0, 3, 1, 2)
        return _unit(self._vision.run(None, {"pixel_values": pixels})[0])

    def texts(self, texts):
        """Unit embeddings ``(n, 512)`` for strings, through the on-disk cache."""
        missing = [t for t in dict.fromkeys(texts) if t not in self._cache]
        for text in missing:
            ids = np.array([self._tokenizer.encode(text).ids[:77]], np.int64)
            self._cache[text] = _unit(self._text.run(None, {"input_ids": ids})[0][0])
        if missing:
            os.makedirs(os.path.dirname(self._cache_path), exist_ok=True)
            with open(self._cache_path + ".part", "w") as f:
                json.dump({k: [round(float(x), 6) for x in v] for k, v in self._cache.items()}, f)
            os.replace(self._cache_path + ".part", self._cache_path)
        return np.stack([self._cache[t] for t in texts]) if texts else np.zeros((0, 512), np.float32)


@functools.cache
def embedder():
    return Embedder()
