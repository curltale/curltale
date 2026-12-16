"""Do documents end up on the right topics?   python -m devtools.topicbench run|score|overlaps ...
  python -m devtools.topicbench run <corpus dir> <out.json>       add the documents one by one to a new collection, then score it against truth.yaml
  python -m devtools.topicbench score <corpus dir> <collection> [out.json]   score an existing collection again
  python -m devtools.topicbench overlaps <collection> [pairs]     a real collection, without a truth file: the topic pairs whose facts are most alike
Run it inside the app container of a throw-away instance. Each document counts as its own verified source page, with the date its first lines
state, so only the topic stage is measured (analyzer, duplicate guard, topic writer): its AI calls cost money. Every collection is kept.

The score needs no judge: truth.yaml gives patterns that recognise each planted fact on a page.
  same_subject        facts of two documents about one subject: 'joined' on one topic, 'held' for a person, 'split' over two topics, or 'lost'
  different_subjects  'separate', or 'merged' on one topic
  facts               'clean' when no published page states a replaced value as current, 'held' when the change waits for a person, 'stale' otherwise
                      ('unsettled' facts, same date: 'held' is right, 'silent' means one value was chosen or both are stated)
  must_stay           values for other cases: 'kept' or 'gone'"""
import datetime
import hashlib
import json
import pathlib
import re
import sys
import time
import yaml
from studio import activity, embeddings
from studio.db import J, conn
from studio.library import chunking, index, topics, vocab, wiki, words

CALLS = []


def _log(kind, name=None, ms=None, ok=True, tokens_in=None, tokens_out=None, cost=None, **detail):
    if kind == 'llm':
        CALLS.append({'role': detail.get('role') or '?', 'in': tokens_in or 0, 'out': tokens_out or 0, 'cost': cost or 0.0, 'ok': ok})


DATE = re.compile(r'\b(\d{1,2}) (January|February|March|April|May|June|July|August|September|October|November|December) (\d{4})\b')
HISTORY = re.compile(r'\b(previous(ly)?|formerly|until|before \d|used to|replaced|(old|older|earlier|former) (price|value|limit|version|edition|rule|terms?|threshold|window)|(was|were) \d|\d{4} (version|edition)|no longer|up from|instead of|superseded|(raised|increased|changed|extended) from)\b', re.I)


def stated_date(text):
    d, m, y = DATE.search(text).groups()
    return datetime.datetime.strptime(f'{d} {m} {y}', '%d %B %Y').date()


def new_collection(name):
    slug = topics.slugify(name)[:60]
    with conn() as c:
        cid = c.execute("INSERT INTO library.collection (slug,name,description,usage,allow_ai,agents_may_read,created_by,language,indexed_language,chunked_as) VALUES (%s,%s,'topic benchmark','internal',true,true,'bench',NULL,%s,%s) RETURNING id",
                        (slug, name, words.default_language(), chunking.rule())).fetchone()['id']
    vocab.seed(cid)
    return cid, slug


def add(cid, name, text):
    """One document as an approved source page, dated as it says."""
    title = re.match(r'#\s+(.+)', text).group(1).strip()
    with conn() as c:
        sid = c.execute("INSERT INTO library.source (collection_id,name,kind,mime,size,sha256,storage_key,created_by,title,status,wiki_status,doc_date) VALUES (%s,%s,'file','text/markdown',%s,%s,'bench','bench',%s,'ready','approved',%s) RETURNING id",
                        (cid, name, len(text), hashlib.sha256(text.encode()).hexdigest(), title, stated_date(text))).fetchone()['id']
        c.execute("INSERT INTO library.source_text (source_id,collection_id,title,text,extractor) VALUES (%s,%s,%s,%s,'md')", (sid, cid, title, text))
    ver = wiki.save_version(cid, sid, text, 'written')
    with conn() as c:
        c.execute('UPDATE library.source SET stats=%s WHERE id=%s', (J({'date_read': str(ver)}), sid))
    return sid, title


# ---------------------------------------------------------------- scoring
def state_of(cid):
    """-> (published pages, open held changes): [{slug, title, md}], [{slug, kind, description, duplicate_of, md}]"""
    with conn() as c:
        pages = c.execute("SELECT t.slug, t.title, (SELECT v.markdown FROM library.topic_version v WHERE v.topic_id=t.id AND v.status='published' ORDER BY v.version DESC LIMIT 1) AS md "
                          "FROM library.topic t WHERE t.collection_id=%s AND t.status='active' ORDER BY t.title", (cid,)).fetchall()
        held = c.execute("SELECT t.slug, t.title, k.kind, k.description, d.slug AS duplicate_of, v.markdown AS md FROM library.topic_conflict k JOIN library.topic t ON t.id=k.topic_id "
                         "JOIN library.topic_version v ON v.topic_id=k.topic_id AND v.version=k.version LEFT JOIN library.topic d ON d.id=k.duplicate_of "
                         "WHERE k.collection_id=%s AND k.status='open' ORDER BY k.id", (cid,)).fetchall()
    return [p for p in pages if p['md']], held


