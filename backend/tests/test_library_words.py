"""Word search (decision record 0000, decision 11): BM25 in plain SQL, in each collection's language, with statistics per collection."""
import pytest
from studio import db, embeddings
from studio.library import index, words
from test_library_access import world, _as, _admin, MARK_A, MARK_B   # noqa: F401
from test_library_storage_jobs import _upload
from test_library_ingest import _run, fake_embed

DOCS = {
    'refunds.md': b'# Refunds\n\nA yearly plan is refunded within thirty days. Refunds are paid to the card used.',
    'codes.md': b'# Reason codes\n\nReason code RC-03 covers a duplicate charge. Reason code RC-04 covers a missed cancellation.',
    'plans.md': b'# Plans\n\nThe plan includes seats. The plan includes support. The plan includes storage.',
    'seats.md': b'# Seats\n\nEvery plan has seats; seats can be added at any time.',
}


def _search(client, a, q):
    return [p['source'] for p in client.get(f'/api/library/collections/{a}/search', params={'q': q}).json()['passages']]


@pytest.fixture
def loaded(client, world):
    a = world['a']['id']
    _as(client, 'ann')
    for name, body in DOCS.items():
        _upload(client, a, name, body)
    _run()
    return a


def test_words_are_stemmed_and_stopwords_ignored_in_the_collections_language(client, loaded):
    assert _search(client, loaded, 'refund')[0] == 'refunds.md'                          # 'refunds' in the passage, 'refund' in the question
    assert _search(client, loaded, 'how are the refunds paid?')[0] == 'refunds.md'      # every word counts, stopwords do not
    with db.conn() as c:
        assert words.language(c, loaded) == 'english'
        assert words.lexemes(c, 'english', 'What are the refunds of RC-03?') == ['refund', 'rc', '-03', 'rc03']
        assert words.codes('RC-03, SERVICE_ROLE, gpt-4.1-mini, v0.4.1, e-mail and 2026-03-01.') == 'rc03 servicerole gpt41mini v041'


def test_a_whole_code_outranks_its_parts_and_rare_words_count_more(client, loaded):
    assert _search(client, loaded, 'RC-03')[0] == 'codes.md'
    with db.conn() as c:
        frm, where = words.CURRENT['source']
        top = words.bm25(c, loaded, 'source', frm, 'WHERE ' + where, (loaded,), 'plan seats', 10)
        names = {r['id']: r['name'] for r in c.execute('SELECT x.id, s.name FROM library.source_chunk x JOIN library.source s ON s.id=x.source_id WHERE x.collection_id=%s', (loaded,)).fetchall()}
    assert names[top[0][0]] == 'seats.md'                         # 'seats' is rarer than 'plan', and seats.md says it twice


def test_statistics_count_each_collection_alone_and_follow_new_passages(client, world, loaded):
    with db.conn() as c:
        n, avg = words.stats(c, loaded, 'source')
        assert n == 4 and avg > 5
        assert {r['lexeme'] for r in c.execute("SELECT lexeme FROM library.word_df WHERE collection_id=%s AND layer='source'", (loaded,)).fetchall()} >= {'refund', 'rc03', 'seat'}
        c.execute("UPDATE library.word_stat SET built_at = now() - interval '1 minute' WHERE collection_id=%s", (loaded,))
    _upload(client, loaded, 'more.md', b'# Invoices\n\nInvoices are issued monthly.')
    _run()
    with db.conn() as c:
        assert words.stats(c, loaded, 'source')[0] == 5                                 # the new passage marked the statistics for a rebuild
        assert not c.execute('SELECT 1 FROM library.word_df WHERE collection_id=%s', (world['b']['id'],)).fetchone()       # nothing of collection A in B's


