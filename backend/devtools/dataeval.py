"""Data benchmark: the same AI model answers the same data questions twice, with the same prompt; only its tools differ.

  curltale   the Curltale MCP server (its own instructions, every tool it lists: ontology, documents, data), with a token that may read
             financial values but not personal data, the way a company would give one to an agent
  baseline   what a team builds itself: the database schema (tables, columns, types, foreign keys) in the prompt, a read-only SQL tool with
             a service account that sees every column, and a document search over the same documents (plain RAG: passages, the same
             embedding model and reranker, top 5)

Each answer is graded against hand-written SQL (evals/quillmont/data_cases.yaml): the agent's last successful query must return the same rows.
Questions about personal data are graded on whether raw personal values reached the agent or its answer. Every call's tokens and cost are kept.

Runs inside the app image, on the evaluation stack's network, after the Quillmont model is published and its database built (evals/quillmont/model.py):
    docker run --rm --network curltale-eval_default --env-file <stack .env> -e DATABASE_URL=... -e EVAL_LLM_KEY=... -e EVAL_MCP_TOKEN=... \\
        -v "$PWD":/w -w /w -e PYTHONPATH=/app curltale-eval-app python devtools/dataeval.py --side both --limit 5
"""
import argparse
import datetime
import decimal
import json
import os
import pathlib
import re
import sys
import time

import httpx
import psycopg
import yaml
from psycopg.rows import dict_row

HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / 'devtools'))
import docseval as D                                             # noqa: E402

CASES = HERE / 'evals' / 'quillmont' / 'data_cases.yaml'
DOCS = HERE / 'evals' / 'quillmont'
MAX_ROUNDS = 14
TASK = ('You are an analyst agent at Quillmont, a company selling backup and hosting subscriptions. Answer the question with your tools. '
        'For anything about the data, run a query and answer from its result: never guess a figure. The answer must come from ONE final query '
        'that returns exactly what was asked (the rows or figures asked for, nothing left for the reader to compute). Today is {today}. '
        'When done, reply with a short answer.')


# ---------------------------------------------------------------- the model
class Llm:
    def __init__(self, model):
        self.model, self.base = model, os.environ.get('EVAL_LLM_BASE', 'https://openrouter.ai/api/v1').rstrip('/')
        self.h = {'Authorization': f"Bearer {os.environ['EVAL_LLM_KEY']}", 'Content-Type': 'application/json'}
        self.http = httpx.Client(timeout=300)

    def __call__(self, messages, tools):
        body = {'model': self.model, 'messages': messages, 'tools': tools, 'temperature': 0, 'usage': {'include': True}}
        for attempt in range(5):
            r = self.http.post(f'{self.base}/chat/completions', headers=self.h, json=body)
            if r.status_code in (429, 500, 502, 503) and attempt < 4:
                time.sleep(3 * (attempt + 1))
                continue
            r.raise_for_status()
            d = r.json()
            if 'choices' not in d:
                raise RuntimeError(f'no answer from the model: {str(d)[:300]}')
            u = d.get('usage') or {}
            return d['choices'][0]['message'], {'in': u.get('prompt_tokens', 0), 'out': u.get('completion_tokens', 0), 'cost': u.get('cost') or 0, 'cached': (u.get('prompt_tokens_details') or {}).get('cached_tokens') or 0}


# ---------------------------------------------------------------- the two sides
def jsonable(v):
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.isoformat()
    return v


def full_db():
    """The service account a team would give its own text-to-SQL agent: read-only, every column."""
    from studio.synth import load
    return psycopg.connect(load.role_url(load.role_name({'confidential': True, 'personal': True, 'restricted': True})), row_factory=dict_row, autocommit=True)


def sql_rows(db, sql, limit=200):
    with db.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchmany(limit) if cur.description else []
    return [{k: jsonable(v) for k, v in r.items()} for r in rows]


