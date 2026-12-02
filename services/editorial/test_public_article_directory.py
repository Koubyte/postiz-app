"""Public directory pages, stable cursors, exact lookup and explicit product links."""
import json
from fastapi.testclient import TestClient
from test_owner_api_v2 import _load_app


def test_public_directory_and_details(tmp_path, monkeypatch):
    module = _load_app(tmp_path, monkeypatch)
    body = 'Texte\n\n[produit:guitare-noire]\n[produit:guitare-noire]\n'
    template = {'published': True, 'content': body, 'catalogProductIds': ['guitare-rouge', 'bad/path']}
    with module.store.db() as db:
        for index in range(202):
            slug = f'guide-{index:03d}'
            db.execute('INSERT INTO published VALUES(?, ?, ?)', (slug, slug, json.dumps({**template, 'slug': slug})))
    with TestClient(module.app) as client:
        url = '/editorial/public/articles'
        first = client.get(url, params={'view': 'index'}).json()
        assert len(first['articles']) == 200 and first['version'] == 1
        assert first['nextCursor'] == 'guide-199'
        summary = first['articles'][0]
        assert summary['readingMinutes'] == 1 and len(summary['contentHash']) == 64
        assert 'content' not in summary and summary['catalogProductIds'] == ['guitare-rouge', 'guitare-noire']
        with module.store.db() as db:
            db.execute("DELETE FROM published WHERE slug='guide-000'")
        second = client.get(url, params={'view': 'index', 'after': first['nextCursor']}).json()
        assert [p['slug'] for p in second['articles']] == ['guide-200', 'guide-201']
        assert second['nextCursor'] is None
        assert client.get(url, params={'slug': 'guide-000'}).json() == {'articles': []}
        assert client.get(url, params={'slug': 'guide-201'}).json()['articles'][0]['content'] == body
        assert client.get(url).json()['articles'][0]['content'] == body
