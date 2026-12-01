-- Vectors from candidate embedding models, kept apart from the live ones.
--
-- ``items.embeddings`` and ``items.image_embeddings`` hold one vector per
-- model, but the live path reads the first one it finds, so a second model's
-- vector there would quietly change what the recommender sees. Candidates for
-- the prediction experiments live here instead, and only for articles someone
-- has voted on: the experiments replay votes, so nothing else would be read.
--
-- ``kind`` is 'text' (an Ollama model) or 'image' (a model the image service
-- loads on request). A row with no vector records why one could not be made,
-- so the backfill does not ask for the same broken picture every pass.

CREATE TABLE experiment_embeddings (
    item_url_hash TEXT NOT NULL REFERENCES items (url_hash) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('text', 'image')),
    model TEXT NOT NULL,
    vector REAL[],
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (item_url_hash, kind, model)
);
