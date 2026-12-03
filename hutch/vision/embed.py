"""Two independently trained ViT-B/32 image-text towers as ONNX, on the CPU: OpenAI CLIP (WIT data) and OpenCLIP
LAION-2B. Both weights are MIT. A label family answers only when the two agree, which is the abstain signal.

Files are pinned by sha256 and live in ``~/.cache/hutch/models/<model>``; :func:`pull` fetches those with a source.
Measured on a 2-core laptop CPU (int8 vision, two threads): about 1.5-2 s per 9-tile panel per tower at load under 5,
6-7 s at load 8 and above. Text embeddings are cached on disk, so a family's label set costs nothing after its first
page.
"""

import functools
import hashlib
import json
import os
import urllib.request

import numpy as np
from PIL import Image

ROOT = os.path.expanduser("~/.cache/hutch/models")
TOKENIZER = "f7f3b7af117d467b58374797691a6438d3e6b9e9cef800dfd5dced7f697a90cd"
MODELS = {
    "clip-b32": {
        "url": "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/6b7c523703ae26e39be4b03774966f8571c7f523/",
        "vision": "onnx/vision_model_quantized.onnx",
        "text": "onnx/text_model.onnx",
        "files": {
            "onnx/vision_model_quantized.onnx": "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299",
            "onnx/text_model.onnx": "3f6571f5bad13a97c469c1622e1cfc4d9aef78b79fdbfcff804ca357bfada8cc",
            "tokenizer.json": TOKENIZER,
        },
    },
    "openclip-b32-laion2b": {
        "url": "https://github.com/AbuCTF/Hutch/releases/download/models-v1/",
        "vision": "vision_model_quantized.onnx",
        "text": "text_model.onnx",
        "pad": 77,
        "files": {
            "vision_model_quantized.onnx": "aeb0552752348f0cb8f5590712b20688d5c9178859b2de4f7a0e99b855552c54",
            "text_model.onnx": "99f8b8c65e997a5ad2f702a8e7dea11744ec2d993676f1f90e7481c584f3af00",
            "tokenizer.json": TOKENIZER,
        },
    },
}
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], np.float32)


def _path(model, name, root=ROOT):
    return os.path.join(root, model, os.path.basename(name))


def _sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def pull(root=ROOT):
    """Download any missing or mismatched file of every model that has a source; returns the paths. Raises on a
    checksum mismatch."""
    out = []
    for model, spec in MODELS.items():
        if not spec["url"]:
            continue
        os.makedirs(os.path.join(root, model), exist_ok=True)
        for name, sha in spec["files"].items():
            path = _path(model, name, root)
            if not (os.path.isfile(path) and _sha(path) == sha):
                urllib.request.urlretrieve(spec["url"] + name, path + ".part")
                if _sha(path + ".part") != sha:
                    os.remove(path + ".part")
                    raise RuntimeError(f"checksum mismatch for {model}/{name}")
                os.replace(path + ".part", path)
            out.append(path)
    return out


def ready(root=ROOT, models=None):
    return all(os.path.isfile(_path(m, name, root)) for m in models or MODELS for name in MODELS[m]["files"])


def _unit(v):
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


class Embedder:
    """Lazy ONNX sessions for one model's image and text towers, kept warm for the life of the process."""

    def __init__(self, model="clip-b32", root=ROOT, threads=2):
        self.model, self.spec, self.root, self.threads = model, MODELS[model], root, threads
        self._cache_path = os.path.join(root, model, "text-cache-" + os.path.basename(self.spec["text"]) + ".json")

    def _session(self, name):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads, opts.inter_op_num_threads = self.threads, 1
        return ort.InferenceSession(_path(self.model, name, self.root), opts, providers=["CPUExecutionProvider"])

    @functools.cached_property
    def _vision(self):
        return self._session(self.spec["vision"])

    @functools.cached_property
    def _text(self):
        return self._session(self.spec["text"])

    @functools.cached_property
    def _tokenizer(self):
        from tokenizers import Tokenizer
        return Tokenizer.from_file(_path(self.model, "tokenizer.json", self.root))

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
        pad = self.spec.get("pad")
        for text in missing:
            ids = self._tokenizer.encode(text).ids[:77]
            if pad:
                ids = ids + [0] * (pad - len(ids))
            self._cache[text] = _unit(self._text.run(None, {"input_ids": np.array([ids], np.int64)})[0][0])
        if missing:
            os.makedirs(os.path.dirname(self._cache_path), exist_ok=True)
            with open(self._cache_path + ".part", "w") as f:
                json.dump({k: [round(float(x), 6) for x in v] for k, v in self._cache.items()}, f)
            os.replace(self._cache_path + ".part", self._cache_path)
        return np.stack([self._cache[t] for t in texts]) if texts else np.zeros((0, 512), np.float32)


@functools.cache
def embedder(model="clip-b32"):
    return Embedder(model)
