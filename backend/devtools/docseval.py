"""Document retrieval evaluation (decision record 0000): does library_context find the page that answers a question, and does it say so
honestly when no page does? Runs from any machine against a running instance, through MCP, as an agent would. Needs Python 3 and PyYAML only.

  build   load a corpus into its own collection and make a read-only token for it (an administrator; the instance needs its AI model):
            EVAL_ADMIN_USER=admin EVAL_ADMIN_PASSWORD=... python3 devtools/docseval.py build --base http://localhost:8000 --corpus evals/quillmont
  run     ask every question of a case file and report (no chat model is called: search, reranking and `answerable` only):
            python3 devtools/docseval.py run --base http://localhost:8000 --token-file evals/runs/quillmont.token \\
                --collection eval-quillmont --cases evals/quillmont/cases.yaml --label baseline

Each run is saved in evals/runs/ and compared with the previous run of the same case file. The numbers that decide (decision 4 of 0000):
recall@5 of answerable questions, false answerable (a question the documents do not answer, marked answerable), wrongly unanswerable,
tokens returned and time per question. A case is found at rank r when the r-th topic returned contains one of its phrases; the phrases are
matched against the full published page (library_topic), so the shape of library_context's output does not change the result."""
import argparse
import json
import os
import pathlib
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from http.cookiejar import CookieJar

import yaml

HERE = pathlib.Path(__file__).resolve().parents[1]
RUNS = HERE / 'evals' / 'runs'


# ---------------------------------------------------------------- HTTP
class Http:
    def __init__(self, base, pause=0.0):
        self.base, self.pause = base.rstrip('/'), pause
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def call(self, method, path, body=None, raw=None, ctype='application/json', headers=None, timeout=300):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {'User-Agent': 'curltale-docseval/1', **({'Content-Type': ctype} if data is not None else {}), **(headers or {})}
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        for attempt in range(5):
            try:
                with self.op.open(req, timeout=timeout) as r:
                    t = r.read()
                    if self.pause:
                        time.sleep(self.pause)
                    return r.headers, t
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 4:                     # rate limited: wait and try again
                    time.sleep(2 * (attempt + 1))
                    continue
                raise SystemExit(f'HTTP {e.code} {method} {path}: {e.read()[:300]!r}')

    def json(self, method, path, body=None, **kw):
        _, t = self.call(method, path, body, **kw)
        return json.loads(t) if t else None


class Mcp:
    def __init__(self, http, token):
        self.http, self.h, self.n = http, {'Authorization': f'Bearer {token}', 'Accept': 'application/json, text/event-stream'}, 0
        self.rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'docseval', 'version': '1'}})

    def rpc(self, method, params):
        self.n += 1
        hdr, t = self.http.call('POST', '/mcp', {'jsonrpc': '2.0', 'id': self.n, 'method': method, 'params': params}, headers=self.h)
        t = t.decode()
        for line in t.split('\n'):                                    # a JSON answer, or server-sent events
            if line.startswith('data:'):
                return json.loads(line[5:])
        return json.loads(t)

    def tool(self, name, args):
        r = self.rpc('tools/call', {'name': name, 'arguments': args})
        if 'error' in r:
            raise SystemExit(f"MCP error from {name}: {r['error']}")
        text = r['result']['content'][0]['text']
        try:
            return json.loads(text)
        except ValueError:
            return {'error': text}


# ---------------------------------------------------------------- matching
def norm(text):
    text = (text or '').replace(' ', ' ').replace(' ', ' ').replace('–', '-').replace('‑', '-')
    text = re.sub(r'[*_`]', '', text)
    return re.sub(r'\s+', ' ', text).strip().casefold()


def found_at(pages, phrases):
    """1-based rank of the first page holding one of the phrases, or None."""
    want = [norm(p) for p in phrases]
    for i, page in enumerate(pages):
        n = norm(page)
        if any(w and w in n for w in want):
            return i + 1
    return None


def pct(n, d):
    return round(100 * n / d, 1) if d else None


