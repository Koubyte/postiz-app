import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import pytest

from blog_series import BlogSeries, article_handles, catalogue
from store import Store


DAY = date(2026, 12, 2)


def candidate(handle, family=None, local=True):
    return {"id": handle, "group_key": "guitar:" + (family or handle), "available": local}


def series(tmp_path):
    return BlogSeries(Store(tmp_path), None)


def jobs(bs, kind):
    with bs.store.db() as db:
        return [tuple(r) for r in db.execute("SELECT family,day FROM series_jobs WHERE kind=? ORDER BY family", (kind,))]


def test_catalogue_reads_single_live_snapshot_and_remembers_unselected_handles(monkeypatch):
    ps = [{"id": "piano-1", "name": "Acme | One", "categorySlug": "pianos-claviers",
           "subcategory": "Pianos Numériques Portables"},
          {"id": "accessoire", "isActive": True}, {"id": "draft", "isActive": False}]
    monkeypatch.setattr("blog_series.public_bytes", lambda *a: json.dumps({"success": True, "products": ps}).encode())
    eligible, visible = catalogue()
    assert [p["id"] for p in eligible] == ["piano-1"]
    assert visible == {"piano-1", "accessoire"}


def test_quiet_paris_day_and_news_cadence_atomic_across_workers(tmp_path):
    bs = series(tmp_path)
    rows = [candidate("a"), candidate("b"), candidate("c"), candidate("supplier", local=False)]
    late_utc = datetime(2026, 12, 2, 22, 59, tzinfo=timezone.utc)
    bs.scan(rows, late_utc)
    assert jobs(bs, "stock") == [] and jobs(bs, "new") == []
    assert jobs(bs, "news") == [(None, "2026-12-02")]
    # Midnight winter Paris is 23:00 UTC. Concurrent snapshots close the day only once.
    with ThreadPoolExecutor(4) as threads:
        list(threads.map(lambda _: bs.scan(list(reversed(rows)), late_utc + timedelta(minutes=1)), range(4)))
    assert len(jobs(bs, "stock")) == 2
    assert all(f != "guitar:supplier" and day == "2026-12-02" for f, day in jobs(bs, "stock"))
    assert len(jobs(bs, "news")) == 1
    bs.scan(rows, DAY + timedelta(days=2))
    assert jobs(bs, "news") == [(None, "2026-12-02"), (None, "2026-12-04")]
    assert len(jobs(bs, "stock")) == 3   # do not recycle stock articles just to fill the second slot
    with pytest.raises(ValueError, match="antérieur"):
        bs.scan(rows, DAY)
    with pytest.raises(ValueError, match="fuseau"):
        bs.scan(rows, datetime(2026, 12, 3))


def test_new_supplier_family_enqueued_once_restock_and_reclassification_are_quiet(tmp_path):
    bs = series(tmp_path)
    bs.scan([candidate("a", local=False), candidate("b")], DAY, {"a", "b", "c"})
    rows = [candidate("a"), candidate("b", "renamed"), candidate("c"), candidate("x", "tour", False), candidate("y", "tour")]
    bs.scan(rows, DAY)
    groups = bs.scan(list(reversed(rows)), DAY)
    assert groups["guitar:b"]["id"] == "b"  # title edit
    assert groups["guitar:tour"]["id"] == "y"   # stock representative for two simultaneous finishes
    assert jobs(bs, "new") == [("guitar:tour", "2026-12-02")]
    bs.scan(rows, DAY + timedelta(days=1))
    assert jobs(bs, "stock") == []  # active day; no second quota


def test_new_finish_aliases_previous_article_across_rewording_and_absence(tmp_path):
    bs = series(tmp_path)
    base = candidate("green", "model1")
    bs.scan([candidate("other"), base], DAY)
    bs.scan([candidate("other"), base, candidate("black", "model1")], DAY)
    assert jobs(bs, "new") == [("guitar:model1", "2026-12-02")]
    with bs.store.db() as db:
        db.execute("UPDATE series_jobs SET item_id='i123',status='written' WHERE family='guitar:model1'")
        assert article_handles(db, "i123") == ["black", "green"]
        db.execute("INSERT INTO published VALUES('guitare','i123',?)",
                   (json.dumps({"content": "Article d'origine", "catalogProductIds": ["black", "green"]}),))
    # Both original finishes get a new label. The previous finish disappears,
    # then a third is added while the only surviving SKU uses the new label.
    bs.scan([candidate("other"), candidate("black", "corrected"), candidate("green", "corrected")], DAY)
    bs.scan([candidate("other"), candidate("black", "corrected")], DAY)
    groups = bs.scan([candidate("other"), candidate("white", "corrected")], DAY)
    assert groups["guitar:model1"]["id"] == "white" and len(jobs(bs, "new")) == 1
    with bs.store.db() as db:
        published = json.loads(db.execute("SELECT body FROM published WHERE item_id='i123'").fetchone()[0])
        assert published["catalogProductIds"] == ["white"] and published["content"] == "Article d'origine"
        assert article_handles(db, "i123") == ["white"]
    bs.scan([candidate("other"), base, candidate("white", "corrected")], DAY + timedelta(days=1))
    assert jobs(bs, "stock") == []


def test_invalid_snapshot_does_not_consume_a_day_or_remove_aliases(tmp_path):
    bs = series(tmp_path)
    bs.scan([candidate("a")], DAY)
    for malformed in ([], [candidate("a"), candidate("a")]):
        with pytest.raises(ValueError):
            bs.scan(malformed, DAY + timedelta(days=1))
    with pytest.raises(ValueError):
        bs.scan([candidate("a")], DAY + timedelta(days=1), published_handles={"b"})
    with bs.store.db() as db:
        assert db.execute("SELECT active FROM series_handles WHERE handle='a'").fetchone()[0] == 1
        assert db.execute("SELECT value FROM settings WHERE key='series_last_day'").fetchone()[0] == "2026-12-02"
