"""Embeddings: a local ONNX model (default) or OpenRouter's OpenAI-compatible /embeddings."""
import threading
import time
import httpx
from . import config, llm, settings

_local = None
_lock = threading.Lock()
_http = httpx.Client(timeout=120)               # one connection pool: no TLS handshake per call


def available():
    return config.EMBEDDING_PROVIDER == 'local' or llm.available()


def _embed_local(texts):
    global _local
    with _lock:
        if _local is None:
            from fastembed import TextEmbedding
            _local = TextEmbedding(config.EMBEDDING_MODEL, cache_dir=config.MODEL_CACHE)
        model = _local
    vecs = [v.tolist() for v in model.embed(texts, batch_size=8)]           # small batches keep memory flat
    if any(len(v) != config.EMBEDDING_DIM for v in vecs):
        raise RuntimeError(f'unexpected embedding shape (expected dim {config.EMBEDDING_DIM}, got {len(vecs[0]) if vecs else 0})')
    return vecs


def fit(text):
    """A text cut to what the embedding model reads (EMBEDDING_MAX_TOKENS, counted as the passage cutter counts): nothing sent is longer than the
    model's input, so no model cuts it silently (a local one) or refuses it (some remote ones). Passages already fit; this guards everything else."""
    from .library.chunking import CHARS_PER_TOKEN
    limit = int(config.EMBEDDING_MAX_TOKENS * CHARS_PER_TOKEN)
    return text if len(text) <= limit else text[:limit].rsplit(' ', 1)[0]


def fingerprint():
    """What makes stored vectors comparable: the model and the prefix put before stored text. A different one means every vector is made again."""
    return f'{config.EMBEDDING_MODEL}|{config.EMBEDDING_PASSAGE_PREFIX}'


def embed(texts, retries=3):
    """Stored texts (passages, pages, claims) -> list of vectors, each with the passage prefix the model expects. Raises RuntimeError without an API key."""
    p = config.EMBEDDING_PASSAGE_PREFIX
    return _embed([fit(p + t) for t in texts], retries)


def _embed(texts, retries=3):
    if config.EMBEDDING_PROVIDER == 'local':
        return _embed_local(texts)
    if not available():
        raise RuntimeError('the AI endpoint is not configured (Settings, Alfred and AI)')
    headers = llm.headers()
    last = None
    for attempt in range(retries):
        try:
            r = _http.post(f'{llm.base_url()}/embeddings', headers=headers,
                           json={'model': config.EMBEDDING_MODEL, 'input': texts})
            r.raise_for_status()
            data = sorted(r.json()['data'], key=lambda d: d['index'])
            vecs = [d['embedding'] for d in data]
            if len(vecs) != len(texts) or any(len(v) != config.EMBEDDING_DIM for v in vecs):
                raise RuntimeError(f'unexpected embedding shape (expected dim {config.EMBEDDING_DIM}, got {len(vecs[0]) if vecs else 0})')
            return vecs
        except (httpx.HTTPError, KeyError) as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f'embedding request failed: {last}')


def embed_query(q):
    """One search question -> vector (with the model's query instruction, if it has one)."""
    return _embed([fit(config.EMBEDDING_QUERY_PREFIX + q)])[0]


def vec_literal(v):
    return '[' + ','.join(f'{x:.7f}' for x in v) + ']'