def plain(md):
    return re.sub(r'[*_]|`\[source:[^\]]*\]`|\[source:[^\]]*\]', '', md).replace(' ', ' ').replace(' ', ' ')


def statements(md):
    """The sentences of a page, each with the headings and table head it stands under (for `near`)."""
    out, heads, table = [], {}, ''
    for line in plain(md).splitlines():
        h = re.match(r'(#+)\s+(.*)', line)
        if h:
            heads = {**{k: v for k, v in heads.items() if k < len(h[1])}, len(h[1]): h[2]}
            table = ''
            continue
        if line.startswith('|'):
            table = table or line
            out.append((line, ' '.join(heads.values()) + ' ' + table))
            continue
        table = ''
        out += [(s, ' '.join(heads.values())) for s in re.split(r'(?<=[.!?])\s+', line) if s.strip()]
    return out


def has(pattern, text):
    return re.search(r'(?<![\w.,])(?:' + pattern + r')(?!\w)', text, re.I) is not None


def counts(patterns, text):
    return sum(has(p, plain(text)) for p in patterns)


def homes(patterns, pages):
    """The pages that hold most of these facts (at least half of them, rounded up)."""
    n = {p['slug']: counts(patterns, p['md']) for p in pages}
    best = max(n.values(), default=0)
    return {k for k, v in n.items() if v == best} if best >= (len(patterns) + 1) // 2 else set()


def stated_as_current(value, near, pages, current=None, past=None):
    """[(page, sentence)] where a published page states this value for this fact without saying it belongs to the past (in words, or by giving
    the `current` value in the same breath)."""
    return [(p['slug'], s.strip()) for p in pages for s, ctx in statements(p['md'])
            if has(value, s) and re.search(near, s + ' ' + ctx, re.I) and not HISTORY.search(s) and not (current and has(current, s)) and not (past and has(past, s))]


