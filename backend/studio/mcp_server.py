"""MCP server exposing the navigation and data tools to external AI agents (streamable HTTP, mounted at /mcp).

What a client gets for free, without anything in its own prompt: the `instructions` (built from the published model, so the agent rules
travel with them and follow every edit), tool descriptions with documented parameters, read-only annotations, a guide resource and ready prompts.
"""
import copy
import inspect
import time

from mcp.server.fastmcp import Context, FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from . import access, activity, auth, modelview, tools
from .library import agent as library_agent, scope as library_scope

GUIDE = """# @NAME@: how to use this server

This server is the organisation's memory, in two parts. The **ontology** is its dictionary for data: the business entities, the exact meaning of the
words people use about them ("active", "unpaid", a plan name), how they join, what is sensitive, and the database that implements them.
Each entity is a kind of business record (Customer, Invoice), not one record: `describe` gives its meaning, fields, allowed values and filters;
the records themselves are read with `plan_query` and `query_data`.
The **knowledge base** is what the organisation knows from its documents: verified topic pages by subject, each fact backed by a claim with its exact quote.

## Tools
Ontology and data: `get_access` (what may I see) - `search` (find by words or codes) - `describe` (what a word means, or anything by name) -
`join_path` (how entities join) - `plan_query` (everything for one SQL statement) - `query_data` (run it, read-only).
Knowledge base (only if your credential has collections): `library_context` (PRIMARY: the matching topics, their passages and links, for a question) - `library_search` (which topics
exist) - `library_topic` (one page, or one section of it) - `library_topic_claims` (facts with exact quotes) - `library_topic_sources` (documents behind a topic) -
`library_traverse` (related topics) - `library_source_search` / `library_source` (the verified page of each document, for detail) -
`library_figure` (a document's screenshot, diagram or chart, with its image) - `library_vocabulary` - `library_collections`. A credential without "sources"
gets pages with no citation markers or links, and no `library_topic_sources` or `library_figure`: do not ask for them.

## Start
@ACCESS@Whatever it does not grant is absent from every answer: say it is withheld, never treat it as empty or zero.

## Read every question in three steps
1. **Understand the words.** People use their own words; the ontology says what they mean here. When a question turns on a business word
   (active, open, unpaid, premium, a product, plan or team name, an abbreviation) and you are not sure of its exact meaning, `describe(word)` gives the
   definition, synonyms and the filter that implements it (a word the ontology does not define is looked up in the knowledge base). Use `search` when you do
   not know the name. Never assume a meaning. (For a data question you can skip this: `plan_query` resolves the words itself.)
2. **Route.**
   - What the organisation SAYS (a policy, procedure, product, plan, price, offer, eligibility rule, how-to) -> the documents: `library_context`.
   - What the data SHOWS (how many, which records, totals, rankings, a record's details) -> the data: `plan_query`, then `query_data`.
   - What something MEANS or where it lives -> the ontology: `describe`, `search`, `join_path`.
   - BOTH (a rule applied to the data: "which customers can still get a refund?", "how many accounts qualify for the premium offer?"):
     a. `library_context` for the rule and its exact conditions;
     b. the topic's `model` list names the entities it is about; `describe` a condition's words if their data meaning is unclear;
     c. `plan_query` with the question restated with those conditions, then ONE statement with `query_data`;
     d. answer with the rule (cite the topic) and the figure (name the definitions used).
3. **Answer with evidence**: topics by title, entities and columns by name, and what was withheld, pending or synthetic.

## Data questions
Only if `get_access` says data is allowed. Work like an analyst who knows SQL:
1. Map each noun of the question to the MOST SPECIFIC entity (a specific entity rather than a general one that unifies several kinds).
2. Call `plan_query` ONCE with the question and ALL the entities involved. For an overview of one record, use its entity as the grain and put every
   related entity in that same call. It returns tables, columns with exact allowed values, join keys, the definitions that apply (already
   pre-filled as filters), a runnable SQL skeleton, and the document topics about these entities.
3. Write ONE SQL statement that joins, filters, aggregates and ranks inside the database: one pre-aggregated subquery per one-to-many branch, LEFT
   JOINed on the grain key (the skeleton shows how). Apply ONLY the filters the question asks for and the definitions provide: never add status or
   scope filters of your own (such as restricting to 'active' records). Never run several small queries and combine their results yourself. A record
   you only know by name is filtered by name in the same statement (the skeleton's WHERE comment shows how): do not run a separate query for its id.
4. Run it with `query_data`, then answer from the result. If it errors, the error says where the column really lives: fix and retry.

## Document questions
Call `library_context` with the question. If `answerable` is false, the documents do not cover it: say so and do not answer from your own knowledge
(first try once more if the question used a company word: `describe` it, or `library_search` with other words). If `not_in_documents` lists a name or
code of the question, the documents never mention it: say so instead of assuming (a list of supported systems that does not name it is not a yes, and
not always a no). `answerable` true is a hint, not a verdict: it means the pages are about the question, not that they state the answer. Before
answering, check that a returned passage states the fact (more carefully with `confidence` low). Each topic comes with its summary, its `outline` of
headings and the `passages` that best match the question; when they do not settle it, read the section that should (`library_topic` with `section`, a
heading of the outline) or the whole page before saying the documents do not state it. Base the answer on what the tools returned; for the exact quote of a fact use `library_topic_claims`; for a detail a page lacks use `library_source_search` / `library_source`. Never guess
slugs: use only those the tools returned. If topics conflict, say so first. Pages state what is current; facts a newer document replaced are history,
returned only with `include_history=true` (on every document tool): use it when the question is about the past or what changed. `earlier_facts` on a
topic counts them; `earlier_facts_match` on an unanswerable result means the documents no longer state it: say that, not that they never covered it.
Results are grouped by collection and never mixed. Every collection is
`public` (may be shared with customers) or `internal` (for your own understanding: never quote it or refer to it when talking with customers);
that tag is on every result, obey it.

## How to answer
- Name the entities and columns you used. Say when an item is `pending_confirmation` (not confirmed by the team), and when a definition is only a
  `working` reading.
- Say when data is synthetic, or when a figure is indicative because the ontology marks its definition as pending confirmation.
- Do not invent entities, columns, joins, example values, rules or facts: only report what the tools returned. Results carry a `next` hint: follow it.
- Never search for restricted data (identity numbers, credentials and the like): state that it is not available.
- Links marked optional or unreliable can be empty: a missing link is not evidence that the related thing does not exist. Say so when your path uses one.
"""