def quantile(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


# ---------------------------------------------------------------- build
def build(a):
    corpus = (HERE / a.corpus).resolve() if not pathlib.Path(a.corpus).is_absolute() else pathlib.Path(a.corpus)
    name = corpus.name
    http = Http(a.base, a.pause)
    user, pw = os.environ.get('EVAL_ADMIN_USER', 'admin'), os.environ.get('EVAL_ADMIN_PASSWORD')
    if not pw:
        raise SystemExit('set EVAL_ADMIN_PASSWORD (and EVAL_ADMIN_USER if not admin)')
    http.json('POST', '/api/login', {'username': user, 'password': pw})
    slug = a.collection or f'eval-{name}'
    cols = http.json('GET', '/api/library/collections')['collections']
    col = next((c for c in cols if c['slug'] == slug), None)
    if not col:
        col = http.json('POST', '/api/library/collections', {'name': f'eval-{name}', 'usage': 'internal', 'manager': user,
                                                             'description': f'Evaluation corpus {name} (devtools/docseval.py). Not for agents in production.'})
        print('collection created:', col['slug'])
        if col['slug'] != slug:
            raise SystemExit(f"the collection was created as {col['slug']}, not {slug}: pass --collection {col['slug']}")
    http.json('POST', f'/api/library/collections/{slug}/self-grant', {'level': 'manage'})
    have = {s['name'] for s in sources(http, slug)}
    types = {'.md': 'text/markdown', '.html': 'text/html', '.txt': 'text/plain', '.pdf': 'application/pdf'}
    for f in sorted((corpus / 'docs').glob('*')):
        if f.name in have:
            continue
        bd = uuid.uuid4().hex
        body = (f'--{bd}\r\nContent-Disposition: form-data; name="file"; filename="{f.name}"\r\nContent-Type: {types.get(f.suffix, "application/octet-stream")}\r\n\r\n').encode() \
            + f.read_bytes() + f'\r\n--{bd}--\r\n'.encode()
        http.call('POST', f'/api/library/collections/{slug}/sources', raw=body, ctype=f'multipart/form-data; boundary={bd}')
        print('uploaded', f.name)
    print('waiting for the documents to be processed (sources, then topics)...')
    for _ in range(int(a.wait / 10)):
        rows = sources(http, slug)
        busy = [s['name'] for s in rows if not (s['status'] in ('ready', 'failed') and (s.get('job') or {}).get('status') in ('done', 'failed', None))]
        if not busy:
            break
        print(f'  {len(rows) - len(busy)}/{len(rows)} done', end='\r')
        time.sleep(10)
    rows = sources(http, slug)
    print('\n' + '\n'.join(f"  {s['name']:40} {s['status']:8} wiki {s.get('wiki_status')}" for s in rows))
    tok_file = RUNS / f'{name}.token'
    if not tok_file.exists():
        tname = f'docseval-{name}'
        tok = http.json('POST', '/api/admin/tokens', {'name': tname, 'entitlements': {'data': False}})['token']
        tid = next(t['id'] for t in http.json('GET', '/api/admin/tokens') if t['name'] == tname)
        http.json('PUT', f'/api/library/collections/{slug}/grants', {'token_id': tid, 'level': 'read'})
        RUNS.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(tok)
        tok_file.chmod(0o600)
        print('token written to', tok_file)
    print(f'run: python3 devtools/docseval.py run --base {a.base} --token-file {tok_file.relative_to(HERE)} --collection {slug} --cases {pathlib.Path(a.corpus) / "cases.yaml"}')


def sources(http, slug):
    d = http.json('GET', f'/api/library/collections/{slug}/sources')
    return d['sources'] if isinstance(d, dict) else d


# ---------------------------------------------------------------- run
def run(a):
    cases_path = pathlib.Path(a.cases)
    cases = yaml.safe_load(cases_path.read_text())
    token = pathlib.Path(a.token_file).read_text().strip() if a.token_file else os.environ['EVAL_TOKEN']
    mcp = Mcp(Http(a.base, a.pause), token)
    pages = {}

    def page(slug):
        if slug not in pages:
            t = mcp.tool('library_topic', {'topic': slug, 'collection': a.collection})
            pages[slug] = t.get('markdown') or ''
        return pages[slug]

    out = []
    for i, c in enumerate(cases, 1):
        q = c['q']
        t0 = time.perf_counter()
        default = mcp.tool('library_context', {'query': q, 'collection': a.collection})          # what an agent gets by default
        ms = (time.perf_counter() - t0) * 1000
        if 'error' in default:
            raise SystemExit(f'library_context failed: {default["error"]}')
        wide = mcp.tool('library_context', {'query': q, 'collection': a.collection, 'top_n': a.k})  # the ranking, k deep
        slugs = [t['topic'] for b in wide.get('results', []) for t in b.get('topics', [])]
        rank = found_at([page(s) for s in slugs], c.get('expect') or []) if c['kind'] != 'none' else None
        out.append({'q': q, 'kind': c['kind'], 'tags': c.get('tags') or [], 'expect': c.get('expect') or [], 'rank': rank, 'answerable': bool(default.get('answerable')),
                    'confidence': default.get('confidence'), 'tokens': (default.get('meta') or {}).get('total_tokens'), 'ms': round(ms), 'topics': slugs[:5]})
        print(f'  {i}/{len(cases)}', end='\r')
    m = metrics(out)
    rec = {'label': a.label, 'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'base': a.base, 'collection': a.collection, 'cases': str(cases_path),
           'commit': commit(), 'k': a.k, 'metrics': m, 'results': out}
    RUNS.mkdir(parents=True, exist_ok=True)
    stem = cases_path.parent.name
    prev = sorted(RUNS.glob(f'{stem}-*.json'))
    path = RUNS / f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(rec, indent=1))
    report(rec, json.loads(prev[-1].read_text()) if prev else None, a.verbose)
    print(f'\nsaved {path.relative_to(HERE)}')
    fail = check_targets(m, a)
    sys.exit(1 if fail and a.strict else 0)


