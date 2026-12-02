from datetime import date

import pytest

import blog_series
import series_writer
from blog_series import BlogSeries
from publisher import Publisher
from store import Conflict, Store


def product(handle, available=True):
    return {'id': handle, 'group_key': 'guitar:' + handle, 'title': handle, 'available': available}


def setup_series(monkeypatch, path):
    store = Store(path)
    bs = BlogSeries(store, None)
    monkeypatch.setenv('PUBLIC_URL', 'https://postiz.example')
    monkeypatch.setattr(blog_series, 'cover', lambda *args: ({'blog_media': 'image.png'}, 'Photo'))
    return store, bs


def validated(slug):
    return dict(slug=slug, title='Guitare en accordage ouvert', markdown='Un guide documenté.',
                excerpt='Choisir son accordage', category='produits',
                seo_title='Les accordages', seo_description='Choisir un accordage pour le blues')


@pytest.mark.parametrize('mode,expected', [('publish', 'approved'), ('draft', 'review')])
def test_fire_once_then_blog_delivery_with_product_links(monkeypatch, tmp_path, mode, expected):
    store, bs = setup_series(monkeypatch, tmp_path)
    bs.scan([product('a')], date(2026, 12, 1))
    groups = bs.scan([product('a'), product('b')], date(2026, 12, 1))
    with store.db() as db:
        db.execute("UPDATE series_jobs SET status='superseded' WHERE kind='news'")
    monkeypatch.setattr(series_writer, 'write_series_product', lambda generator, p: validated('guide-' + p['id']))
    assert bs.process(groups, mode)
    assert not bs.process(groups, mode)
    with store.db() as db:
        item = store.item(db.execute("SELECT item_id FROM series_jobs WHERE kind='new'").fetchone()[0], db)
        assert item['status'] == expected
        assert bool(item['approval_hash']) == (mode == 'publish')
    publisher = Publisher(store, None)
    publisher.deliver(item['id'])
    publisher.deliver(item['id'])
    if mode == 'publish':
        article, = store.public_articles()
        assert article['slug'] == 'guide-b' and article['catalogProductIds'] == ['b']
        assert article['seoTitle'] == 'Les accordages' and 'sources' not in article
    else:
        assert store.public_articles() == []
    with store.db() as db:
        assert db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0] == 0


def test_unverified_announcement_stays_private_and_recovers(monkeypatch, tmp_path):
    store, bs = setup_series(monkeypatch, tmp_path)
    groups = bs.scan([product('a')], date(2026, 12, 1))
    monkeypatch.setattr(series_writer, 'discover_news', lambda _: [{'kind':'news','sources':[]}])
    bs.process(groups, 'publish')
    assert not store.public_articles()
    with store.db() as db:
        job = db.execute("SELECT * FROM series_jobs WHERE kind='news'").fetchone()
        assert job['status'] == 'pending' and job['attempts'] == 1 and job['issue']
        db.execute("UPDATE series_jobs SET retry_at=0 WHERE kind='news'")
    url = 'https://manufacture.example/nouveaute'
    monkeypatch.setattr(series_writer, 'discover_news', lambda _: [{'kind':'news','title':'Actu','sources':[{'url':url,'published_at':'2026-12-01'}]}])
    monkeypatch.setattr(series_writer, 'write_series_news', lambda *args: validated('annonce'))
    assert bs.process(groups, 'publish')
    with store.db() as db:
        item = store.item(db.execute("SELECT item_id FROM series_jobs WHERE kind='news'").fetchone()[0], db)
        db.execute("UPDATE settings SET value='true' WHERE key='paused'")
    publisher = Publisher(store, None)
    publisher.deliver(item['id'])
    assert not store.public_articles()
    with store.db() as db:
        db.execute("UPDATE settings SET value='false' WHERE key='paused'")
        db.execute("UPDATE items SET content=json_set(content,'$.markdown','modifié') WHERE id=?", (item['id'],))
    with pytest.raises(Conflict, match='version'):
        publisher.deliver(item['id'])
    assert not store.public_articles()
    bs.scan(list(groups.values()), date(2026, 12, 3))
    assert bs.process(groups, 'publish')
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM items").fetchone()[0] == 1
        assert 'inédite' in db.execute("SELECT issue FROM series_jobs WHERE day='2026-12-03'").fetchone()[0]


def test_stock_replaced_if_product_sold_before_writing(monkeypatch, tmp_path):
    store, bs = setup_series(monkeypatch, tmp_path)
    rows = [product(h) for h in 'abcd']
    bs.scan(rows, date(2026, 12, 1))
    groups = bs.scan(rows, date(2026, 12, 2))
    with store.db() as db:
        db.execute("UPDATE series_jobs SET status='superseded' WHERE kind='news'")
        key = db.execute("SELECT family FROM series_jobs WHERE kind='stock' ORDER BY rowid LIMIT 1").fetchone()[0]
    groups[key]['available'] = False
    assert bs.process(groups, 'publish')
    with store.db() as db:
        assert db.execute("SELECT status FROM series_jobs WHERE family=?", (key,)).fetchone()[0] == 'skipped'
        assert db.execute("SELECT count(*) FROM series_jobs WHERE kind='stock' AND status='pending'").fetchone()[0] == 2