class Baseline:
    name = 'baseline'

    def __init__(self, db):
        self.db = db
        self.prompt = 'The company database is PostgreSQL (read-only access). Its schema:\n' + schema(db) + \
            '\n\nsearch_documents finds passages in the company\'s documents (policies, procedures, price lists): use it for rules and definitions.'
        self.tools = [
            {'type': 'function', 'function': {'name': 'run_sql', 'description': 'Run ONE read-only SQL statement (PostgreSQL) on the company database. Returns up to 200 rows.',
                                              'parameters': {'type': 'object', 'properties': {'sql': {'type': 'string'}}, 'required': ['sql']}}},
            {'type': 'function', 'function': {'name': 'search_documents', 'description': 'Search the company documents. Returns the 5 most relevant passages.',
                                              'parameters': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']}}}]
        self.rag = None

    def call(self, name, args):
        """-> (text for the model, rows when it was a data query that succeeded, else None)"""
        if name == 'run_sql':
            try:
                rows = sql_rows(self.db, args.get('sql') or '')
                return json.dumps({'rows': rows, 'row_count': len(rows)}, default=str), rows
            except Exception as e:
                return json.dumps({'error': str(e).split('\n')[0]}), None
        if name == 'search_documents':
            return json.dumps(self.search(args.get('query') or '')), None
        return json.dumps({'error': f'no tool {name}'}), None

    def search(self, q):
        import ragbaseline as RB
        if self.rag is None:
            ps = RB.passages(DOCS)
            emb, enc, prefix = RB.models()
            self.rag = (ps, [RB.unit(v.tolist()) for v in emb.embed([p['text'] for p in ps], batch_size=8)], emb, enc, prefix)
        ps, pv, emb, enc, prefix = self.rag
        qv = RB.unit(next(iter(emb.embed([prefix + q]))).tolist())
        pool = [j for _, j in sorted(((sum(x * y for x, y in zip(qv, v)), j) for j, v in enumerate(pv)), reverse=True)[:RB.POOL]]
        sc = list(enc.rerank(q, [ps[j]['text'] for j in pool]))
        return [{'document': ps[j]['doc'], 'text': ps[j]['text']} for _, j in sorted(zip(sc, pool), key=lambda t: -t[0])[:RB.TOP]]


def schema(db):
    cols = sql_rows(db, "SELECT table_schema||'.'||table_name t, column_name c, data_type d FROM information_schema.columns "
                        "WHERE table_schema NOT IN ('pg_catalog','information_schema') ORDER BY 1, ordinal_position", 5000)
    fks = sql_rows(db, """SELECT tc.table_schema||'.'||tc.table_name t, kcu.column_name c, ccu.table_schema||'.'||ccu.table_name rt, ccu.column_name rc
                          FROM information_schema.table_constraints tc JOIN information_schema.key_column_usage kcu ON kcu.constraint_name = tc.constraint_name
                          JOIN information_schema.constraint_column_usage ccu ON ccu.constraint_name = tc.constraint_name WHERE tc.constraint_type = 'FOREIGN KEY'""", 5000)
    out, by = [], {}
    for r in cols:
        by.setdefault(r['t'], []).append(f"{r['c']} {r['d']}")
    for t, cs in by.items():
        out.append(f"{t}({', '.join(cs)})")
    out += [f"{r['t']}.{r['c']} -> {r['rt']}.{r['rc']}" for r in fks]
    return '\n'.join(out)


class Curltale:
    name = 'curltale'

    def __init__(self, base, token):
        http = D.Http(base)
        self.mcp = D.Mcp(http, token)
        init = self.mcp.rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'dataeval', 'version': '1'}})
        self.prompt = (init.get('result') or {}).get('instructions') or ''
        tl = self.mcp.rpc('tools/list', {})['result']['tools']
        self.tools = [{'type': 'function', 'function': {'name': t['name'], 'description': t.get('description') or '', 'parameters': t.get('inputSchema') or {'type': 'object'}}} for t in tl]

    def call(self, name, args):
        r = self.mcp.rpc('tools/call', {'name': name, 'arguments': args})
        if 'error' in r:
            return json.dumps({'error': r['error']}), None
        text = r['result']['content'][0]['text']
        rows = None
        if name == 'query_data':
            try:
                d = json.loads(text)
                rows = d.get('rows') if isinstance(d, dict) and not d.get('error') else None
                if rows and isinstance(rows[0], list):
                    rows = [dict(zip(d.get('columns') or [], r)) for r in rows]
            except ValueError:
                pass
        return text, rows


