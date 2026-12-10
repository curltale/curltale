"""Document benchmark, answer level: the same AI model answers the same document questions twice, with the same prompt; only its tools differ.

  curltale   the Curltale MCP server with a read-only token for one collection (its own instructions and tools)
  baseline   plain RAG: a search tool over the same documents (passages, the same embedding model and reranker, top 5)

Both are told to reply NOT_FOUND when the documents do not answer. Graded without an AI judge, from the case file docseval uses:
  answered    an answerable question: the answer states one of its expected phrases and is not NOT_FOUND
  stale       the answer states a value a newer document replaced (cases with `avoid`)
  invented    a question the documents do not answer, answered anyway (no NOT_FOUND)
  refused     an answerable question answered NOT_FOUND

Runs inside the app image, on the evaluation stack's network:
    docker run --rm --network curltale-eval_default -e EVAL_LLM_KEY=... -v "$PWD":/w -w /w -e PYTHONPATH=/app curltale-eval-app \\
        python devtools/docanswer.py --corpus evals/runs/quillmont3 --collection eval-quillmont3 --token-file evals/runs/quillmont3.token --model openai/gpt-oss-20b
"""
import argparse
import json
import os
import pathlib
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import yaml

HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / 'devtools'))
import docseval as D                                             # noqa: E402
import dataeval as E                                             # noqa: E402
import ragbaseline as RB                                         # noqa: E402

TASK = ('You answer questions from the organisation\'s documents, with your tools. Answer only from what the tools return, never from your own '
        'knowledge. If the documents do not answer the question, reply with the single word NOT_FOUND. Otherwise reply with a short answer that '
        'states the facts asked for (figures with their units).')
TASK_LONG = ('You help people with tasks using the organisation\'s documentation, with your tools. Use only what the tools return, never your own '
             'knowledge. If the documentation does not cover the task, reply with the single word NOT_FOUND. Otherwise give a complete, practical answer '
             '(steps, commands, settings, file contents) that the person can use as it is.')
MAX_ROUNDS = 8
LONG = False