def metrics(out):
    ans = [r for r in out if r['kind'] in ('answer', 'rule_data')]
    none = [r for r in out if r['kind'] == 'none']
    m = {'questions': len(out), 'answerable_questions': len(ans), 'unanswerable_questions': len(none)}
    for k in (1, 5, 10):
        m[f'recall@{k}'] = pct(sum(1 for r in ans if r['rank'] and r['rank'] <= k), len(ans))
    m['mrr'] = round(sum(1 / r['rank'] for r in ans if r['rank']) / len(ans), 3) if ans else None
    m['false_answerable'] = pct(sum(r['answerable'] for r in none), len(none))
    near = [r for r in none if 'near' in r['tags']]
    far = [r for r in none if 'near' not in r['tags']]
    m['false_answerable_near'] = pct(sum(r['answerable'] for r in near), len(near))
    m['false_answerable_far'] = pct(sum(r['answerable'] for r in far), len(far))
    m['wrongly_unanswerable'] = pct(sum(not r['answerable'] for r in ans), len(ans))
    toks = [r['tokens'] for r in out if r['tokens'] is not None]
    m['tokens_median'], m['tokens_p95'] = quantile(toks, .5), quantile(toks, .95)
    ms = [r['ms'] for r in out]
    m['ms_median'], m['ms_p95'] = quantile(ms, .5), quantile(ms, .95)
    tags = sorted({t for r in ans for t in r['tags']})
    m['recall@5_by_tag'] = {t: [pct(sum(1 for r in ans if t in r['tags'] and r['rank'] and r['rank'] <= 5), n), n]
                            for t in tags if (n := sum(1 for r in ans if t in r['tags']))}
    m['recall@5_by_kind'] = {k: pct(sum(1 for r in ans if r['kind'] == k and r['rank'] and r['rank'] <= 5), n)
                             for k in ('answer', 'rule_data') if (n := sum(1 for r in ans if r['kind'] == k))}
    return m


TARGETS = {'recall@5': ('>=', 95.0), 'false_answerable': ('<=', 2.0), 'wrongly_unanswerable': ('<=', 5.0)}


