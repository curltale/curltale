"""Planted errors in source pages (record 0000, decisions 5 and 16): does the number check catch them, and does the verifier?

Runs inside an app container, on a collection already ingested (its approved source pages and their documents):

    docker exec -i <app container> python - <collection name> [pages] [seed] < devtools/planted.py

For each approved page (up to `pages`, chosen by `seed`) one number of the page that its document supports is changed, in two ways:
  invented  to a value the document does not contain (a typo, a made-up figure): the number check must catch every one;
  swapped   to another value the same document contains (the 90 days of another plan): the number check cannot see it, the verifier must.
The unchanged pages are checked too (false alarms). The verifier is the configured AI model, with the whole document, as at ingestion: two
calls per page, so keep `pages` small. Prints one JSON line per page and a summary."""
import json
import random
import re
import sys
from studio.db import conn
from studio.library import chunking, numcheck, wiki


def candidates(page, text):
    """Numbers on the page (outside the title, list numbering and citations) that the document supports, with their position."""
    body_start = len(re.match(r'\A\s*#\s[^\n]*', page).group(0)) if re.match(r'\A\s*#\s', page) else 0
    have = numcheck.values(text)
    out = []
    for m in re.finditer(r'(?<![\w.,\-/])\d+(?:[.,]\d+)?(?![\w.,\-/])', page):
        line = page[page.rfind('\n', 0, m.start()) + 1:m.start()]
        if m.start() < body_start or re.match(r'\s*$', line) and page[m.end():m.end() + 1] in '.)' or '[source:' in line[-60:]:
            continue
        if numcheck._canon(m.group(0)) & have:
            out.append(m)
    return out


def invented(x, have, rnd):
    for _ in range(50):
        v = str(int(float(x.replace(',', '.'))) + rnd.choice([1, 2, 3, 5, 7, 10, 11]))
        if not (numcheck._canon(v) & have):
            return v
    return None


def swapped(x, text, rnd):
    others = [v for v in dict.fromkeys(re.findall(r'(?<![\w.,\-/])\d+(?![\w.,\-/])', text)) if v != x and len(v) == len(x) and not (numcheck._canon(v) & numcheck._canon(x))]
    return rnd.choice(others) if others else None


def caught_by_verifier(verdict, spans, new, old):
    if verdict != 'FAIL':
        return False
    blob = json.dumps(spans, ensure_ascii=False)
    return new in blob or old in blob


def main():
    name, n, seed = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 20, int(sys.argv[3]) if len(sys.argv) > 3 else 1
    rnd = random.Random(seed)
    with conn() as c:
        cid = c.execute('SELECT id FROM library.collection WHERE name=%s', (name,)).fetchone()['id']
        rows = c.execute("SELECT s.id, s.name, st.text, (SELECT markdown FROM library.wiki_version w WHERE w.source_id=s.id ORDER BY version DESC LIMIT 1) AS page "
                         "FROM library.source s JOIN library.source_text st ON st.source_id=s.id WHERE s.collection_id=%s AND s.wiki_status='approved' ORDER BY s.name", (cid,)).fetchall()
    rows = rnd.sample(rows, min(n, len(rows)))
    tally = {k: [0, 0] for k in ('clean_numcheck_alarm', 'clean_verifier_fail', 'invented_numcheck', 'invented_verifier', 'swapped_numcheck', 'swapped_verifier')}
    for r in rows:
        page, text = r['page'], r['text']
        whole = text if chunking.tokens(text + page) <= wiki.SMALL_SOURCE_TOKENS else None
        tools = wiki.SourceTools(cid, r['id'])
        line = {'source': r['name']}
        alarm = numcheck.unsupported(page, [text])
        verdict, spans, _ = wiki.check(tools, page, whole)
        tally['clean_numcheck_alarm'][0] += bool(alarm); tally['clean_numcheck_alarm'][1] += 1
        tally['clean_verifier_fail'][0] += verdict == 'FAIL'; tally['clean_verifier_fail'][1] += 1
        line['clean'] = {'numcheck': alarm, 'verifier': verdict}
        spots = candidates(page, text)
        if not spots:
            line['skipped'] = 'no number on the page'
            print(json.dumps(line, ensure_ascii=False), flush=True)
            continue
        m = rnd.choice(spots)
        old = m.group(0)
        have = numcheck.values(text)
        for kind, new in (('invented', invented(old, have, rnd)), ('swapped', swapped(old, text, rnd))):
            if not new:
                line[kind] = 'no value to plant'
                continue
            planted = page[:m.start()] + new + page[m.end():]
            hit = new in numcheck.unsupported(planted, [text])
            v, sp, _ = wiki.check(tools, planted, whole)
            vhit = caught_by_verifier(v, sp, new, old)
            tally[f'{kind}_numcheck'][0] += hit; tally[f'{kind}_numcheck'][1] += 1
            tally[f'{kind}_verifier'][0] += vhit; tally[f'{kind}_verifier'][1] += 1
            line[kind] = {'from': old, 'to': new, 'context': page[max(0, m.start() - 50):m.end() + 30].replace('\n', ' '), 'numcheck': hit, 'verifier': vhit}
        print(json.dumps(line, ensure_ascii=False), flush=True)
    print(json.dumps({'collection': name, 'pages': len(rows), 'seed': seed, **{k: f'{a}/{b}' for k, (a, b) in tally.items()}}), flush=True)


main()