def score(truth, pages, held):
    out, why = {}, {}
    for t in truth['same_subject']:
        a, b = homes(t['first'], pages), homes(t['then'], pages)
        waiting = [k['slug'] for k in held if counts(t['then'], k['md']) >= (len(t['then']) + 1) // 2]
        out[t['id']] = 'joined' if a & b else 'held' if waiting else 'split' if a and b else 'lost'
        why[t['id']] = f"{sorted(a)} / {sorted(b)}" + (f' waiting {waiting}' if waiting else '')
    for t in truth['different_subjects']:
        a, b = homes(t['a'], pages), homes(t['b'], pages)
        out[t['id']] = 'merged' if a and a == b else 'separate'
        why[t['id']] = f'{sorted(a)} / {sorted(b)}'
    for t in truth['facts']:
        old = [x for v in t['old'] for x in stated_as_current(v, t['near'], pages, t['now'], truth.get('past'))]
        now = stated_as_current(t['now'], t['near'], pages)
        waiting = [k for k in held if k['kind'] == 'contradiction' and any(has(v, plain(k['description'] + ' ' + k['md'])) for v in t['old']) and has(t['now'], plain(k['description'] + ' ' + k['md']))]
        # every page that still states the old value must be one a person was asked about
        asked = {k['slug'] for k in waiting} | {s for k in waiting for s in re.findall(r'[a-z0-9]+(?:-[a-z0-9]+)+', k['description'])}
        if t['settled']:
            out[t['id']] = ('clean' if now else 'lost') if not old else 'held' if {s for s, _ in old} <= asked else 'stale'
        else:
            out[t['id']] = 'held' if waiting else 'silent'
        why[t['id']] = {'old': old, 'now': [s for s, _ in now]}
    for t in truth['must_stay']:
        got = stated_as_current(t['value'], t['near'], pages)
        out[t['id']] = 'kept' if got else 'gone'
    return out, why


WRONG = {'split', 'lost', 'merged', 'stale', 'silent', 'gone'}


def report(truth, cid):
    pages, held = state_of(cid)
    out, why = score(truth, pages, held)
    print(f'{len(pages)} topics: ' + ' · '.join(p['title'] for p in pages))
    for k in held:
        print(f"  held {k['kind']}: {k['title']}" + (f" = {k['duplicate_of']}?" if k['duplicate_of'] else '') + f" :: {k['description'][:230]}")
    for k, v in out.items():
        print(f"  {'!!' if v in WRONG else 'ok'} {k:24} {v:9}" + (f' {why[k]}' if v in WRONG and k in why else ''))
    return {'topics': [p['title'] for p in pages], 'held': [{x: k[x] for x in ('title', 'kind', 'duplicate_of', 'description')} for k in held], 'outcome': out, 'why': why,
            'wrong': sum(v in WRONG for v in out.values()), 'checks': len(out)}


def run(corpus, out):
    activity.log = _log                                                 # count every model call of the run
    truth = yaml.safe_load((corpus / 'truth.yaml').read_text())
    cid, slug = new_collection(f'bench {corpus.name} {pathlib.Path(out).stem} {int(time.time()) % 100000}')
    print('collection', slug, flush=True)
    docs = []
    for f in sorted((corpus / 'docs').glob('*.md')):
        text, t0, n = f.read_text(), time.time(), len(CALLS)
        sid, title = add(cid, f.name, text)
        try:
            r = topics.run(cid, sid, text, title)
        except Exception as e:                                          # noqa: BLE001  (one document failing is a result)
            r = {'error': f'{type(e).__name__}: {str(e)[:200]}'}
        mine = CALLS[n:]
        docs.append({'name': f.name, **r, 'calls': len(mine), 'failed_calls': sum(not k['ok'] for k in mine), 'cost': round(sum(k['cost'] for k in mine), 5), 'seconds': round(time.time() - t0)})
        print(json.dumps(docs[-1]), flush=True)
    res = report(truth, cid)
    res.update(collection=slug, documents=docs, cost=round(sum(k['cost'] for k in CALLS), 4), calls=len(CALLS), tokens_in=sum(k['in'] for k in CALLS), tokens_out=sum(k['out'] for k in CALLS),
               seconds=sum(d['seconds'] for d in docs))
    pathlib.Path(out).write_text(json.dumps(res, indent=1, default=str))
    print(f"wrong {res['wrong']} of {res['checks']}, {len(res['topics'])} topics, {len(res['held'])} held, {res['calls']} calls, ${res['cost']}, {res['seconds']} s")


def overlaps(slug, n):
    """Topic pairs of a real collection that state the same things: for each topic, how many of its facts have a near twin on the other."""
    import numpy as np
    with conn() as c:
        rows = c.execute("SELECT t.slug, cl.text FROM library.claim cl JOIN library.topic t ON t.id=cl.topic_id JOIN library.collection k ON k.id=cl.collection_id "
                         "WHERE k.slug=%s AND cl.status='active' AND t.status='active' ORDER BY cl.id", (slug,)).fetchall()
    m = np.array(embeddings.embed([r['text'] for r in rows]), dtype='float32')
    m /= np.linalg.norm(m, axis=1, keepdims=True)
    sim, names = m @ m.T, np.array([r['slug'] for r in rows])
    pairs, twins = [], []
    for a in sorted(set(names)):
        for b in sorted(set(names)):
            if a < b:
                s = sim[np.ix_(names == a, names == b)]
                pairs.append((max((s.max(1) > 0.9).mean(), (s.max(0) > 0.9).mean()), int((s.max(1) > 0.9).sum()), a, b))
    print(len(rows), 'facts,', len(set(names)), 'topics; share of the smaller topic\'s facts found on the other, facts, pair:')
    for p in sorted(pairs, reverse=True)[:n]:
        print(f'{p[0]:.2f} {p[1]:3} {p[2]} | {p[3]}')
    num = [set(re.findall(r'\d+(?:[.,]\d+)?', r['text'])) for r in rows]
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            if names[i] != names[j] and sim[i, j] > 0.88 and num[i] and num[j] and num[i] != num[j]:
                twins.append((float(sim[i, j]), names[i], rows[i]['text'], names[j], rows[j]['text']))
    print('\nfacts alike on two topics, with different numbers:', len(twins))
    for t in sorted(twins, reverse=True)[:n]:
        print(f'{t[0]:.2f} [{t[1]}] {t[2][:170]}\n     [{t[3]}] {t[4][:170]}')


def main():
    what = sys.argv[1]
    if what == 'run':
        run(pathlib.Path(sys.argv[2]), sys.argv[3])
    elif what == 'score':
        with conn() as c:
            cid = c.execute('SELECT id FROM library.collection WHERE slug=%s', (sys.argv[3],)).fetchone()['id']
        r = report(yaml.safe_load((pathlib.Path(sys.argv[2]) / 'truth.yaml').read_text()), cid)
        if len(sys.argv) > 4:                                           # put the new score in the file of that run
            f = pathlib.Path(sys.argv[4])
            f.write_text(json.dumps({**json.loads(f.read_text()), **r}, indent=1, default=str))
        print('wrong', r['wrong'], 'of', r['checks'])
    else:
        overlaps(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 25)


if __name__ == '__main__':
    main()
