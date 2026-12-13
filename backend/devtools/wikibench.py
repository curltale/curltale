"""How well are source pages written, checked and corrected?   python -m devtools.wikibench <collection> <out.json> [runs]
Run it inside the app container of a throw-away instance: for every document of the collection it writes the source page again
(write, check, correct, check... exactly as an upload does, without updating topics), and records per document: the outcome, the rounds, the
tokens and cost per model role, and how much content each correction lost. Every page version it writes is kept in that instance. Calls the
writer and verifier models, so it costs money: run it on a small collection first.

Content lost by a correction: the sentences of the page before the correction that the checker did not flag and that are no longer on the
page after it (rewording in place still counts as kept). A correction should only change what was flagged."""
import json
import re
import sys
import time
from studio import activity
from studio.db import conn
from studio.library import wiki

CALLS = []


def _log(kind, name=None, ms=None, ok=True, tokens_in=None, tokens_out=None, cost=None, **detail):
    if kind == 'llm':
        CALLS.append({'role': detail.get('role'), 'in': tokens_in or 0, 'out': tokens_out or 0, 'cost': cost or 0.0, 'ok': ok})


activity.log = _log                                                         # count every model call of the run, whatever the activity context


def _norm(s):
    return re.sub(r'[^\w%.,:/-]+', ' ', s).lower().strip()


def _sentences(md):
    out = []
    for line in md.splitlines():
        line = re.sub(r'^\s*(#{1,6}|[-*+]|\d+\.)\s+', '', line).strip()
        for s in re.split(r'(?<=[.!?。！？])\s*(?=[A-Z*`(\[]|[^\x00-\x7f])', line):
            if len(_norm(s)) >= 25:
                out.append(s)
    return out


def lost_sentences(old, new, findings):
    """The unflagged sentences of `old` that are not in `new` -> (lost, of)."""
    flagged = [_norm(p) for f in findings for p in re.split(r'\s*(?:\.\.\.|…)\s*', f.get('wiki_text') or '') if len(_norm(p)) >= 12]
    new_n, new_w = _norm(new), [set(_norm(s).split()) for s in _sentences(new)]
    kept = lost = 0
    for s in _sentences(old):
        n = _norm(s)
        if any(f in n or n in f for f in flagged):
            continue
        w = set(n.split())
        if n in new_n or max((len(w & x) / len(w) for x in new_w), default=0) >= 0.7:
            kept += 1
        else:
            lost += 1
    return lost, kept + lost


def bench(slug):
    with conn() as c:
        cid = c.execute('SELECT id FROM library.collection WHERE slug=%s', (slug,)).fetchone()['id']
        srcs = c.execute("SELECT s.id, s.name, s.title, t.text FROM library.source s JOIN library.source_text t ON t.source_id=s.id AND t.collection_id=s.collection_id "
                         "WHERE s.collection_id=%s AND s.status='ready' ORDER BY s.name", (cid,)).fetchall()
    rows = []
    for src in srcs:
        sid = src['id']
        with conn() as c:
            parts = c.execute('SELECT idx, char_start, char_end FROM library.source_chunk WHERE source_id=%s AND collection_id=%s ORDER BY idx', (sid, cid)).fetchall()
            start = c.execute('SELECT coalesce(max(version),0) AS v FROM library.wiki_version WHERE source_id=%s', (sid,)).fetchone()['v']
        CALLS.clear()
        t0 = time.time()
        try:
            status, err = wiki.run(cid, sid, src['text'], src['title'] or src['name'].rsplit('.', 1)[0], parts), None
        except Exception as e:                                              # noqa: BLE001  (one document failing is a result, not the end of the run)
            status, err = 'error', f'{type(e).__name__}: {str(e)[:200]}'
        with conn() as c:
            vers = c.execute('SELECT version, origin, markdown FROM library.wiki_version WHERE source_id=%s AND version>%s ORDER BY version', (sid, start)).fetchall()
            checks = c.execute('SELECT version, round, verdict, issues FROM library.wiki_check WHERE source_id=%s AND version>%s ORDER BY id', (sid, start)).fetchall()
        last_check = {}
        for ch in checks:
            last_check[ch['version']] = ch
        corrections = []
        for prev, cur in zip(vers, vers[1:]):
            if cur['origin'] != 'amended':
                continue
            lost, of = lost_sentences(prev['markdown'], cur['markdown'], (last_check.get(prev['version']) or {}).get('issues') or [])
            corrections.append({'lost': lost, 'of': of, 'chars_before': len(prev['markdown']), 'chars_after': len(cur['markdown'])})
        roles = {}
        for k in CALLS:
            r = roles.setdefault(k['role'] or '?', {'calls': 0, 'in': 0, 'out': 0, 'cost': 0.0})
            r['calls'] += 1; r['in'] += k['in']; r['out'] += k['out']; r['cost'] += k['cost']
        rows.append({'name': src['name'], 'source_chars': len(src['text']), 'status': status, 'error': err, 'seconds': round(time.time() - t0, 1),
                     'versions': len(vers), 'checks': [c['verdict'] for c in checks],
                     'findings': [len(c['issues'] or []) for c in checks], 'finding_types': [i.get('type') for c in checks for i in (c['issues'] or [])],
                     'corrections': corrections, 'written_chars': len(vers[0]['markdown']) if vers else 0, 'final_chars': len(vers[-1]['markdown']) if vers else 0,
                     'roles': roles, 'cost': round(sum(k['cost'] for k in CALLS), 5)})
        r = rows[-1]
        print(f"{r['name'][:40]:40} {r['status']:13} v={r['versions']} checks={'/'.join(r['checks'])} lost={sum(x['lost'] for x in corrections)} cost={r['cost']:.4f} {r['seconds']}s", flush=True)
    return rows


def summary(rows):
    corr = [c for r in rows for c in r['corrections']]
    return {'documents': len(rows), 'approved': sum(r['status'] == 'approved' for r in rows), 'needs_review': sum(r['status'] == 'needs_review' for r in rows),
            'errors': sum(r['status'] == 'error' for r in rows), 'corrections': len(corr), 'corrections_losing_3plus': sum(c['lost'] >= 3 for c in corr),
            'sentences_lost': sum(c['lost'] for c in corr), 'checks': sum(len(r['checks']) for r in rows),
            'writer_out_tokens': sum(r['roles'].get('writer', {}).get('out', 0) for r in rows), 'cost': round(sum(r['cost'] for r in rows), 4),
            'seconds': round(sum(r['seconds'] for r in rows))}


def main():
    slug, out = sys.argv[1], sys.argv[2]
    runs = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    res = []
    for n in range(runs):
        rows = bench(slug)
        res.append({'run': n + 1, 'summary': summary(rows), 'documents': rows})
        print(json.dumps(res[-1]['summary']), flush=True)
    with open(out, 'w') as f:
        json.dump(res, f, indent=1)


if __name__ == '__main__':
    main()