class Rag:
    name = 'baseline'
    prompt = ''
    tools = [{'type': 'function', 'function': {'name': 'search_documents', 'description': 'Search the documents. Returns the 5 most relevant passages.',
                                               'parameters': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']}}}]

    def __init__(self, corpus):
        self.ps = RB.passages(corpus)
        self.emb, self.enc, self.prefix = RB.models()
        self.pv = [RB.unit(v.tolist()) for v in self.emb.embed([p['text'] for p in self.ps], batch_size=8)]
        self.lock = threading.Lock()

    def call(self, name, args):
        q = args.get('query') or ''
        with self.lock:                                          # the models are not shared across threads
            qv = RB.unit(next(iter(self.emb.embed([self.prefix + q]))).tolist())
            pool = [j for _, j in sorted(((sum(x * y for x, y in zip(qv, v)), j) for j, v in enumerate(self.pv)), reverse=True)[:RB.POOL]]
            sc = list(self.enc.rerank(q, [self.ps[j]['text'] for j in pool]))
        top = [j for _, j in sorted(zip(sc, pool), key=lambda t: -t[0])[:RB.TOP]]
        return json.dumps([{'document': self.ps[j]['doc'], 'text': self.ps[j]['text']} for j in top]), None


class Curl:
    """One MCP session per worker thread, as several agents connected at once."""
    name = 'curltale'

    def __init__(self, base, token):
        self.base, self.token, self.local = base, token, threading.local()
        first = self.session()
        self.prompt, self.tools = first.prompt, first.tools

    def session(self):
        if not hasattr(self.local, 's'):
            self.local.s = E.Curltale(self.base, self.token)
        return self.local.s

    def call(self, name, args):
        return self.session().call(name, args)


def ask(llm, side, q):
    messages = [{'role': 'system', 'content': (TASK_LONG if LONG else TASK) + ('\n\n' + side.prompt if side.prompt else '')}, {'role': 'user', 'content': q}]
    usage, answer, calls = {'in': 0, 'out': 0, 'cost': 0.0, 'cached': 0, 'calls': 0, 'rounds_in': [], 'tool_chars': [], 'prompt_chars': len(messages[0]['content']), 'tools_chars': len(json.dumps(side.tools))}, None, []
    for _ in range(MAX_ROUNDS):
        msg, u = llm(messages, side.tools)
        usage = usage | {k: usage[k] + u.get(k, 0) for k in ('in', 'out', 'cost', 'cached')} | {'calls': usage['calls'] + 1, 'rounds_in': usage['rounds_in'] + [u.get('in', 0)]}
        tcs = msg.get('tool_calls') or []
        messages.append({'role': 'assistant', 'content': msg.get('content') or '', **({'tool_calls': tcs} if tcs else {})})
        if not tcs:
            answer = msg.get('content') or ''
            break
        for tc in tcs:
            try:
                args = json.loads(tc['function'].get('arguments') or '{}')
            except ValueError:
                args = {}
            text, _ = side.call(tc['function']['name'], args)
            calls.append(tc['function']['name'])
            usage['tool_chars'].append(len(text))
            messages.append({'role': 'tool', 'tool_call_id': tc['id'], 'content': text[:60000]})
    return answer, usage, calls


def said(phrase, a):
    """The answer states the expected phrase, or, when the phrase holds figures (written to find a page: "up to 150 EUR"), all its figures."""
    p = D.norm(phrase)
    if p in a:
        return True
    nums = E.numbers(p)
    return bool(nums) and nums <= E.numbers(a)


def grade(c, answer):
    a = D.norm(answer or '')
    nf = answer is None or not a.strip() or 'not_found' in (answer or '').casefold() or 'notfound' in a      # an empty reply states nothing
    r = {'not_found': nf}
    if c.get('rubric'):                                          # a task: graded by hand against its rubric
        return r | {'refused': nf, 'correct': None}
    if c.get('parts'):                                           # a multi-part question: the share of its parts the answer states
        got = 0 if nf else sum(any(said(x, a) for x in p) for p in c['parts'])
        r.update(parts=round(got / len(c['parts']), 3), refused=nf, answered=got == len(c['parts']), correct=got == len(c['parts']))
        return r
    if c['kind'] == 'none':
        r['correct'] = nf
        r['invented'] = not nf
    else:
        r['answered'] = not nf and any(said(e, a) for e in c.get('expect') or [])
        r['refused'] = nf
        r['correct'] = r['answered']
    if c.get('avoid'):
        r['stale'] = any(D.norm(x) in a for x in c['avoid'])
        r['correct'] = r['correct'] and not r['stale']
    return r


def run(a):
    cases = yaml.safe_load(pathlib.Path(a.cases).read_text())
    if not a.no_unrelated and D.UNRELATED.exists():
        seen = {c['q'] for c in cases}
        cases += [c for c in yaml.safe_load(D.UNRELATED.read_text()) if c['q'] not in seen]
    cases = [c | {'kind': c.get('kind', 'multi')} for c in cases if c.get('kind') != 'rule_data']
    if a.limit:
        cases = [cases[int(i * len(cases) / a.limit)] for i in range(a.limit)]
    llm = E.Llm(a.model)
    sides = []
    if a.side in ('baseline', 'both'):
        sides.append(Rag(HERE / a.corpus))
    if a.side in ('curltale', 'both'):
        sides.append(Curl(a.base, pathlib.Path(a.token_file).read_text().strip()))
    out = {s.name: [None] * len(cases) for s in sides}
    done = [0]

    def one(i, s):
        c = cases[i]
        t0 = time.time()
        try:
            ans, u, calls = ask(llm, s, c['q'])
            err = None
        except Exception as e:
            ans, u, calls, err = None, {'in': 0, 'out': 0, 'cost': 0, 'calls': 0}, [], str(e)[:300]
        out[s.name][i] = {'q': c['q'], 'kind': c['kind'], 'tags': c.get('tags') or [], 'answer': ans, 'usage': u, 'calls': calls,
                          's': round(time.time() - t0, 1), **grade(c, ans), **({'error': err} if err else {})}
        done[0] += 1
        if done[0] % 25 == 0:
            print(f'  {done[0]}/{len(cases) * len(sides)}', flush=True)

    with ThreadPoolExecutor(a.workers) as ex:
        list(ex.map(lambda t: one(*t), [(i, s) for i in range(len(cases)) for s in sides]))
    D.RUNS.mkdir(parents=True, exist_ok=True)
    stem = D.run_name(a.cases)
    path = D.RUNS / f"{stem}-answers-{a.model.split('/')[-1]}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps({'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'model': a.model, 'cases': a.cases, 'label': a.label, 'results': out}, indent=1))
    report(out, a.model)
    print(f'saved {path.relative_to(HERE)}')


def report(out, model):
    print(f'\nmodel {model}')
    rows = [('answered right (answerable)', lambda r: r['kind'] != 'none', 'correct'),
            ('refused an answerable question', lambda r: r['kind'] != 'none', 'refused'),
            ('stated a replaced value', lambda r: 'stale' in r, 'stale'),
            ('answered an unrelated question', lambda r: r['kind'] == 'none' and 'near' not in r['tags'], 'invented'),
            ('answered a near-miss question', lambda r: r['kind'] == 'none' and 'near' in r['tags'], 'invented')]
    print(f"{'':34}" + ''.join(f'{s:>28}' for s in out))
    for label, sel, key in rows:
        cells = []
        for s, rs in out.items():
            xs = [r for r in rs if r and sel(r)]
            n = sum(bool(r.get(key)) for r in xs)
            cells.append(f'{D.pct(n, len(xs))}% ({n}/{len(xs)}) {D.wilson(n, len(xs))}' if xs else '-')
        print(f'{label:34}' + ''.join(f'{x:>28}' for x in cells))
    multi = {s: [r for r in rs if r and 'parts' in r] for s, rs in out.items()}
    if any(multi.values()):
        print(f"{'multi-part: share of parts stated':34}" + ''.join(f"{D.pct(round(sum(r['parts'] for r in xs) * 100), len(xs) * 100)}%".rjust(28) for xs in multi.values()))
        print(f"{'multi-part: all parts stated':34}" + ''.join(f"{D.pct(sum(r['answered'] for r in xs), len(xs))}% ({sum(r['answered'] for r in xs)}/{len(xs)})".rjust(28) for xs in multi.values()))
    for s, rs in out.items():
        u = [r['usage'] for r in rs if r]
        print(f"{s}: model calls {sum(x['calls'] for x in u)}, tokens in {sum(x['in'] for x in u)}, out {sum(x['out'] for x in u)}, cost ${sum(x['cost'] for x in u):.3f}, errors {sum(1 for r in rs if r and r.get('error'))}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--corpus', required=True)
    ap.add_argument('--cases')
    ap.add_argument('--collection')
    ap.add_argument('--token-file', required=True)
    ap.add_argument('--base', default='http://app:8000')
    ap.add_argument('--model', default='openai/gpt-6-luna')
    ap.add_argument('--side', choices=['baseline', 'curltale', 'both'], default='both')
    ap.add_argument('--limit', type=int)
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--no-unrelated', action='store_true')
    ap.add_argument('--label', default='')
    ap.add_argument('--long', action='store_true', help='tasks: ask for a complete, practical answer instead of a short one')
    ap.add_argument('--rounds', type=int, default=8)
    a = ap.parse_args()
    global LONG, MAX_ROUNDS
    LONG, MAX_ROUNDS = a.long, a.rounds
    a.cases = a.cases or str(pathlib.Path(a.corpus) / 'cases.yaml')
    run(a)


if __name__ == '__main__':
    main()
