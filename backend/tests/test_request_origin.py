"""Requests that change something come from the app's own pages, and the activity a person sees is the activity of the model."""

from studio import clientinfo, db
from test_users_admin import _admin, _make

SAVE = ('/api/me/password', {'current': 'not-the-password', 'new': 'x'})          # reaches the endpoint (4xx of its own), changes nothing


def _post(client, **headers):
    return client.post(SAVE[0], json=SAVE[1], headers={k.replace('_', '-'): v for k, v in headers.items()})


def _refused(r):
    return r.status_code == 403 and 'come from the app' in r.json()['detail']


def test_another_site_cannot_change_anything(client):
    _admin(client)
    for h in ({'origin': 'https://other.example'}, {'origin': 'null'}, {'origin': 'http://testserver:8080'}, {'origin': 'http://testserver.other.example'}, {'origin': ''},
              {'sec_fetch_site': 'cross-site'}, {'sec_fetch_site': 'same-site'}, {'sec_fetch_site': 'cross-site', 'origin': 'http://testserver'}):
        r = _post(client, **h)
        assert _refused(r), (h, r.status_code)
        assert r.headers['cache-control'] == 'no-store' and r.headers['x-frame-options'] == 'DENY'
    assert _refused(client.post('/api/logout', headers={'origin': 'https://other.example'}))
    assert _refused(client.delete('/api/admin/users/nobody', headers={'origin': 'https://other.example'}))
    assert client.get('/api/me', headers={'origin': 'https://other.example'}).status_code == 200      # still signed in; reading is not concerned


def test_the_app_and_scripts_still_can(client):
    _admin(client)
    for h in ({}, {'origin': 'http://testserver'}, {'origin': 'http://testserver:80'}, {'origin': 'HTTP://TestServer'}, {'sec_fetch_site': 'same-origin'}, {'sec_fetch_site': 'none'},
              {'sec_fetch_site': 'same-origin', 'origin': 'http://localhost:5173'},                     # the development server changes Host
              {'origin': 'https://testserver'},                                                         # a proxy that ends TLS and does not say so
              {'origin': 'http://box.example:18443', 'host': 'box.example:18443'}):
        assert not _refused(_post(client, **h)), h


def test_forwarded_names_count_only_from_a_trusted_proxy(client, monkeypatch):
    _admin(client)
    h = {'origin': 'https://kb.example', 'x_forwarded_host': 'kb.example', 'x_forwarded_proto': 'https'}
    monkeypatch.setattr(clientinfo, 'trusted', lambda ip: False)
    assert _refused(_post(client, **h))
    monkeypatch.setattr(clientinfo, 'trusted', lambda ip: True)
    assert not _refused(_post(client, **h))
    assert _refused(_post(client, **{**h, 'origin': 'http://kb.example'}))                              # the page is not the https one


def test_agents_are_not_concerned(client):
    r = client.post('/mcp', json={}, headers={'origin': 'https://other.example'})
    assert r.status_code == 401                                                                         # asked for its token, as always


def test_people_see_the_history_of_the_model_and_admins_the_rest(client):
    _admin(client)
    _make(client, 'reader-of-history')
    with db.conn() as c:
        vid = c.execute("SELECT id FROM ontology_version WHERE status='published'").fetchone()['id']
        c.execute("INSERT INTO audit_log (username,version_id,action,kind,key) VALUES ('admin',%s,'update','entity','history-marker')", (vid,))
        c.execute("UPDATE app_user SET must_change=false WHERE username='reader-of-history'")
    everything = client.get('/api/audit').json()
    assert any(r['kind'] == 'user' for r in everything) and any(r['key'] == 'history-marker' for r in everything)
    assert client.get('/api/admin/questions').status_code == 200

    client.post('/api/logout')
    assert client.post('/api/login', json={'username': 'reader-of-history', 'password': 'temporary-password-1'}).status_code == 200
    rows = client.get('/api/audit').json()
    assert any(r['key'] == 'history-marker' for r in rows) and all(r['version_id'] for r in rows)
    assert any(r['key'] == 'history-marker' for r in client.get('/api/audit', params={'version': vid}).json())
    assert client.get('/api/admin/questions').status_code == 403
    _admin(client)