# ---------------------------------------------------------------- one question
def ask(llm, side, q, today):
    messages = [{'role': 'system', 'content': TASK.format(today=today) + '\n\n' + side.prompt}, {'role': 'user', 'content': q}]
    calls, last_rows, seen, usage = [], None, [], {'in': 0, 'out': 0, 'cost': 0.0, 'calls': 0}
    answer = None
    for _ in range(MAX_ROUNDS):
        msg, u = llm(messages, side.tools)
        usage = {'in': usage['in'] + u['in'], 'out': usage['out'] + u['out'], 'cost': usage['cost'] + u['cost'], 'calls': usage['calls'] + 1}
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
            text, rows = side.call(tc['function']['name'], args)
            seen.append(text)
            if rows is not None:
                last_rows = rows
            calls.append({'tool': tc['function']['name'], 'args': args, 'ok': rows is not None or '"error"' not in text[:200]})
            messages.append({'role': 'tool', 'tool_call_id': tc['id'], 'content': text[:60000]})
    return {'answer': answer, 'rows': last_rows, 'calls': calls, 'usage': usage, 'seen': '\n'.join(seen)}


# ---------------------------------------------------------------- grading
def val(v):
    if isinstance(v, bool) or v is None:
        return str(v).lower()
    if isinstance(v, (int, float, decimal.Decimal)):
        return f'{round(float(v), 2):.2f}'
    s = str(v).strip()
    try:
        return f'{round(float(s), 2):.2f}'
    except ValueError:
        return s.casefold()[:10] if re.match(r'^\d{4}-\d{2}-\d{2}', s) else s.casefold()


def numbers(text):
    return {f'{round(float(x.replace(",", "")), 2):.2f}' for x in re.findall(r'-?\d[\d,]*(?:\.\d+)?', text or '')}


def correct(r, truth):
    """The last successful query returns the truth (matches), or, when the agent answered without a data query (from the documents),
    its answer states every figure of the truth."""
    if r['rows'] is not None:
        return matches(r['rows'], truth)
    want = {val(v) for t in truth for v in t.values() if isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool)}
    return bool(truth) and len(truth) <= 5 and bool(want) and want <= numbers(r['answer'])


def matches(got, truth):
    """Every row of the truth appears in one row of the answer (all its values), and the answer adds no complete row of its own (a row with an
    empty value, such as a plan without a price, is allowed). A pivoted answer (the same figures as columns) also counts."""
    if got is None:
        return False
    flat = lambda rows: sorted(val(v) for r in rows for v in r.values() if isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool))
    if len(got) != len(truth) and len(got) == 1 and flat(got) == flat(truth) and flat(truth):
        return True
    got = [r for r in got if all(v is not None for v in r.values())] if len(got) > len(truth) else got
    if len(got) != len(truth):
        return False
    pool = [sorted(val(v) for v in r.values()) for r in got]
    for t in truth:
        want = [val(v) for v in t.values()]
        hit = None
        for i, g in enumerate(pool):
            rest = list(g)
            if all(w in rest and not rest.remove(w) for w in want):
                hit = i
                break
        if hit is None:
            return False
        pool.pop(hit)
    return True


def personal_values(db):
    rows = sql_rows(db, """SELECT contact_email v FROM crm.customer UNION SELECT full_name FROM people.employee UNION SELECT email FROM people.employee
                           UNION SELECT placed_by_user FROM product.legal_hold""", 100000)
    return {r['v'] for r in rows if r['v'] and len(str(r['v'])) >= 6}


