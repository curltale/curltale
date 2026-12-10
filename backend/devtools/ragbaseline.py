"""The plain-RAG baseline for docseval: the same documents and questions, answered the way most teams build retrieval themselves. Each raw
document is cut into passages, each passage embedded, and an agent gets the 5 passages closest to the question. A second variant reorders the
30 closest with a reranker first. Same embedding model, same passage size and same reranker as Curltale, so the only difference measured is
what Curltale adds on top of them (topic pages, current facts, an answerable verdict).

Runs inside the app image (the models are baked in), with no database and no network:
    docker run --rm --network none -v "$PWD":/w -w /w -e PYTHONPATH=/app curltale-eval-app \\
        python devtools/ragbaseline.py --corpus evals/quillmont --cases evals/quillmont/cases.yaml
then compare with the latest Curltale run of the same case file:
    python3 devtools/ragbaseline.py compare evals/quillmont/cases.yaml

Measured per variant, on what the agent reads (the 5 passages): the expected answer is in it (answer_in_response), a value a newer
document replaced is in it (replaced_value_in_response), the rank of the first passage with the answer (recall@k). Plain RAG has no verdict
on whether the documents answer a question; for the reranked variant, the best threshold on the top reranker score is searched over these very
questions (a favour to the baseline: tuned on the test set), and reported at the rate of wrongly refused questions Curltale has."""
import argparse
import json
import math
import pathlib
import sys
import time

import yaml

HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / 'devtools'))
import docseval as D                                             # noqa: E402  (matching, ranges and the run files are shared)

TOP, POOL = 5, 30


def passages(corpus):
    from studio.library import chunking                          # the same cutting rule as the app (EMBEDDING_MAX_TOKENS)
    out = []
    for f in sorted((corpus / 'docs').glob('*')):
        text = f.read_text()
        if f.suffix in ('.html', '.htm'):                         # plain text, as any RAG pipeline would extract it (tags would only add noise)
            import html, re
            text = re.sub(r'(?is)<(script|style)\b.*?</\1>', ' ', text)
            text = re.sub(r'(?i)<(br|/p|/div|/h[1-6]|/li|/tr)\b[^>]*>', '\n\n', text)
            text = html.unescape(re.sub(r'<[^>]+>', ' ', text))
            text = re.sub(r'[ \t]+', ' ', text)
        for c in chunking.chunk(text):
            out.append({'doc': f.name, 'text': c['text']})
    return out


def models():
    from fastembed import TextEmbedding
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    from fastembed.common.model_description import ModelSource
    from studio import config
    from studio.library import rerank
    emb = TextEmbedding(config.EMBEDDING_MODEL, cache_dir=config.MODEL_CACHE)
    name = config.RERANK_LOCAL_MODEL
    if name in rerank.INT8:
        TextCrossEncoder.add_custom_model(model=name + '-int8', sources=ModelSource(hf=name), model_file=rerank.INT8[name], size_in_gb=0.04)
        name += '-int8'
    return emb, TextCrossEncoder(name, cache_dir=config.MODEL_CACHE), config.EMBEDDING_QUERY_PREFIX


def unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def run(a):
    corpus = HERE / a.corpus
    cases = yaml.safe_load(pathlib.Path(a.cases).read_text())
    if D.UNRELATED.exists():
        seen = {c['q'] for c in cases}
        cases += [c for c in yaml.safe_load(D.UNRELATED.read_text()) if c['q'] not in seen]
    ps = passages(corpus)
    emb, enc, prefix = models()
    pv = [unit(v.tolist()) for v in emb.embed([p['text'] for p in ps], batch_size=8)]
    print(f'{len(ps)} passages from {len({p["doc"] for p in ps})} documents')
    out = {'vector': [], 'vector+rerank': []}
    for i, c in enumerate(cases, 1):
        qv = unit(next(iter(emb.embed([prefix + c['q']]))).tolist())
        sims = sorted(((sum(x * y for x, y in zip(qv, v)), j) for j, v in enumerate(pv)), reverse=True)
        pool = [j for _, j in sims[:POOL]]
        sc = [1 / (1 + math.exp(-max(-60.0, min(60.0, float(s))))) for s in enc.rerank(c['q'], [ps[j]['text'] for j in pool])]
        reranked = [j for _, j in sorted(zip(sc, pool), key=lambda t: -t[0])]
        for name, order, best in (('vector', pool, sims[0][0]), ('vector+rerank', reranked, max(sc))):
            out[name].append(score(c, [ps[j] for j in order], best))
        print(f'  {i}/{len(cases)}', end='\r', file=sys.stderr)
    stem = D.run_name(a.cases)
    D.RUNS.mkdir(parents=True, exist_ok=True)
    path = D.RUNS / f"{stem}-plainrag-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps({'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'cases': a.cases, 'top': TOP, 'pool': POOL, 'passages': len(ps), 'results': out}, indent=1))
    print(f'\nsaved {path.relative_to(HERE)}')


