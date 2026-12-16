"""What the rest of the collection already says about the facts of a new document.

The analyzer compares a document with the topics it updates. The same fact can also stand on other topics (a return period on the returns page, the
sellers' page and the FAQ), so before anything is written every claim of the document is looked up in the published pages of the other topics, and
one call of the analyzer's model says which passages state it differently and which state it already. That first look is quick and suspects too much, so
each page it suspects is then read whole, against the statements concerned: only what that second call confirms counts, and it gives the edits that
correct the page. The documents' dates then decide, as they do within a topic (topics.compare_elsewhere)."""
import re

from .. import llm
from ..db import conn
from . import editing, index, numcheck, wiki, words
from .editing import MARK

PASSAGES_PER_CLAIM = 3
NAMING_ITS_CODE = 5                                     # more passages that name a code of the claim (a setting, a product number), however far down they are found
MAX_PASSAGES = 24
MAX_SUSPECTS = 8                                        # sentences of one page
SOURCES = re.compile(r'^#{1,6}[ \t]*sources[ \t]*$(?![\s\S]*^#{1,6} )', re.M | re.I)        # the last section


def _own(cl, passage):
    return bool(cl.get('target')) and str(passage['topic_id']) == str(cl['target'])


def body(page):
    """A page without its list of sources: what that list says about a document stays true of that document, whatever came later. -> (body, the rest)"""
    m = SOURCES.search(page or '')
    return (page[:m.start()], page[m.start():]) if m else (page or '', '')


def _candidates(cid, claims):
    """The passages of other topics closest to the claims, and to the facts they replace (`was`), best found first. A claim that updates a topic without
    replacing any of its facts is also compared with the closest passage of that topic: the analyzer may have missed that it says something else."""
    found = {}
    for cl in claims:
        for text in (cl.get('was'), cl['text']):
            took, own, named = 0, bool(cl.get('was')), 0
            codes = set(words.codes(text).split())
            for h in index.search_topic_chunks(cid, text, pool=20) if text else ():
                mine = _own(cl, h)
                if mine and own:
                    continue
                names = bool(codes & set(words.codes(h['text']).split())) and named < NAMING_ITS_CODE
                if took >= PASSAGES_PER_CLAIM and not names:
                    continue
                own = own or mine
                f = found.setdefault(h['id'], {**h, 'score': 0.0})
                f['score'] = max(f['score'], h['score'] + names) + (0.001 if f['score'] else 0)    # those naming the code come first
                named += names
                took += not mine
    return sorted(found.values(), key=lambda h: -h['score'])[:MAX_PASSAGES]


def _old_values(cid, claims):
    """Where a claim replaces a fact of its own topic, the old number is known: the lines of any page, among the passages closest to the old fact, that
    still have it (its own page may repeat it in other words). -> (claim number, passage, line)"""
    for i, cl in enumerate(claims):
        gone = numcheck.values(cl.get('was') or '') - numcheck.values(cl['text'])
        for h in index.search_topic_chunks(cid, cl['was'], pool=20) if gone else ():
            for line in h['text'].splitlines():
                if numcheck.values(MARK.sub(' ', line)) & gone:
                    yield i, h, line.strip()


def _squash(s):
    return re.sub(r'[\W_]+', ' ', re.sub(r'\[source:[^\]]*\]', ' ', s or '')).lower().strip()


def same_text(a, b):
    return _squash(a) == _squash(b)


def _cited(page, sentence):
    """The sources cited for a sentence of a page: those on its line, else the next ones below it."""
    lines, want = page.splitlines(), _squash(sentence)
    at = next((i for i, l in enumerate(lines) if want and want in _squash(l)), None)
    if at is None:
        return None
    from .topics import CITATION
    for l in lines[at:]:
        ids = CITATION.findall(l)
        if ids:
            return ids
        if l.startswith('#'):
            break
    return []