ASK_ACCESS = 'Call `get_access` once. '


def build_instructions(onto=None, view=None):
    """The instructions an agent receives when it connects: the guide, with the model's name. With `view` (the caller's access, from caller_view)
    they state that access, so the agent needs no get_access round, and leave out the part of the guide the caller cannot use."""
    try:
        onto = onto or tools._onto(tools._vid())
    except Exception:
        pass                                                      # no published version yet: the guide alone still works
    name = ((onto or {}).get('ontology') or {}).get('name') or 'Curltale AI'
    text = GUIDE.replace('@NAME@', name)
    if not view:
        return text.replace('@ACCESS@', ASK_ACCESS)
    text = text.replace('@ACCESS@', access_statement(view) + ' ')
    if not view['data']:
        text = _drop_section(text, '## Data questions', 'Data questions: this credential cannot query data. Say that data access is not granted; '
                                                       'the ontology tools still tell what the words mean and where things live.\n')
        text = text.replace('Only if `get_access` says data is allowed. ', '')
    else:
        text = text.replace('Only if `get_access` says data is allowed. ', '')
    if not view['collections']:
        text = _drop_section(text, '## Document questions', '')
        text = text.replace(DOC_TOOLS_LINE, '')
    return text


DOC_TOOLS_LINE = GUIDE[GUIDE.index('Knowledge base (only if your credential has collections)'):GUIDE.index('## Start')]


def _drop_section(text, head, replacement):
    """The guide without one `## ` section (up to the next one), or with a short replacement for it."""
    i = text.find(head)
    if i < 0:
        return text
    j = text.find('\n## ', i + len(head))
    return text[:i] + replacement + ('\n' + text[j + 1:] if j >= 0 else '')


def access_statement(view):
    """One paragraph: what this credential may see, as get_access would say it."""
    ent = view['ent']
    classes = ', '.join(['internal'] + [k for k in access.LEVELS if ent[k]])
    withheld = [k for k in access.LEVELS if not ent[k]]
    cols = '; '.join(f"{c['name']} ({c['usage']})" for c in view['collections'])
    return (f"Your access (this credential, so you need not call `get_access`): information classes {classes}"
            + (f"; withheld: {', '.join(withheld)}" if withheld else '')
            + ('. Data: you may query it with plan_query and query_data' if ent['data'] else '. Data: not granted (structure only, no queries)')
            + (f'. Documents: {cols}' if cols else '. Documents: none')
            + ('' if ent['sources'] or not cols else '. Sources are not shown: pages come without citation markers or links, and you need not cite them')
            + '. `get_access` gives the detail (what each class means here, the SQL dialect) if you need it.')