def score(c, ranked, best):
    top = ranked[:TOP]
    said = D.norm(' '.join(p['text'] for p in top))
    exp = c.get('expect') or []
    r = {'q': c['q'], 'kind': c['kind'], 'tags': c.get('tags') or [], 'best': round(best, 4), 'docs': [p['doc'] for p in top],
         'response_tokens': sum(len(p['text']) for p in top) // 4}
    if c['kind'] != 'none':
        r['rank'] = D.found_at([p['text'] for p in ranked], exp)
        r['in_response'] = any(D.norm(e) in said for e in exp)
    if c.get('avoid'):
        r['stale'] = any(D.norm(e) in said for e in c['avoid'])
    return r


# ---------------------------------------------------------------- compare
def rates(rows):
    ans = [r for r in rows if r['kind'] != 'none']
    st = [r for r in rows if r.get('stale') is not None]
    k = lambda n: [sum(1 for r in ans if r.get('rank') and r['rank'] <= n), len(ans)]
    return {'recall@1': k(1), 'recall@5': k(5),
            'answer_in_response': [sum(bool(r.get('in_response')) for r in ans), len(ans)],
            'replaced_value_in_response': [sum(r['stale'] for r in st), len(st)]}


def gaps(rows, refuse_rate):
    """The best a threshold on the top score can do: the highest threshold that wrongly refuses no more than refuse_rate of the answerable
    questions, and the unrelated questions it still lets through."""
    ans = sorted(r['best'] for r in rows if r['kind'] != 'none')
    none = [r for r in rows if r['kind'] == 'none']
    far = [r for r in none if 'near' not in r['tags']]
    near = [r for r in none if 'near' in r['tags']]
    t = ans[int(len(ans) * refuse_rate / 100)] if ans else 0
    wrong = sum(1 for x in ans if x < t)
    return {'threshold': round(t, 4), 'wrongly_unanswerable': [wrong, len(ans)],
            'false_answerable_far': [sum(r['best'] >= t for r in far), len(far)], 'false_answerable_near': [sum(r['best'] >= t for r in near), len(near)]}


def compare(a):
    stem = D.run_name(a.cases)
    cur = json.loads(sorted(f for f in D.RUNS.glob(f'{stem}-*.json') if '-plainrag-' not in f.name)[-1].read_text())
    base = sorted(D.RUNS.glob(f'{stem}-plainrag-*.json'))
    if not base:
        raise SystemExit('no plain-RAG run yet')
    base = json.loads(base[-1].read_text())
    cm = cur['metrics']['counts']
    cols = {'Curltale': {k: cm[k] for k in ('recall@1', 'recall@5', 'answer_in_response', 'replaced_value_in_response')}}
    cols['Curltale'].update({k: cm[k] for k in ('wrongly_unanswerable', 'false_answerable_far', 'false_answerable_near')})
    refuse = D.pct(*cm['wrongly_unanswerable'])
    for name, rows in base['results'].items():
        cols[name] = rates(rows)
        if name == 'vector+rerank':
            g = gaps(rows, refuse)
            cols[name].update({k: g[k] for k in ('wrongly_unanswerable', 'false_answerable_far', 'false_answerable_near')})
            print(f'(vector+rerank: best threshold {g["threshold"]}, tuned on these questions)')
        else:
            n = [r for r in rows if r['kind'] == 'none']
            cols[name].update({'wrongly_unanswerable': [0, len(rows) - len(n)], 'false_answerable_far': [sum('near' not in r['tags'] for r in n)] * 2,
                               'false_answerable_near': [sum('near' in r['tags'] for r in n)] * 2})
    rt = {'Curltale': (cur['metrics']['response_tokens_median'])}
    for name, rows in base['results'].items():
        rt[name] = D.quantile([r['response_tokens'] for r in rows if r['kind'] != 'none'], .5)
    print(f"Curltale run: {cur['time']} label {cur['label']!r}   plain RAG run: {base['time']} ({base['passages']} passages, top {base['top']})\n")
    print(f"{'':30}" + ''.join(f'{n:>26}' for n in cols))
    for k in cols['Curltale']:
        cells = []
        for n in cols:
            c = cols[n].get(k)
            cells.append(f'{D.pct(*c)}% ({c[0]}/{c[1]}) {D.wilson(*c)}' if c and c[1] else '-')
        print(f'{k:30}' + ''.join(f'{x:>26}' for x in cells))
    print(f"{'response_tokens_median':30}" + ''.join(f'{str(rt[n]):>26}' for n in cols))
    if a.verbose:
        cq = {r['q']: r for r in cur['results']}
        for name, rows in base['results'].items():
            print(f'\n{name}: stale or missing where Curltale was right')
            for r in rows:
                c = cq.get(r['q'])
                if c and r['kind'] != 'none' and (r.get('stale') or (c.get('in_response') and not r.get('in_response'))):
                    print(f"   {'STALE ' if r.get('stale') else 'miss  '} {r['q']}   -> {sorted(set(r['docs']))}")
            print(f'{name}: right where Curltale missed')
            for r in rows:
                c = cq.get(r['q'])
                if c and r['kind'] != 'none' and r.get('in_response') and not c.get('in_response'):
                    print(f"   {r['q']}")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == 'compare':
        ap = argparse.ArgumentParser()
        ap.add_argument('cmd')
        ap.add_argument('cases')
        ap.add_argument('-v', '--verbose', action='store_true')
        compare(ap.parse_args())
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--corpus', required=True)
    ap.add_argument('--cases', required=True)
    run(ap.parse_args())


if __name__ == '__main__':
    main()