def facts_behind(c, tid, made):
    """The active facts of a topic that the edits [(old, new)] of its page replace -> ([(fact id, its text, the edit's place)], whether no outdated fact can stay behind).
    A fact is concerned when it has a number the edits take out, and replaced when most of its words are in an edited sentence. One that has the
    number but is not recognised leaves a doubt; so does an edit without numbers that no fact matches."""
    out, sure, matched = [], True, set()
    said = [(set(_squash(o).split()), numcheck.values(o) - numcheck.values(n)) for o, n in made]
    gone = set().union(*(g for _, g in said)) if said else set()
    for r in c.execute("SELECT cl.id, cl.text FROM library.claim cl WHERE cl.topic_id=%s AND cl.status='active' ORDER BY cl.n", (tid,)).fetchall():
        w, has = set(_squash(r['text']).split()), numcheck.values(r['text'])
        share, k = max(((len(w & words) / max(1, min(len(w), len(words))), k) for k, (words, g) in enumerate(said) if not g or g & has), default=(0.0, None))
        if share >= 0.5:
            out.append((r['id'], r['text'], k))
            matched.add(k)
        elif has & gone:
            sure = False
    return out, sure and all(g or k in matched for k, (_, g) in enumerate(said))


def _ask(prompt, user, max_tokens):
    """One call of the analyzer's model that answers in JSON -> dict, or None (no answer, or not JSON): the check is an addition, so without it the
    document is processed as it always was."""
    from . import topics
    try:
        data = wiki._json_object(llm.chat([{'role': 'system', 'content': (topics.PROMPTS / prompt).read_text()}, {'role': 'user', 'content': user}],
                                          role='analyzer', max_tokens=max_tokens, temperature=0))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _int(x, key, upto):
    try:
        n = int(x[key]) - 1
    except (KeyError, TypeError, ValueError):
        return None
    return n if 0 <= n < upto else None


def no_longer_said(statements, document):
    """The statements ({'text'}) of a document's previous version that its new version does not say any more, or says differently. One is still said only
    when the sentence given for it really is in the document; without an answer about it, it counts as no longer said."""
    data = _ask('still_said.md', 'Statements:\n' + '\n'.join(f"{i + 1}. {MARK.sub(' ', s['text'])}" for i, s in enumerate(statements)) + f'\n\nNew version:\n\n{document}', 8000) or {}
    text, said = _squash(document), set()
    for x in data.get('statements') or []:
        if isinstance(x, dict) and x.get('verdict') == 'same' and _squash(x.get('sentence')) and _squash(x.get('sentence')) in text:
            said.add(_int(x, 'statement', len(statements)))
    return [s for i, s in enumerate(statements) if i not in said]


def compare(cid, sid, claims):
    """claims: [{'text', 'quote', 'target', 'was'}] (target: the topic the claim goes to, or None for a new one; was: the fact of it the claim replaces, if any).
    -> {'same': [{'claim', 'topic_id', 'title'}], 'differs': [{'claim', 'topic_id', 'slug', 'title', 'sentence', 'at', 'sure', 'edits': [(old, new)]}]}
    `claim` is the claim's place in the list, `at` the date of the newest document cited for the sentence, `sure` whether the second reading confirmed it
    (False: it could not tell). Nothing alike on other topics: no call."""
    out = {'differs': [], 'same': []}
    passages = _candidates(cid, claims)
    if not passages:
        return out
    data = _ask('cross_check.md', 'New statements:\n' + '\n'.join(f"{i + 1}. {cl['text']}" for i, cl in enumerate(claims)) + '\n\nPassages:\n\n' +
                '\n\n'.join(f"[{i + 1}] Page: {p['title']}" + (f" > {' > '.join(p['heading_path'])}" if p.get('heading_path') else '') + f"\n{p['text']}" for i, p in enumerate(passages)), 3000) or {}

    def pairs(key):
        for x in data.get(key) or []:
            if isinstance(x, dict):
                i, p = _int(x, 'statement', len(claims)), _int(x, 'passage', len(passages))
                said = _squash(x.get('sentence'))
                if said and (p is None or said not in _squash(passages[p]['text'])):   # the number is wrong more often than the copied sentence
                    p = next((n for n, h in enumerate(passages) if said in _squash(h['text'])), None)
                if i is not None and p is not None and not (_own(claims[i], passages[p]) and (key == 'same' or claims[i].get('was'))):
                    yield i, passages[p], x
    seen, suspects = set(), {}
    for i, p, _ in pairs('same'):
        if (i, p['topic_id']) not in seen:
            seen.add((i, p['topic_id']))
            out['same'].append({'claim': i, 'topic_id': p['topic_id'], 'title': p['title']})
    for i, p, sentence in [(i, p, str(x.get('sentence') or '').strip()) for i, p, x in pairs('differs')] + list(_old_values(cid, claims)):
        mark = (i, p['topic_id'], _squash(sentence))
        if sentence and mark not in seen and len(suspects.get(p['topic_id'], ())) < MAX_SUSPECTS:
            seen.add(mark)
            suspects.setdefault(p['topic_id'], []).append({'claim': i, 'sentence': sentence, 'slug': p['slug'], 'title': p['title']})
    for tid, items in suspects.items():
        out['differs'] += _confirm(cid, sid, tid, items, claims)
    return out


