from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import series_writer as series
from generation import Generator, GenerationError
from store import Store, dumps

PRODUCT = {'id': 'yamaha-p145', 'title': 'Yamaha P-145', 'url': 'https://planetelaser.fr/instruments/pianos-claviers/yamaha-p145'}
SOURCE = 'https://maker.example/piano'
EXCERPT = 'The P-145 includes an 88-key weighted keyboard.'
PAGE = {'evidence': EXCERPT, 'title': 'Maker P-145', 'url': SOURCE}
IDEA = {'kind': 'news','title':'Le nouveau piano','sources':[{'url': SOURCE}]}


def writer(monkeypatch, changes=None, dated=False, verdict=None):
    monkeypatch.setattr(series, '_read_source', lambda _candidate: dict(
        PAGE, published_at=datetime.now(timezone.utc).date().isoformat() if dated else '2020-01-01'))
    answer = {'source_matched': True, 'title': 'Choisir le piano P-145', 'excerpt': 'Pour travailler chez soi.',
              'seo_description': 'Découvrez le clavier du Yamaha P-145.', 'seo_title':'Choisir le Yamaha P-145',
              'slug':'annoncer-le-piano', 'tags':['piano','piano'], 'evidence':[{'url':SOURCE,'quote':EXCERPT}]*2,
              'markdown':'## Le clavier\nDes touches lestées.\n## Pour jouer chez soi\nDécouvrez [les pianos](/instruments/pianos-claviers).'}
    answer.update(changes or {})
    def ask(prompt, *, series, documents_only=False):
        assert series is True
        if prompt.startswith('Trouve une à trois'):
            assert not documents_only
            return {'sources': [{'url': SOURCE}]*2}
        assert documents_only and EXCERPT in prompt
        if prompt.startswith('Vérifie indépendamment'):
            assert answer['seo_description'] in prompt
            return dict.fromkeys(series_checks, True) if verdict is None else verdict
        return answer
    series_checks = series.CHECKS
    return SimpleNamespace(ask=ask)


def test_product_uses_stable_slug_and_one_catalogue_embed(monkeypatch):
    draft=series.write_series_product(writer(monkeypatch), PRODUCT, [])
    assert draft['slug']=='guide-yamaha-p145' and draft['category']=='produits'
    assert draft['markdown'].count('[produit:yamaha-p145]')==1
    assert draft['markdown'].count(SOURCE)==1 and len(draft['sources'])==1 and draft['tags']==['piano']


def test_news_requires_a_publication_date_in_a_source_used(monkeypatch):
    with pytest.raises(GenerationError,match='récente'):
        series.write_series_news(writer(monkeypatch), IDEA, [])
    draft=series.write_series_news(writer(monkeypatch,dated=True), IDEA, [])
    assert draft['category']=='actualites' and '[produit:' not in draft['markdown']
    assert datetime.now(timezone.utc).date().isoformat() in draft['markdown']


@pytest.mark.parametrize('bad_update', [
    {'source_matched':False}, {'title':'Notre test du P-145'}, {'evidence':[{'url':SOURCE,'quote':'Unrelated passage'}]},
    {'evidence':[]}, {'markdown':'## Conseils\nTexte.\n## Lecture\n[Contenu inventé](/blog/faux).'},
    {'markdown':'## Conseils\nOn a testé cet instrument.\n## Clavier\nTexte.'}
])
def test_unqualified_evidence_or_review_is_rejected(monkeypatch,bad_update):
    with pytest.raises(GenerationError):
        series.write_series_product(writer(monkeypatch,bad_update), PRODUCT, [])


def test_old_bridge_cannot_silently_substitute_its_default(monkeypatch):
    gen=Generator(SimpleNamespace(get_rules=lambda:{}))
    def old_bridge(path,payload,timeout):
        assert payload['editorial_profile']=='series-terra-max' and timeout>200
        return {'model':'codex','choices':[{'message':{'content':'{}'}}]}
    monkeypatch.setattr(gen,'bridge',old_bridge)
    with pytest.raises(GenerationError,match='Terra max'):
        gen.ask('Rédaction', series=True)


def test_product_links_only_to_related_published_guides(monkeypatch, tmp_path):
    store = Store(tmp_path)
    with store.db() as db:
        db.executemany('INSERT INTO published VALUES (?, ?, ?)', [
            ('pianos-yamaha','piano-article',dumps({'title':'Les pianos Yamaha'})),
            ('pedales-de-guitare','guitare-article',dumps({'title':'Les pédales de guitare'})),
        ])
    body = '## Clavier\nLe modèle.\n## Choix\nLire [notre guide](/blog/pianos-yamaha).'
    gen = writer(monkeypatch, {'markdown':body})
    gen.store = store
    assert '/blog/pianos-yamaha' in series.write_series_product(gen, PRODUCT)['markdown']
    gen = writer(monkeypatch, {'markdown':body.replace('pianos-yamaha','pedales-de-guitare')})
    gen.store = store
    with pytest.raises(GenerationError, match='Lien éditorial'):
        series.write_series_product(gen, PRODUCT)