def check_targets(m, a):
    fail = []
    for k, (op, v) in TARGETS.items():
        x = m.get(k)
        if x is None:
            continue
        if (op == '>=' and x < v) or (op == '<=' and x > v):
            fail.append(f'{k} {x} (target {op} {v})')
    print('targets:', 'all met' if not fail else 'not met: ' + '; '.join(fail))
    return fail


def report(rec, prev, verbose):
    m, pm = rec['metrics'], (prev or {}).get('metrics', {})

    def line(k, unit=''):
        x, p = m.get(k), pm.get(k)
        d = f'   ({"+" if x - p >= 0 else ""}{round(x - p, 1)} since {prev["label"] or prev["time"]})' if isinstance(x, (int, float)) and isinstance(p, (int, float)) else ''
        print(f'  {k:26} {x}{unit}{d}')
    print(f"\n{rec['cases']}  ({m['answerable_questions']} answerable, {m['unanswerable_questions']} not)  label: {rec['label']}  commit: {rec['commit']}")
    for k in ('recall@1', 'recall@5', 'recall@10'):
        line(k, '%')
    line('mrr')
    for k in ('false_answerable', 'false_answerable_near', 'false_answerable_far', 'wrongly_unanswerable'):
        line(k, '%')
    for k in ('tokens_median', 'tokens_p95', 'ms_median', 'ms_p95'):
        line(k)
    print('  recall@5 by tag:', ', '.join(f'{t} {v[0]}% ({v[1]})' for t, v in m['recall@5_by_tag'].items()))
    print('  recall@5 by kind:', ', '.join(f'{t} {v}%' for t, v in m['recall@5_by_kind'].items()))
    misses = [r for r in rec['results'] if r['kind'] != 'none' and not (r['rank'] and r['rank'] <= 5)]
    falses = [r for r in rec['results'] if r['kind'] == 'none' and r['answerable']]
    print(f'\n  not in the first 5 ({len(misses)}):')
    for r in misses:
        print(f"    rank {r['rank'] or '-':>2}  {r['q']}" + (f"\n             wanted {r['expect']}  got {r['topics'][:3]}" if verbose else ''))
    print(f'  marked answerable but not answered by the documents ({len(falses)}):' + ('' if verbose else ' (-v lists them)'))
    if verbose:
        for r in falses:
            print(f"    {r['q']}  -> {r['topics'][:2]}")
    if prev:
        before = {r['q']: r for r in prev['results']}
        changed = [(r, before[r['q']]) for r in rec['results'] if r['q'] in before and r['kind'] != 'none'
                   and bool(r['rank'] and r['rank'] <= 5) != bool(before[r['q']]['rank'] and before[r['q']]['rank'] <= 5)]
        if changed:
            print('  changed since the previous run:')
            for r, b in changed:
                print(f"    {'found' if r['rank'] and r['rank'] <= 5 else 'LOST '}  {r['q']}  (rank {b['rank']} -> {r['rank']})")


def commit():
    try:
        return subprocess.run(['git', '-C', str(HERE), 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True, timeout=5).stdout.strip() or None
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('build')
    b.add_argument('--base', required=True)
    b.add_argument('--corpus', required=True, help='a folder with docs/ and cases.yaml, e.g. evals/quillmont')
    b.add_argument('--collection', help='collection slug (default eval-<corpus folder>)')
    b.add_argument('--wait', type=int, default=3600, help='seconds to wait for processing')
    b.add_argument('--pause', type=float, default=0.4, help='seconds between requests (instances rate limit one address)')
    r = sub.add_parser('run')
    r.add_argument('--base', required=True)
    r.add_argument('--collection', required=True)
    r.add_argument('--cases', required=True)
    r.add_argument('--token-file', help='or EVAL_TOKEN')
    r.add_argument('--label', default='')
    r.add_argument('--k', type=int, default=10)
    r.add_argument('--pause', type=float, default=0.0)
    r.add_argument('--strict', action='store_true', help='exit 1 when a target is not met')
    r.add_argument('-v', '--verbose', action='store_true')
    a = ap.parse_args()
    build(a) if a.cmd == 'build' else run(a)


if __name__ == '__main__':
    main()
