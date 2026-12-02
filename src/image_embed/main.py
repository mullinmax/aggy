"""Image-embedding microservice.

Ollama can't embed images, so the recommender's "score the picture itself"
feature needs a real vision model. This is a tiny FastAPI service that wraps a
CLIP model (via sentence-transformers) and turns an image into an L2-normalized
embedding vector. It keeps the heavy torch/CLIP dependency out of the main API
image — the API just POSTs a base64 image here and stores the vector it gets
back in items.image_embeddings.
"""

import base64
import binascii
import io
import logging
import os
import threading
from typing import Optional

from fastapi import FastAPI, HTTPException
from PIL import Image
from pydantic import BaseModel
from sentence_transformers import SentenceTransformer

logging.basicConfig(level=logging.INFO)

# CLIP ViT-B/32 gives 512-dim image embeddings and is small enough to run on
# CPU. The image is baked into the container at build time (see the dockerfile),
# so startup and the first request don't need network access.
MODEL_NAME = os.getenv("IMAGE_EMBED_MODEL", "clip-ViT-B-32")

logging.info(f"Loading image embedding model '{MODEL_NAME}'...")
model = SentenceTransformer(MODEL_NAME)
logging.info("Image embedding model ready.")

# The backfill embeds several images at once, and FastAPI runs this sync
# endpoint on a worker thread per request. Decoding and downloading in parallel
# is the point of that; running several CLIP forward passes over one shared
# model on the same CPU is not -- they only fight each other for cores. Hold
# inference to one at a time and let the concurrency live on the caller's side.
_encode_lock = threading.Lock()

# Extra models the prediction experiments may ask for by name, to compare
# against the one above. Each is a Hugging Face vision model loaded through
# transformers (CLIP, SigLIP, SigLIP 2 and DINOv2 all work), downloaded on
# first use into IMAGE_EMBED_EXTRA_CACHE, and only one is held in memory at a
# time: the backfill works through one model before starting the next, so
# keeping them all loaded would only cost RAM. Unlisted names are refused, so
# a request cannot make the service download arbitrary weights.
#
# The defaults match the API's EXPERIMENT_IMAGE_EMBEDDING_MODELS, so an
# install whose compose file predates this setting works without changes.
DEFAULT_EXTRA_MODELS = (
    "google/siglip2-base-patch16-224,openai/clip-vit-large-patch14,facebook/dinov2-base"
)
EXTRA_MODELS = {
    name.strip()
    for name in os.getenv("IMAGE_EMBED_EXTRA_MODELS", DEFAULT_EXTRA_MODELS).split(",")
    if name.strip()
}
EXTRA_CACHE = os.getenv("IMAGE_EMBED_EXTRA_CACHE") or None
_extra: dict = {}
# Loading (and the first download) can take minutes, so it has its own lock:
# held under the encode lock it would stall the live model's requests, and
# the live backfill would count every one of those as a failed picture.
_load_lock = threading.Lock()


def _load_extra(name: str):
    """The (model, processor) pair for an extra model, loading it if needed."""
    with _load_lock:
        return _load_extra_locked(name)


def _load_extra_locked(name: str):
    if name not in _extra:
        from transformers import AutoImageProcessor, AutoModel

        _extra.clear()
        logging.info(f"Loading extra image model '{name}'...")
        processor = AutoImageProcessor.from_pretrained(name, cache_dir=EXTRA_CACHE)
        loaded = AutoModel.from_pretrained(name, cache_dir=EXTRA_CACHE).eval()
        _extra[name] = (loaded, processor)
        logging.info(f"Extra image model '{name}' ready.")
    return _extra[name]


def _encode_extra(pair, image: Image.Image) -> list[float]:
    import torch

    loaded, processor = pair
    inputs = processor(images=image, return_tensors="pt")
    with torch.no_grad():
        if hasattr(loaded, "get_image_features"):
            # CLIP-style: the image tower's projection into the shared space
            features = loaded.get_image_features(pixel_values=inputs["pixel_values"])
            if not torch.is_tensor(features):
                features = features.pooler_output
        else:
            # a vision-only model such as DINOv2: its pooled summary token
            out = loaded(pixel_values=inputs["pixel_values"])
            features = (
                out.pooler_output
                if getattr(out, "pooler_output", None) is not None
                else out.last_hidden_state[:, 0]
            )
        features = torch.nn.functional.normalize(features.float(), dim=-1)
    return features[0].tolist()


app = FastAPI(title="aggy image embedding")


class EmbedRequest(BaseModel):
    image_base64: str
    # one of IMAGE_EMBED_EXTRA_MODELS; the default model when left out
    model: Optional[str] = None


class PrepareRequest(BaseModel):
    model: str


class EmbedResponse(BaseModel):
    model: str
    embedding: list[float]


@app.get("/health")
def health():
    return {"status": "ok", "model": MODEL_NAME, "extra_models": sorted(EXTRA_MODELS)}


@app.post("/prepare")
def prepare(request: PrepareRequest):
    """Download (on first use) and load an extra model, and answer once it is
    ready. The API calls this with a long timeout before a batch, so a
    download of a gigabyte or more is never mistaken for a broken picture."""
    if request.model == MODEL_NAME:
        return {"model": MODEL_NAME, "ready": True}
    if request.model not in EXTRA_MODELS:
        raise HTTPException(
            status_code=400, detail=f"model not offered: {request.model}"
        )
    try:
        _load_extra(request.model)
    except Exception as e:
        logging.exception(f"Extra image model '{request.model}' could not be loaded")
        raise HTTPException(status_code=503, detail=f"{request.model} failed: {e}")
    return {"model": request.model, "ready": True}


@app.post("/embed", response_model=EmbedResponse)
def embed(request: EmbedRequest) -> EmbedResponse:
    extra = request.model if request.model and request.model != MODEL_NAME else None
    if extra is not None and extra not in EXTRA_MODELS:
        raise HTTPException(status_code=400, detail=f"model not offered: {extra}")
    try:
        raw = base64.b64decode(request.image_base64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"invalid base64: {e}")
    try:
        image = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"could not decode image: {e}")

    # normalize so cosine similarity is a plain dot product, matching how the
    # text embeddings are consumed downstream
    if extra is not None:
        try:
            pair = _load_extra(extra)
            with _encode_lock:
                vector = _encode_extra(pair, image)
        except Exception as e:
            logging.exception(f"Extra image model '{extra}' failed")
            raise HTTPException(status_code=503, detail=f"{extra} failed: {e}")
        return EmbedResponse(model=extra, embedding=vector)

    with _encode_lock:
        vector = model.encode(image, normalize_embeddings=True)
    return EmbedResponse(model=MODEL_NAME, embedding=vector.tolist())