def test_model_code_must_be_found_in_at_least_one_used_source(monkeypatch):
    with pytest.raises(GenerationError, match='référence du modèle'):
        series.write_series_product(writer(monkeypatch), dict(PRODUCT, title='Yamaha | P-145BT | Noir', brand='Yamaha'), [])


@pytest.mark.parametrize('bad_check', list(series.CHECKS))
def test_publication_requires_every_independent_check(monkeypatch, bad_check):
    verdict = dict.fromkeys(series.CHECKS, True)
    verdict[bad_check] = False
    with pytest.raises(GenerationError, match='indépendant'):
        series.write_series_product(writer(monkeypatch, verdict=verdict), PRODUCT, [])


def test_news_series_searches_live_then_summarizes_the_fetched_pages(monkeypatch, tmp_path):
    import watch
    idea = dict(IDEA, angle='Piano de scène', reason='Un lancement musical pertinent', product_query='Piano X')
    store = Store(tmp_path)
    modes = []
    def ask(prompt, *, series, documents_only=False):
        assert series
        modes.append(documents_only)
        return {'ideas': [idea]}
    monkeypatch.setattr(watch, '_read_source', lambda _: dict(PAGE, published_at=datetime.now(timezone.utc).date().isoformat()))
    ideas = series.discover_news(SimpleNamespace(store=store, ask=ask))
    assert ideas and modes == [False, True]


@pytest.mark.parametrize('second_pass', ['approved', 'rejected', 'offline'])
def test_one_private_revision_and_full_independent_review(monkeypatch, second_pass):
    original = writer(monkeypatch, dated=True)
    fetch = series._read_source
    calls, reads = [], []
    def fetched(candidate):
        reads.append(candidate['url'])
        return fetch(candidate)
    monkeypatch.setattr(series, '_read_source', fetched)
    feedback = 'Retirer la mention non sourcée du piano droit.'
    approved = 'Les documents décrivent le clavier.'
    def ask(prompt, **options):
        assert options == {'series': True, 'documents_only': True}
        if 'Corrige UNE FOIS' in prompt:
            calls.append('correction')
            assert feedback in prompt and 'piano droit' in prompt and EXCERPT in prompt
            revised = dict(original.ask(prompt, **options))
            revised['markdown'] += '\n\n' + approved
            return revised
        if prompt.startswith('Vérifie indépendamment'):
            calls.append('contrôle')
            if calls.count('contrôle') == 2:
                assert approved in prompt and feedback not in prompt
                if second_pass == 'offline':
                    raise GenerationError('Accès temporairement indisponible')
            verdict = dict.fromkeys(series.CHECKS, True)
            if calls.count('contrôle') == 1 or second_pass == 'rejected':
                verdict.update(all_claims_supported=False, reason=feedback)
            return verdict
        calls.append('rédaction')
        draft = original.ask(prompt, **options)
        return dict(draft, markdown=draft['markdown']+'\n\nLe piano droit.')
    agent = SimpleNamespace(ask=ask)
    if second_pass == 'approved':
        result = series.write_series_news(agent, IDEA, [])
        assert approved in result['markdown'] and feedback not in dumps(result) and 'piano droit' not in result['markdown']
    elif second_pass == 'rejected':
        with pytest.raises(series.SeriesArticleRejected) as rejected:
            series.write_series_news(agent, IDEA, [])
        assert feedback in rejected.value.feedback and feedback not in str(rejected.value)
    else:
        with pytest.raises(GenerationError) as offline:
            series.write_series_news(agent, IDEA, [])
        assert not isinstance(offline.value, series.SeriesArticleRejected)
    assert calls == ['rédaction','contrôle','correction','contrôle'] and reads == [SOURCE]


def test_rewrite_of_unmatched_quote_still_requires_independent_review(monkeypatch):
    agent = writer(monkeypatch, dated=True)
    original = agent.ask
    calls = []
    def ask(prompt, **options):
        answer = original(prompt, **options)
        if 'Corrige UNE FOIS' in prompt:
            calls.append('correction')
            assert 'justificatif' in prompt
        elif prompt.startswith('Vérifie indépendamment'):
            calls.append('contrôle')
        else:
            calls.append('rédaction')
            answer = dict(answer, evidence=[{'url':SOURCE,'quote':'Un extrait jamais publié.'}])
        return answer
    agent.ask = ask
    assert series.write_series_news(agent, IDEA, [])['sources'][0]['url'] == SOURCE
    assert calls == ['rédaction','correction','contrôle']
