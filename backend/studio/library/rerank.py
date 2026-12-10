"""Reranking of Library search candidates: the order of the results, and whether the documents cover the question at all (answerable).

Built in and on by default: a small cross-encoder that runs in the app (RERANK_LOCAL_MODEL, baked into the image like the embedding model).
A Cohere-style /rerank endpoint (RERANK_URL) replaces it when set. Scores are kept, on a 0-1 scale (the built-in model's logit through a sigmoid;
an endpoint's relevance score as it comes), because they decide whether the documents answer a question at all."""
import math
import threading
import httpx
from .. import config, settings

_local = {}
_lock = threading.Lock()

# the built-in model runs from its int8 file, in the same repository (measured: the same ranking as fp32 in about half the time).
# The Dockerfile bakes it under the same name.
INT8 = {'jinaai/jina-reranker-v1-turbo-en': 'onnx/model_int8.onnx'}


def mode():
    """'remote' (an endpoint is set), 'local' (the built-in model) or None."""
    if settings.get('RERANK_URL'):
        return 'remote'
    return 'local' if settings.get('RERANK_LOCAL') and config.RERANK_LOCAL_MODEL else None


def available():
    return mode() is not None


def model_name():
    m = mode()
    local = config.RERANK_LOCAL_MODEL + (' (int8)' if config.RERANK_LOCAL_MODEL in INT8 else '')
    return (settings.get('RERANK_MODEL') or 'endpoint') if m == 'remote' else local if m == 'local' else None


def _encoder():
    with _lock:
        if 'enc' not in _local:
            from fastembed.rerank.cross_encoder import TextCrossEncoder
            name = config.RERANK_LOCAL_MODEL
            if name in INT8:
                from fastembed.common.model_description import ModelSource
                hf, name = name, name + '-int8'
                try:
                    TextCrossEncoder.add_custom_model(model=name, sources=ModelSource(hf=hf), model_file=INT8[hf], size_in_gb=0.04)
                except ValueError:                                         # registered already in this process
                    pass
            _local['enc'] = TextCrossEncoder(name, cache_dir=config.MODEL_CACHE)
        return _local['enc']


def _sigmoid(x):
    return 1 / (1 + math.exp(-max(-60.0, min(60.0, x))))


def scores(query, docs):
    """-> one relevance score (0-1) per doc, or None when no reranker is available or it fails (the caller keeps its own order)."""
    if not docs or not available():
        return None
    try:
        if mode() == 'local':
            return [_sigmoid(float(s)) for s in _encoder().rerank(query, docs)]
        key = settings.get('RERANK_API_KEY')
        r = httpx.post(settings.get('RERANK_URL'), timeout=20, headers={**({'Authorization': f'Bearer {key}'} if key else {}), 'Content-Type': 'application/json'},
                       json={'model': settings.get('RERANK_MODEL') or None, 'query': query, 'documents': docs, 'top_n': len(docs)})
        r.raise_for_status()
        res = r.json().get('results') or r.json().get('data') or []
        out = [None] * len(docs)
        for x in res:
            out[x['index']] = float(x.get('relevance_score', x.get('score', 0)))
        return out if all(s is not None for s in out) else None
    except Exception:
        return None


def rerank(query, docs, top_n=None):
    """-> indexes of docs, best first, or None (the caller keeps its own order)."""
    if len(docs) < 2:
        return None
    s = scores(query, docs)
    if not s:
        return None
    order = sorted(range(len(docs)), key=lambda i: -s[i])
    return order[:top_n] if top_n else order