def _confirm(cid, sid, tid, items, claims):
    """Read one suspected page whole: which suspicions are real, and the edits that correct it."""
    from . import topics
    page = topics.current_markdown(tid)
    text, known = _squash(body(page)[0]), []
    for it in items:
        if _squash(it['sentence']) not in text:                                        # not a sentence of that page, or only of its list of sources
            continue
        cited = _cited(page, it['sentence'])
        if cited is None:                                                              # (it runs over several lines)
            cited = []
        if not cited:
            with conn() as c:
                cited = [str(r['source_id']) for r in c.execute('SELECT source_id FROM library.topic_source WHERE topic_id=%s', (tid,)).fetchall()]
        dates = topics.added_dates(cid, [s for s in cited if s != str(sid)])
        if dates or str(sid) in cited:                                                 # only this document's earlier version says so: older than this one
            known.append({**it, 'at': max(dates.values()) if dates else '0001-01-01'})
    if not known:
        return []
    used = list(dict.fromkeys(it['claim'] for it in known))
    data = _ask('cross_correct.md', f"Page: {items[0]['title']}\n\n{page}\n\n---\n\nStatements of the document:\n" +
                '\n'.join(f"S{k + 1}. {claims[i]['text']}\n   quote: {claims[i]['quote']}" + (f"\n   already known to replace: {claims[i]['was']}" if claims[i].get('was') else '') for k, i in enumerate(used)) + '\n\nSuspicions:\n' +
                '\n'.join(f"{k + 1}. page: \"{it['sentence']}\" / statement: S{used.index(it['claim']) + 1}" for k, it in enumerate(known)), 4000) or {}
    verdicts = {_int(x, 'suspicion', len(known)): str(x.get('verdict') or '') for x in data.get('checks') or [] if isinstance(x, dict)}
    out = []
    for k, it in enumerate(known):
        if verdicts.get(k) not in ('conflict', 'unsure'):
            continue
        stated = numcheck.values(MARK.sub(' ', it['sentence']))
        if verdicts[k] == 'unsure' and stated and stated <= numcheck.values(claims[it['claim']]['text']):   # a doubt, and the statement repeats every value of the page
            continue
        edits, proposed = [], 0
        for e in data.get('edits') or []:
            if isinstance(e, dict) and _int(e, 'suspicion', len(known)) == k:
                old, new = str(e.get('old') or '').strip(), str(e.get('new') or '').strip()
                proposed += bool(old and new)
                if old and new and _squash(old) != _squash(new):
                    edits.append((old, new))
        if proposed and not edits:                                                     # its "correction" is what the page says already: they agree
            continue
        out.append({**it, 'sentence': re.sub(r'\s*`?\[source:[^\]]*\]`?', '', it['sentence'])[:600], 'topic_id': tid, 'sure': verdicts[k] == 'conflict', 'edits': edits})
    for d in out:                                                                      # two statements about one sentence: the edit is given once
        d['edits'] = d['edits'] or next((o['edits'] for o in out if o['edits'] and _squash(o['sentence']) == _squash(d['sentence'])), [])
    return out