def test_a_collection_in_another_language_is_reindexed_in_it(client, world, loaded):
    _as(client, 'ann')
    assert client.patch(f'/api/library/collections/{loaded}', json={'language': 'klingon'}).status_code == 422
    with db.conn() as c:
        c.execute("UPDATE library.collection SET language='simple' WHERE id=%s", (loaded,))
    assert words.reindex(loaded) == 4
    with db.conn() as c:
        assert c.execute('SELECT indexed_language FROM library.collection WHERE id=%s', (loaded,)).fetchone()['indexed_language'] == 'simple'
        assert {r['tsv_lang'] for r in c.execute('SELECT tsv_lang FROM library.source_chunk WHERE collection_id=%s', (loaded,)).fetchall()} == {'simple'}
        c.execute("UPDATE library.word_stat SET built_at = now() - interval '1 hour' WHERE collection_id=%s", (loaded,))
    assert _search(client, loaded, 'refund') == []                                       # simple: no stemming
    assert _search(client, loaded, 'refunds')[0] == 'refunds.md'
    assert words.reindex_all() == 0                                                      # nothing left in another language


def test_passages_are_embedded_with_their_place(client, world, monkeypatch):
    seen = []
    monkeypatch.setattr(embeddings, 'available', lambda: True)
    monkeypatch.setattr(embeddings, 'embed', lambda texts: (seen.extend(texts), fake_embed(texts))[1])
    monkeypatch.setattr(embeddings, 'embed_query', lambda q: fake_embed([q])[0])
    a = world['a']['id']
    _as(client, 'ann'); _upload(client, a, 'refunds.md', b'# Refund policy\n\n## Yearly plans\n\nRefunded within thirty days.')
    _run()
    assert any(t.startswith('Refund policy > Yearly plans\n\nRefunded within thirty days') or t.startswith('refunds > ') or 'Yearly plans\n\n' in t for t in seen)
    with db.conn() as c:
        assert {r['embedded_as'] for r in c.execute('SELECT embedded_as FROM library.source_chunk WHERE collection_id=%s', (a,)).fetchall()} == {index.EMBEDDED_AS}
        c.execute('UPDATE library.source_chunk SET embedded_as=NULL WHERE collection_id=%s', (a,))                   # made the old way: made again
    assert [t for _, t in index.stale_rows('library.source_chunk', 10)]
    assert index.place_text('Refund policy', ['Refund policy', 'Yearly plans'], 'x') == 'Refund policy > Yearly plans\n\nx'
    assert index.place_text('', [], 'x') == 'x'


def test_the_word_check_counts_words_so_long_and_two_part_questions_pass():
    need = 2
    assert words.about_collection((2, 14), need)          # a long question: two of its many words are the documents'
    assert words.about_collection((1, 1), need)           # a one-word question: its only word is there
    assert not words.about_collection((1, 6), need)       # one everyday word in common is not enough
    assert not words.about_collection((0, 3), need)
    assert words.about_collection(None, need) and words.about_collection((0, 3), 0)    # no meaningful word, or the check off: not decided here


def test_found_words_counts_the_questions_words_in_the_collection(client, loaded):
    assert words.found_words(loaded, 'refunds', layer='source') == (1, 1)
    assert words.found_words(loaded, 'My company bought the yearly plan through a reseller in Germany: can we get a refund?', layer='source')[0] >= 3
    assert words.found_words(loaded, 'what is the weather tomorrow', layer='source') == (0, 2)
    assert words.found_words(loaded, 'the and of', layer='source') is None