def caller_view(tok):
    """What a bearer token may use, for its instructions and its tool list: {ent, data, collections: [{name, usage}]}, or None (unknown token)."""
    info = auth.api_token(tok, touch=False)
    if not info:
        return None
    ent = access.normalize(info['entitlements'])
    try:
        cols = [{'name': c.name, 'usage': c.usage} for c in library_agent.readable((library_scope.for_token(info['id'], info['name']), 'agent'))]
    except Exception:
        cols = []
    return {'ent': ent, 'data': ent['data'], 'sources': ent['sources'], 'collections': cols}


mcp = FastMCP('curltale', instructions=GUIDE, streamable_http_path='/mcp', stateless_http=True, json_response=True,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


def refresh_instructions():
    """Re-read the published rules into the instructions (called at startup and after every publish)."""
    mcp._mcp_server.instructions = build_instructions()
    _views.clear()


# Instructions per caller. The handshake (initialize) is answered with the session's initialization options, which the stateless transport builds
# for every request: the /mcp handler puts the caller's instructions in a context variable first, and the options read it. A view is cached briefly
# per token (every request, tool calls included, passes here); enforcement never depends on it: every tool checks the caller again.
from contextvars import ContextVar
_caller_instructions = ContextVar('mcp_caller_instructions', default=None)
_views = {}
VIEW_SECONDS = 30
_create_init_options = mcp._mcp_server.create_initialization_options


def _instructions_for(tok):
    hit = _views.get(tok)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    view = caller_view(tok)
    text = build_instructions(view=view) if view else None
    if len(_views) > 1000:
        _views.clear()
    _views[tok] = (time.monotonic() + VIEW_SECONDS, text, view)
    return text


def _view_for(tok):
    _instructions_for(tok)
    return _views[tok][2]


def _init_options(*args, **kwargs):
    opts = _create_init_options(*args, **kwargs)
    text = _caller_instructions.get()
    if text:
        opts.instructions = text
    return opts


mcp._mcp_server.create_initialization_options = _init_options


def http_routes():
    """The /mcp route, its handler wrapped so each request carries its caller's instructions."""
    routes = [r for r in mcp.streamable_http_app().routes if getattr(r, 'path', '') == '/mcp']
    sm = mcp.session_manager
    handle = sm.handle_request

    async def with_caller(scope, receive, send):
        tok = dict(scope.get('headers') or []).get(b'authorization', b'').decode('latin-1')[7:]
        try:
            _caller_instructions.set(await run_in_threadpool(_instructions_for, tok) if tok else None)
        except Exception:
            _caller_instructions.set(None)                        # the general guide, which asks for get_access
        await handle(scope, receive, send)
    sm.handle_request = with_caller
    return routes


TITLES = {'get_access': 'Check my access', 'search': 'Ontology: find a term or table', 'describe': 'Ontology: explain a business term',
          'join_path': 'Ontology: how tables connect', 'plan_query': 'Data: prepare a query', 'query_data': 'Data: run a read-only query'}


def _with_caller(fn, public_name=None):
    """Wrap a tool so it runs as the owner of the bearer token (their entitlements decide what they may see).
    The wrapper takes the MCP request context; the extra parameter is hidden from the tool's public signature."""
    sig = inspect.signature(fn)

    def wrapper(*args, ctx: Context, **kwargs):
        req = ctx.request_context.request
        tok = req.headers.get('authorization', '')[7:] if req is not None else ''
        info = auth.api_token(tok, touch=False)
        actor = info['name'] if info else 'anonymous'
        access.set_caller(actor, info['entitlements'] if info else None)   # unknown -> fail closed
        library_agent.set_principal(library_scope.for_token(info['id'], actor) if info else library_scope.Scope('token', actor), 'agent')
        activity.mcp_session(actor)
        t0 = time.perf_counter()
        shown = kwargs or dict(zip(sig.parameters, args))
        try:
            result = fn(*args, **kwargs)
        except Exception as e:
            tools.log_call(public_name or fn.__name__, shown, {'error': f'{type(e).__name__}: {e}'}, (time.perf_counter() - t0) * 1000)
            raise
        image = result.pop('_image', None) if isinstance(result, dict) else None
        tools.log_call(public_name or fn.__name__, shown, result, (time.perf_counter() - t0) * 1000)
        if image:                                                        # a figure: its facts as text, then the picture as an image block
            return [tools.compact(result), Image(data=image[0], format=image[1])]
        return tools.compact(result)                                     # one compact JSON text: no indentation, no structured duplicate
    wrapper.__name__, wrapper.__doc__, wrapper.__annotations__ = public_name or fn.__name__, fn.__doc__, {**fn.__annotations__, 'ctx': Context, 'return': str}
    wrapper.__signature__ = sig.replace(parameters=[*sig.parameters.values(), inspect.Parameter('ctx', inspect.Parameter.KEYWORD_ONLY, annotation=Context)])
    return wrapper


for tool_name, fn in tools.PUBLIC.items():
    # every tool only reads: clients can auto-approve them instead of asking for each call
    mcp.tool(name=tool_name, title=TITLES.get(tool_name), annotations=ToolAnnotations(title=TITLES.get(tool_name), readOnlyHint=True, destructiveHint=False,
                                                                                    idempotentHint=True, openWorldHint=False), structured_output=False)(_with_caller(fn, tool_name))


def _slim(schema):
    """Input schemas as an agent reads them on every request, without what costs tokens and says nothing: the `title` pydantic adds to each field (it
    repeats the name) and the anyOf-with-null wrapper of an optional parameter (it is optional because it is not required; its default stays)."""
    if isinstance(schema, list):
        return [_slim(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _slim(v) for k, v in schema.items() if k != 'title'}
    alts = out.get('anyOf')
    if isinstance(alts, list) and len(alts) == 2 and {'type': 'null'} in alts:
        keep = next(a for a in alts if a != {'type': 'null'})
        out.pop('anyOf')
        out = {**keep, **out}
    return out


# tools/list shows the document tools only to a credential that can read at least one collection
from mcp import types as mcp_types
from mcp.server.lowlevel.server import request_ctx
from starlette.concurrency import run_in_threadpool

_list_tools = mcp._mcp_server.request_handlers[mcp_types.ListToolsRequest]


DATA_ONLY = ('plan_query', 'query_data')                           # useless without the data entitlement (they would only be refused)


def _library_view(tok):
    """(may this token use the document tools, may it see sources, may it query data) for tools/list."""
    view = _view_for(tok)
    if not view:
        return False, False, False
    return bool(view['collections']), view['sources'], view['data']


# What the document tools say about sources, for a credential that does not show them: the same descriptions without the parts that would only confuse.
# Each entry is (tool, text, replacement); a test fails when a text is no longer in its description.
WITHOUT_SOURCES = [
    ('library_context', "pages cite sources as [s1], [s2]..., listed once in `sources`", "no source references"),
    ('library_context', "the claims behind a page are in library_topic_claims, the documents in library_topic_sources.", "the claims behind a page are in library_topic_claims."),
    ('library_topic', "(sources cited as [s1], [s2]..., listed in `sources`)", ""),
    ('library_topic', "the source documents behind it and the data-model entities it is about", "the data-model entities it is about"),
    ('library_topic_claims', "each with its exact quote copied from the verified document page, the document, the page version the quote comes from and the passage it sits in. Use it when you need provenance: \"where does this fact come from?\". Read the quoted page with library_source.",
     "each with its exact quote."),
]
WITHOUT_SOURCES_PARAMS = [
    ('library_source', 'source', "(from library_topic_sources, library_topic_claims or library_source_search)", "(from library_source_search)"),
    ('library_source', 'around', "(a `wiki_passage` of a claim, or a `passage` of a search hit)", "(a `passage` of a search hit)"),
]


def _without_sources(tools_):
    out = []
    for t_ in tools_:
        if t_.name in ('library_topic_sources', 'library_figure'):
            continue
        t_.description = ' '.join((t_.description or '').split())                    # one space between words, as the replacements are written
        for name, old, new in WITHOUT_SOURCES:
            if name == t_.name:
                t_.description = ' '.join(t_.description.replace(old, new).split())
        for name, prop, old, new in WITHOUT_SOURCES_PARAMS:
            if name == t_.name:
                t_.inputSchema = copy.deepcopy(t_.inputSchema)                        # the schema is shared between requests: never edit it in place
                d = (t_.inputSchema.get('properties', {}).get(prop) or {})
                if d.get('description'):
                    d['description'] = d['description'].replace(old, new)
        out.append(t_)
    return out


async def _filtered_list_tools(req):
    res = await _list_tools(req)
    try:
        r = request_ctx.get().request
        ok, sources, data = await run_in_threadpool(_library_view, r.headers.get('authorization', '')[7:] if r is not None else '')
    except Exception:
        ok, sources, data = False, False, False
    if not data:
        res.root.tools = [t for t in res.root.tools if t.name not in DATA_ONLY]
    if not ok:
        res.root.tools = [t for t in res.root.tools if not t.name.startswith('library_')]
    elif not sources:
        res.root.tools = _without_sources(res.root.tools)
    return res


mcp._mcp_server.request_handlers[mcp_types.ListToolsRequest] = _filtered_list_tools

# the document tools: the same wrapper, so they run as the bearer token and are logged like the others
TITLES.update({'library_collections': 'Knowledge base: list my collections', 'library_context': 'Knowledge base: get passages for a question',
               'library_search': 'Knowledge base: find topics', 'library_topic': 'Knowledge base: read a topic',
               'library_topic_claims': 'Knowledge base: facts of a topic, with quotes', 'library_topic_sources': 'Knowledge base: documents behind a topic',
               'library_traverse': 'Knowledge base: related topics', 'library_source_search': 'Knowledge base: search inside documents',
               'library_source': 'Knowledge base: read a document', 'library_figure': 'Knowledge base: view a figure',
               'library_vocabulary': 'Knowledge base: kinds of topics and links'})
for tool_name, fn in library_agent.LIBRARY.items():
    mcp.tool(name=tool_name, title=TITLES[tool_name], annotations=ToolAnnotations(title=TITLES[tool_name], readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False), structured_output=False)(_with_caller(fn, tool_name))
    if tool_name != 'library_figure':                                 # an image is for agents that read images: Alfred reads the description in the text
        tools.BY_NAME[tool_name] = fn                                 # Alfred calls tools by name through tools.call

for _t in mcp._tool_manager.list_tools():                          # every tool, model and document, once all are registered
    _t.parameters = _slim(_t.parameters)


@mcp.resource('ontology://guide', title='How to use this server', mime_type='text/markdown')
def guide() -> str:
    """The usage guide plus the live agent rules (the same text as the server instructions)."""
    return build_instructions()


@mcp.prompt(title='Ontology: explain a subject')
def explore_model(topic: str) -> str:
    """Explain what the ontology says about a subject."""
    return (f"Using the Curltale tools, explain what the ontology says about: {topic}. Check your access (stated in the server instructions, or get_access), then describe / search, "
            f"then join_path where useful. Cite entity and column names, and flag anything pending confirmation.")


@mcp.prompt(title='Knowledge base: answer a question')
def documents_question(question: str) -> str:
    """Answer a question about what the organisation's documents say (policies, procedures, products, prices)."""
    return (f"Answer from the knowledge base (the company documents), using the Curltale tools: {question}\n\n"
            "Call library_context with the question. If answerable is false, say the documents do not cover it (after one retry with describe or "
            "library_search if the question used a company word); never answer from your own knowledge. If not_in_documents names something, say the "
            "documents do not mention it. answerable true only means the pages are about the question: check that a passage states the fact before giving it (library_topic with a section of the outline reads more of a page), and if none does, say the documents do not state it. Base the answer on the returned passages and pages, "
            "use library_topic_claims for exact quotes and library_source for a missing detail. For the past or what changed, ask with include_history=true; "
            "if earlier_facts_match is set, the documents no longer state it. Cite topics by title, say if sources conflict, and "
            "obey each collection's usage tag: never quote an internal collection to a customer.")


@mcp.prompt(title='Knowledge base and data: apply a rule to the data')
def mixed_question(question: str) -> str:
    """Apply a rule from the documents to the data (eligibility, policies, offers applied to records)."""
    return (f"Answer this question, which needs both a company rule and the data, using the Curltale tools: {question}\n\n"
            "1. Check your access (in the server instructions, or get_access). 2. library_context for the rule and its exact conditions (cite the topic). 3. Use the topic's `model` list for the entities "
            "involved, and describe any condition word whose data meaning is unclear. 4. plan_query ONCE with the question restated with the rule's "
            "conditions and all the entities. 5. ONE SQL statement with query_data. Answer with the rule and its source, the figure and the definitions "
            "used, and say if the data is synthetic.")


@mcp.prompt(title='Data: answer with one query')
def data_question(question: str) -> str:
    """Answer a question about the data with a single SQL statement."""
    return (f"Answer this data question using the Curltale tools: {question}\n\n"
            "Check your access (in the server instructions, or get_access), map each noun to the most specific entity, call plan_query once, write ONE SQL statement (one pre-aggregated subquery per "
            "one-to-many branch), run it with query_data and answer from the result. Do not run several small queries and merge them yourself. "
            "State which definitions you used and that the data is synthetic.")
