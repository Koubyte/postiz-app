"""Durable, serial blog-only production for new catalogue models and industry news."""
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

from net import public_bytes
from store import PARIS, dumps, now, uid

SHOP_PHOTO = 'https://planetelaser.fr/images/home/forbach-original.webp'
log = logging.getLogger(__name__)


def catalogue():
    from catalog_review_selection import review_candidates
    payload = json.loads(public_bytes(os.environ.get('CATALOGUE_URL', 'https://planetelaser.fr/api/products'), 160 * 1024 * 1024))
    if payload.get('success') is not True or not isinstance(payload.get('products'), list) or not payload['products']:
        raise ValueError('Catalogue incomplet')
    products = payload['products']
    visible = {p['id'] for p in products if isinstance(p, dict) and isinstance(p.get('id'), str)
               and p.get('isActive') is not False}
    return review_candidates(products), visible


def article_handles(db, item_id):
    """Call inside the series article's publication transaction."""
    return [r[0] for r in db.execute(
        'SELECT h.handle FROM series_handles h JOIN series_jobs j ON j.family=h.family '
        'WHERE j.item_id=? AND h.active=1 ORDER BY h.handle', (item_id,)
    )]


def cover(store, job, product):
    from media import _decode
    directory = store.root / 'media'
    directory.mkdir(exist_ok=True)
    custom = product and product.get('thumbnail') and not product.get('image_mask_required')
    url = product['thumbnail'] if custom else SHOP_PHOTO
    if url.startswith('/') and not url.startswith('//'):
        url = 'https://planetelaser.fr' + url
    image = _decode(public_bytes(url))
    image.thumbnail((1200, 1200))
    name = 'article-' + hashlib.sha256(job.encode()).hexdigest()[:32] + '.png'
    path = directory / name
    temporary = path.with_suffix('.tmp')
    image.save(temporary, format='PNG'); temporary.replace(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return ({'media': name, 'blog_media': name, 'hashes': {'media': digest, 'blog_media': digest}},
            product['title'] if custom else 'Le magasin Planète Laser à Forbach')


class BlogSeries:
    def __init__(self, store, generator):
        self.store = store
        self.generator = generator
        with store.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS series_models (family TEXT PRIMARY KEY, first_seen TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS series_jobs (key TEXT PRIMARY KEY, kind TEXT NOT NULL, family TEXT UNIQUE,
                    day TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, item_id TEXT, issue TEXT);
                CREATE TABLE IF NOT EXISTS series_news_sources (url TEXT PRIMARY KEY, job_key TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS series_news_candidates (job_key TEXT NOT NULL, position INTEGER NOT NULL,
                    idea TEXT NOT NULL, rejected INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(job_key, position));
                CREATE TABLE IF NOT EXISTS series_handles (handle TEXT PRIMARY KEY, family TEXT, active INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS series_family_handles ON series_handles(family, active, handle);
                CREATE TABLE IF NOT EXISTS series_family_labels (label TEXT PRIMARY KEY, family TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS series_catalog_additions (day TEXT PRIMARY KEY);
            ''')

    def scan(self, candidates, local_day, published_handles=None):
        """Close a quiet Paris day at its next scan. Keep the first snapshot as a baseline."""
        if isinstance(local_day, datetime):
            if local_day.tzinfo is None:
                raise ValueError('Le relevé doit être daté avec son fuseau horaire.')
            local_day = local_day.astimezone(PARIS).date()
        if not candidates:
            raise ValueError('Aucun modèle dans le catalogue')
        today = local_day.isoformat()
        eligible = {p['id']: p for p in candidates}
        visible = set(eligible if published_handles is None else published_handles)
        if not visible.issuperset(eligible) or len(eligible) != len(candidates):
            raise ValueError('Instantané catalogue incohérent')

        with self.store.db() as db:
            last = db.execute("SELECT value FROM settings WHERE key='series_last_day'").fetchone()
            if last and last[0] > today:
                raise ValueError('Relevé catalogue antérieur au dernier jour traité')
            seen = {r['handle']: r for r in db.execute('SELECT handle,family,active FROM series_handles')}
            known = {r[0] for r in db.execute('SELECT family FROM series_models')}
            labels = dict(db.execute('SELECT label,family FROM series_family_labels'))
            groups, families = self._families(db, eligible, seen, known, labels, today)
            if last and seen:
                new_families = {families[h] for h in eligible.keys() - seen.keys()}
                if new_families:
                    db.execute('INSERT OR IGNORE INTO series_catalog_additions VALUES(?)', (today,))
                    db.executemany("INSERT OR IGNORE INTO series_jobs(key,kind,family,day) VALUES(?,'new',?,?)",
                                   [('model:' + key, key, today) for key in sorted(new_families)])

            changes = set()
            db.executemany('INSERT INTO series_handles(handle) VALUES(?)', [(h,) for h in sorted(visible - seen.keys())])
            rows = []
            for h, family in families.items():
                previous = seen.get(h)
                if previous is None or not previous['active'] or previous['family'] != family:
                    changes.add(family)
                    if previous and previous['family']:
                        changes.add(previous['family'])
                    rows.append((family, h))
            db.executemany('UPDATE series_handles SET family=?,active=1 WHERE handle=?', rows)
            lost = [r for h, r in seen.items() if r['active'] and h not in eligible]
            db.executemany('UPDATE series_handles SET active=0 WHERE handle=?', [(r['handle'],) for r in lost])
            changes.update(r['family'] for r in lost)
            for family in changes:
                public = db.execute('SELECT p.item_id,p.body FROM series_jobs j JOIN published p ON p.item_id=j.item_id '
                                    'WHERE j.family=?', (family,)).fetchone()
                if public:
                    body = json.loads(public['body'])
                    handles = article_handles(db, public['item_id'])
                    if body.get('catalogProductIds') != handles:
                        body.update(catalogProductIds=handles, updatedAt=now())
                        db.execute('UPDATE published SET body=? WHERE item_id=?', (dumps(body), public['item_id']))

            yesterday = (local_day - timedelta(days=1)).isoformat()
            if last and last[0] == yesterday and not db.execute(
                    "SELECT 1 FROM series_catalog_additions WHERE day=? UNION SELECT 1 FROM series_jobs WHERE kind='new' AND day=?",
                    (yesterday,yesterday)).fetchone():
                self._reserve_stock(db, yesterday, groups, known)
            last_news = db.execute("SELECT MAX(day) FROM series_jobs WHERE kind='news'").fetchone()[0]
            if not last_news or (local_day - datetime.fromisoformat(last_news).date()).days >= 2:
                # Older unverified slots should not generate a burst of stale news on recovery.
                db.execute("UPDATE series_jobs SET status='superseded' WHERE kind='news' AND status='pending'")
                db.execute("INSERT OR IGNORE INTO series_jobs(key,kind,day) VALUES(?,'news',?)", ('news:' + today, today))
            db.execute("INSERT OR REPLACE INTO settings VALUES('series_last_day',?)", (today,))
        return groups

    @staticmethod
    def _families(db, eligible, seen, known, labels, today):
        by_label = {}
        for handle, p in eligible.items():
            by_label.setdefault(p['group_key'], []).append(handle)
        groups, families = {}, {}
        for label, handles in sorted(by_label.items()):
            # A correction to the title of a live SKU must not create a second
            # article. Learn its new label so future finishes can attach even if
            # the original SKU later disappears. Keep already distinct families.
            prior = {}
            for h in sorted(handles):
                old = seen.get(h)
                family = old['family'] if old else None
                if family and family.partition(':')[0] == label.partition(':')[0]:
                    prior[h] = family
            canonical = labels.get(label) or (label if label in known else next(iter(prior.values()), label))
            if label not in labels:
                db.execute('INSERT INTO series_family_labels VALUES(?,?)', (label, canonical))
            for h in sorted(handles):
                family = prior.get(h, canonical)
                families[h] = family
                p = eligible[h]
                if family not in groups or (p['available'] and not groups[family]['available']):
                    groups[family] = dict(p, group_key=family)
        db.executemany('INSERT OR IGNORE INTO series_models VALUES(?,?)', [(key, today) for key in groups.keys() - known])
        return groups, families

    @staticmethod
    def _reserve_stock(db, day, groups, known=None):
        slots = db.execute("SELECT COUNT(*), COUNT(CASE WHEN status IN ('pending','written') THEN 1 END) "
                           "FROM series_jobs WHERE kind='stock' AND day=?", (day,)).fetchone()
        count = min(2 - slots[1], 6 - slots[0])
        if count <= 0:
            return
        reserved = {r[0] for r in db.execute('SELECT family FROM series_jobs WHERE family IS NOT NULL')}
        pool = [f for f, p in groups.items() if p['available'] and f not in reserved and (known is None or f in known)]
        pool.sort(key=lambda f: hashlib.sha256((day + f).encode()).hexdigest())
        db.executemany("INSERT INTO series_jobs(key,kind,family,day) VALUES(?,'stock',?,?)",
                       [('model:' + f, f, day) for f in pool[:count]])

    def _news_candidate(self, job_key):
        from generation import GenerationError
        from series_writer import discover_news

        with self.store.db() as db:
            cached = db.execute('SELECT position,idea FROM series_news_candidates WHERE job_key=? AND rejected=0 '
                                'ORDER BY position LIMIT 1', (job_key,)).fetchone()
            if cached:
                return cached['position'], json.loads(cached['idea'])
            used = {r[0] for r in db.execute('SELECT url FROM series_news_sources')}
            rejected = set()
            for row in db.execute('SELECT idea FROM series_news_candidates WHERE job_key=?', (job_key,)):
                rejected.update(s['url'] for s in json.loads(row[0])['sources'])
        ideas = []
        for idea in discover_news(self.generator):
            sources = idea.get('sources') or []
            if (idea.get('kind') == 'news' and any(s.get('published_at') for s in sources)
                    and not ((used | rejected) & {s['url'] for s in sources})):
                ideas.append(idea)
        if not ideas:
            raise GenerationError('Aucune annonce inédite vérifiée.')
        with self.store.db() as db:
            start = db.execute('SELECT COALESCE(MAX(position)+1,0) FROM series_news_candidates WHERE job_key=?',
                               (job_key,)).fetchone()[0]
            db.executemany('INSERT INTO series_news_candidates(job_key,position,idea) VALUES(?,?,?)',
                           [(job_key, start + pos, dumps(idea)) for pos, idea in enumerate(ideas)])
        return start, ideas[0]

    def process(self, groups, mode):
        from generation import GenerationError
        from series_writer import SeriesArticleRejected, write_series_news, write_series_product
        with self.store.db() as db:
            job = db.execute("SELECT * FROM series_jobs WHERE status='pending' AND retry_at<=? ORDER BY CASE kind WHEN 'news' THEN 0 ELSE 1 END, day, rowid LIMIT 1", (time.time(),)).fetchone()
            if not job:
                return False
        key = job['key']
        position = None
        try:
            news_urls = []
            product = groups.get(job['family'])
            if job['kind'] == 'news':
                position, idea = self._news_candidate(key)
                news_urls = [s['url'] for s in idea['sources']]
                content = write_series_news(self.generator, idea)
            else:
                if not product or (job['kind'] == 'stock' and not product['available']):
                    raise GenerationError('Modèle actuellement indisponible pour cette série.')
                content = write_series_product(self.generator, product)
            if content.get('uncertainty'):
                raise GenerationError('Article à vérifier.')
            media, alt = cover(self.store, key, product)
            content['alt'] = alt
            self.finish(job, content, media, news_urls, mode)
        except Exception as exc:
            # Keep failures retryable without monopolising the next writing slot.
            delay = min(86400, 3600 * 2 ** min(job['attempts'], 5))
            reason = str(exc)[:240] if isinstance(exc, GenerationError) else type(exc).__name__
            with self.store.db() as db:
                if position is not None and isinstance(exc, SeriesArticleRejected):
                    db.execute('UPDATE series_news_candidates SET rejected=1 WHERE job_key=? AND position=?',
                               (key, position))
                    if db.execute('SELECT 1 FROM series_news_candidates WHERE job_key=? AND rejected=0', (key,)).fetchone():
                        delay = 15
                replace = job['kind'] == 'stock' and (not product or not product['available'] or job['attempts'] >= 2)
                db.execute('UPDATE series_jobs SET status=?,attempts=attempts+1,retry_at=?,issue=? WHERE key=?',
                           ('skipped' if replace else 'pending', time.time() + delay, reason, key))
                if replace:
                    self._reserve_stock(db, job['day'], groups)
                self.store.event(db, 'Série blog : rédaction différée. ' + reason)
            log.warning('Blog series deferred %s (%s)', key, reason)
        return True

    def finish(self, job, content, media, news_urls, mode):
        with self.store.db() as db:
            if db.execute("SELECT value FROM settings WHERE key='paused'").fetchone()[0]=='true':
                return
            if not db.execute("SELECT 1 FROM series_jobs WHERE key=? AND status='pending'", (job['key'],)).fetchone():
                return
            if db.execute("SELECT 1 FROM items WHERE json_extract(content,'$.slug')=? UNION SELECT 1 FROM published WHERE slug=?", (content['slug'],content['slug'])).fetchone():
                db.execute("UPDATE series_jobs SET status='duplicate' WHERE key=?", (job['key'],))
                return
            item_id = uid()
            due = datetime.now(timezone.utc)
            if mode != 'publish':
                due += timedelta(days=1)
            db.execute("INSERT INTO items(id,week_id,kind,slot,status,content,media,scheduled_at) VALUES(?,?,'blog',0,'review',?,?,?)",
                       (item_id,'series-'+item_id,dumps(content),dumps(media),due.isoformat()))
            db.executemany('INSERT INTO series_news_sources VALUES(?,?)', [(url,job['key']) for url in set(news_urls)])
            db.execute("UPDATE series_jobs SET status='written',item_id=?,issue=NULL WHERE key=?", (item_id,job['key']))
            if mode == 'publish':
                # The owner's standing authorisation only covers this newly generated blog revision.
                item = self.store.item(item_id, db)
                db.execute("UPDATE items SET status='approved',approval_hash=?,approved_by=?,approved_at=? WHERE id=?",
                           (self.store.content_hash(item), 'blog-series-policy', now(), item_id))
            self.store.snapshot(db,self.store.item(item_id,db))
            self.store.event(db,'Série blog : '+content['title'][:140])

    def run(self, stop, mode):
        if mode not in ('draft','publish'):
            return
        groups, next_scan = {}, 0
        while not stop.is_set():
            try:
                if not self.store.paused():
                    if time.monotonic() >= next_scan:
                        rows, handles = catalogue()
                        groups = self.scan(rows, datetime.now(PARIS).date(), handles)
                        next_scan = time.monotonic() + 3600
                    if self.process(groups,mode):
                        stop.wait(10)
                        continue
            except Exception as exc:
                log.warning('Blog series cycle deferred (%s)', type(exc).__name__)
                stop.wait(240)
            stop.wait(60)