def test_passages_are_cut_again_when_their_size_changes(client, world, monkeypatch):
    """One value sets the passage size (EMBEDDING_MAX_TOKENS: passages are 3/4 of it) and the reranker reads each passage whole: a change re-cuts
    every collection once, and the back-fill embeds the new passages."""
    from studio import config
    from studio.library import chunking, pipeline
    a = world['a']['id']
    _as(client, 'ann')
    _upload(client, a, 'long.md', ('# Handbook\n\n' + '\n\n'.join(f'Rule {i}: the request form {i} is answered within {i + 2} working days by the desk.' for i in range(30))).encode())
    _run()
    with db.conn() as c:
        before = c.execute('SELECT count(*) AS n FROM library.source_chunk WHERE collection_id=%s', (a,)).fetchone()['n']
        assert c.execute('SELECT chunked_as FROM library.collection WHERE id=%s', (a,)).fetchone()['chunked_as'] == chunking.rule()   # recorded at creation
    index.recut_all()                                                                    # world's collections may predate the column: cut once
    assert index.recut_all() == 0                                                        # nothing left at another size
    monkeypatch.setattr(config, 'EMBEDDING_MAX_TOKENS', 100)                             # an administrator wants smaller passages: 75 tokens
    monkeypatch.setattr(embeddings, 'available', lambda: True)
    monkeypatch.setattr(embeddings, 'embed', fake_embed)
    monkeypatch.setattr(embeddings, 'embed_query', lambda q: fake_embed([q])[0])
    assert index.recut_all() > 0
    with db.conn() as c:
        rows = c.execute('SELECT text, tokens, embedding IS NULL AS bare FROM library.source_chunk WHERE collection_id=%s', (a,)).fetchall()
        assert len(rows) > before and all(r['tokens'] <= 75 for r in rows) and all(r['bare'] for r in rows)       # smaller, and waiting for the back-fill
        assert c.execute('SELECT chunked_as FROM library.collection WHERE id=%s', (a,)).fetchone()['chunked_as'] == '75 tokens, overlap 1/8, rule 1'
        c.execute("UPDATE library.word_stat SET built_at = now() - interval '1 hour' WHERE collection_id=%s", (a,))
    assert pipeline.backfill_embeddings(1000) == len(rows)
    assert 'Rule 29: the request form 29' in ' '.join(p['text'] for p in client.get(f'/api/library/collections/{a}/search', params={'q': 'request form 29'}).json()['passages'])
    assert index.recut_all() == 0


def test_source_text_and_pages_are_cut_by_one_rule_with_overlap(client, world):
    """Source text, source wikis and topic pages are stages of the same text: one cutter, one size, the same overlap."""
    from studio.library import chunking
    a = world['a']['id']
    _as(client, 'ann')
    body = '# Handbook\n\n' + '\n\n'.join(f'Rule {i}: the request form {i} is answered within {i + 2} working days by the desk.' for i in range(40))
    sid = _upload(client, a, 'long.md', body.encode()).json()['id']
    _run()
    with db.conn() as c:
        c.execute("INSERT INTO library.wiki_version (collection_id, source_id, version, markdown, origin) VALUES (%s,%s,7,%s,'edited')", (a, sid, body))
    index.index_wiki(a, sid, 7, body)
    with db.conn() as c:
        src = [r['text'] for r in c.execute('SELECT text FROM library.source_chunk WHERE source_id=%s ORDER BY idx', (sid,)).fetchall()]
        wik = [r['text'] for r in c.execute('SELECT text FROM library.wiki_chunk WHERE source_id=%s AND version=7 ORDER BY idx', (sid,)).fetchall()]
    assert len(wik) >= 2 and len(wik) == len(src)
    assert all(w.split('\n\n')[-1] in nxt for w, nxt in zip(wik, wik[1:]))          # each passage's last paragraph opens the next one
    assert chunking.rule().endswith(f'overlap 1/{chunking.OVERLAP}, rule {chunking.RULE}')


def test_the_language_choices_are_the_databases_own(client, world):
    from studio import settings
    have = words.configs()
    assert 'catalan' in have and 'italian' in have                                     # PostgreSQL has more than the 15 once listed by hand
    _as(client, 'ann')
    assert client.get('/api/library/collections').json()['languages'] == have           # the collection form's choices
    _admin(client)
    spec = next(s for s in client.get('/api/admin/settings').json()['settings'] if s['name'] == 'LIBRARY_LANGUAGE')
    assert spec['options'] == have                                                     # and the Settings page's
    settings.put('LIBRARY_LANGUAGE', 'catalan', 't')
    assert words.default_language() == 'catalan'
    with pytest.raises(settings.SettingError):
        settings.put('LIBRARY_LANGUAGE', 'klingon', 't')
    settings.put('LIBRARY_LANGUAGE', 'english', 't')