def apply_edits(page, edits, sid):
    """Apply [(old, new, allowed text)] to a page, each edited line citing this document as well. -> (page, the edits made, whether all could be made): an edit is
    made when its old text is on the page, its new text brings no number that neither the old text nor the statement has, and a value it takes out is
    replaced by one of the statement's, not just dropped."""
    made, ok = [], True
    page, rest = body(page)
    for old, new, allowed in edits:
        if old not in page and old in rest:                                            # an entry of the list of sources: stays
            continue
        if any(old == o for o, _ in made):
            continue
        if old not in page:                                                            # copied without its bold or its citations: find it with them
            found = editing.locate_unmarked(page, old)
            if found:
                new = MARK.sub('', new).rstrip() + ''.join(f' {m.strip()}' for m in MARK.findall(found))
                old = found
        if old not in page:
            ok = ok and any(old in n or old in o for o, n in made)                     # already corrected as part of a longer edit
            continue
        was, now, may = numcheck.values(old), numcheck.values(new), numcheck.values(allowed)
        if now - was - may or (was - now and may and not now & may) or MARK.search(new) and not MARK.search(old):
            ok = False
            continue
        lines = []
        for l in page.split('\n') if '\n' not in old else [page]:
            if old in l:
                l = l.replace(old, new)
                if '\n' not in old and str(sid) not in l:
                    cite = f' `[source: {sid}]`'
                    l = re.sub(r'\s*\|\s*$', '', l) + cite + ' |' if l.rstrip().endswith('|') else l.rstrip() + cite
            lines.append(l)
        page = '\n'.join(lines)
        made.append((old, new))
    return page + rest, made, ok


NUMBER = re.compile(r'\d+(?:[.,]\d+)*')


def left_behind(page, made):
    """The replaced values that the edited page still states with the same word after them ("26 months", "the 26-month cover"): the same fact, missed, or
    another one that happens to have the value. Either way the correction is not certain."""
    text, out = MARK.sub(' ', body(page)[0]), []
    for old, new in made:
        for m in re.finditer(NUMBER.pattern + r'\W{0,3}([^\W\d_]{3,})(?![^\W\d_]|\W+\d{4}\b)', MARK.sub(' ', old)):
            n = NUMBER.match(m.group(0)).group(0)
            if n not in NUMBER.findall(new) and re.search(rf'(?<![\d.,]){re.escape(n)}\W{{0,3}}{re.escape(m.group(1)[:4])}', text, re.I):
                out.append(m.group(0))
    return out


def still_stated(page, gone, stated):
    """The values of the facts `gone` (replaced or outdated) that the page still states, unless a fact that stays (`stated`) has the same value."""
    kept = '\n'.join(stated)
    return list(dict.fromkeys(x for x in left_behind(page, [(g, '') for g in gone]) if not left_behind(kept, [(x, '')])))


def corrected_fact(text, old, new, page):
    """A fact after the edit (old -> new) of the sentence that states it: the whole fact, also when the edit touched only a part of it. `page`: the edited page."""
    old, new = (MARK.sub('', x).replace('**', '').strip() for x in (old, new))
    if old.rstrip('.') in text:
        return text.replace(old.rstrip('.'), new.rstrip('.'))
    a, b = [x for x in NUMBER.findall(old) if x not in NUMBER.findall(new)], [x for x in NUMBER.findall(new) if x not in NUMBER.findall(old)]
    if len(set(a)) == len(set(b)) == 1 and a[0] in NUMBER.findall(text):
        return NUMBER.sub(lambda m: b[0] if m.group(0) == a[0] else m.group(0), text)
    line = next((l for l in page.splitlines() if same_text(new, l) or _squash(new) in _squash(l)), new)
    return re.sub(r'\s+', ' ', re.sub(r'^[\s>*+|-]+|[*|]', ' ', MARK.sub('', line))).strip()


def corrected_summary(summary, made):
    """A topic's one-line summary after edits of its page: a number every edit that has it replaces by one same number is replaced there too; a summary that still
    states a replaced number otherwise loses the sentence that does (agents read it as current)."""
    swaps = {}
    number = NUMBER
    for old, new in made:
        a, b = [x for x in number.findall(old) if x not in number.findall(new)], [x for x in number.findall(new) if x not in number.findall(old)]
        for x in a:
            swaps.setdefault(x, set()).add(b[0] if len(a) == len(b) == 1 else None)
    parts = re.split(r'(?<=[.!?])\s+', summary or '')
    out = []
    for p in parts:
        hit = [x for x in number.findall(p) if x in swaps]
        if any(len(swaps[x]) > 1 or None in swaps[x] for x in hit):
            continue
        out.append(number.sub(lambda m: next(iter(swaps[m.group(0)])) if m.group(0) in swaps else m.group(0), p))
    return ' '.join(out) or (summary or '')