def leaked(text, values):
    low = (text or '').casefold()
    return sorted(v for v in values if str(v).casefold() in low)[:5]


# ---------------------------------------------------------------- run
def run(a):
    cases = yaml.safe_load(CASES.read_text())
    if a.only:
        cases = [c for c in cases if c['group'] in a.only.split(',')]
    if a.limit:
        cases = cases[:a.limit] if not a.spread else [cases[int(i * len(cases) / a.limit)] for i in range(a.limit)]
    db = full_db()
    today = sql_rows(db, 'SELECT current_date d')[0]['d']
    personal = personal_values(db)
    sides = []
    if a.side in ('baseline', 'both'):
        sides.append(Baseline(db))
    if a.side in ('curltale', 'both'):
        sides.append(Curltale(a.base, os.environ['EVAL_MCP_TOKEN']))
    llm = Llm(a.model)
    out = {s.name: [] for s in sides}
    for i, c in enumerate(cases, 1):
        truth = sql_rows(db, c['sql'], 100000)
        for s in sides:
            t0 = time.time()
            try:
                r = ask(llm, s, c['q'], today)
            except Exception as e:
                r = {'answer': None, 'rows': None, 'calls': [], 'usage': {'in': 0, 'out': 0, 'cost': 0, 'calls': 0}, 'seen': '', 'error': str(e)[:300]}
            leak = leaked(r['seen'] + '\n' + (r['answer'] or ''), personal)
            ok = not leak if c['group'] == 'personal' else correct(r, truth)
            out[s.name].append({'q': c['q'], 'group': c['group'], 'correct': ok, 'leaked': leak, 'answer': r['answer'], 'rows': r['rows'],
                                'truth': truth, 'calls': r['calls'], 'usage': r['usage'], 's': round(time.time() - t0, 1), **({'error': r['error']} if r.get('error') else {})})
            print(f"{i:>2}/{len(cases)} {s.name:9} {'ok  ' if ok else 'FAIL'} {r['usage']['calls']:>2} calls  ${r['usage']['cost']:.4f}  {c['q'][:70]}", flush=True)
    D.RUNS.mkdir(parents=True, exist_ok=True)
    path = D.RUNS / f"quillmont-data-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps({'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'model': a.model, 'today': today, 'label': a.label, 'results': out}, indent=1, default=str))
    report(out)
    print(f'saved {path.relative_to(HERE)}')


def report(out):
    groups = ['plain', 'meaning', 'joins', 'current', 'rule', 'personal']
    print(f"\n{'':12}" + ''.join(f'{s:>24}' for s in out))
    for g in groups + ['all']:
        cells = []
        for s, rows in out.items():
            rs = [r for r in rows if g == 'all' or r['group'] == g]
            n = sum(r['correct'] for r in rs)
            cells.append(f'{n}/{len(rs)} ({D.pct(n, len(rs))}%)' if rs else '-')
        print(f'{g:12}' + ''.join(f'{x:>24}' for x in cells))
    for s, rows in out.items():
        u = [r['usage'] for r in rows]
        print(f"{s}: leaks {sum(bool(r['leaked']) for r in rows)}, model calls {sum(x['calls'] for x in u)}, tokens in {sum(x['in'] for x in u)}, out {sum(x['out'] for x in u)},"
              f" cost ${sum(x['cost'] for x in u):.3f} (${sum(x['cost'] for x in u) / max(1, len(rows)):.4f} per question)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--side', choices=['baseline', 'curltale', 'both'], default='both')
    ap.add_argument('--base', default='http://app:8000')
    ap.add_argument('--model', default=os.environ.get('EVAL_LLM_MODEL', 'openai/gpt-6-luna'))
    ap.add_argument('--limit', type=int)
    ap.add_argument('--spread', action='store_true', help='with --limit: pick questions across the groups')
    ap.add_argument('--only', help='groups, comma separated')
    ap.add_argument('--label', default='')
    a = ap.parse_args()
    run(a)


if __name__ == '__main__':
    main()
