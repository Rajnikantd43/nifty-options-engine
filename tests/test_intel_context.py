from datetime import timedelta
from intel.store import IntelStore, make_record
from tests.test_news_sentiment import NOW
from app.analysis.intel_context import build_context


def test_future_labels_and_articles_are_excluded(tmp_path):
    store = IntelStore(tmp_path)
    before = NOW-timedelta(minutes=3)
    article = make_record('public_news_feeds', 'a', {'headline':'Market update'},
        observed_at=before, collected_at=before, source_time=before, available_at=before)
    store.append(article, now=before)
    label = make_record('news_sentiment', 'label',
        {'article_source':'public_news_feeds','source_record_id':'a','article_id':'public_news_feeds:a',
         'article_revision':article['revision'],'sentiment':'POSITIVE'},
        observed_at=NOW, collected_at=NOW, available_at=NOW)
    store.append(label, now=NOW)
    report = build_context(store, NOW)
    assert len(report['items']) == 1
    assert report['items'][0]['sentiment'] is None
    assert build_context(store, NOW+timedelta(minutes=2))['items'][0]['sentiment']=='POSITIVE'


def test_headline_duplicates_do_not_become_extra_votes(tmp_path):
    store=IntelStore(tmp_path)
    before=NOW-timedelta(minutes=3)
    for rid in ('a','b'):
        store.append(make_record('public_news_feeds',rid,{'headline':'Same headline'},
            observed_at=before,collected_at=before,source_time=before, available_at=before),now=before)
    assert len(build_context(store,NOW)['items']) == 1



def test_index_relevant_news_ranks_first_and_irrelevant_or_repeated_stories_drop(tmp_path):
    store = IntelStore(tmp_path)
    before = NOW - timedelta(minutes=30)
    heads = {'cricket': 'Team wins cricket final', 'aramco1': 'Saudi Aramco headquarters hit in Houthi attack',
             'aramco2': 'Houthi missiles hit Saudi Aramco headquarters', 'wpi': 'Wholesale inflation jumps to 11%',
             'plain': 'Unlabelled market wrap'}
    labels = {'cricket': ('NOT_MARKET', 'LOW', 'cricket'), 'aramco1': ('MARKET_WIDE', 'HIGH', 'aramco hit'),
              'aramco2': ('MARKET_WIDE', 'HIGH', 'houthi strike aramco'), 'wpi': ('MARKET_WIDE', 'MEDIUM', 'wpi')}
    for i, (rid, text) in enumerate(heads.items()):
        t = before + timedelta(minutes=i)                 # 'plain' is the newest
        art = make_record('public_news_feeds', rid, {'headline': text}, observed_at=t, collected_at=t,
                          source_time=t, available_at=t)
        store.append(art, now=t)
        if rid in labels:
            scope, importance, event = labels[rid]
            store.append(make_record('market_news', f'm-{rid}',
                {'article_id': f'public_news_feeds:{rid}', 'article_revision': art['revision'], 'scope': scope,
                 'importance': importance, 'nifty_impact': 'NEGATIVE', 'theme': 'GEOPOLITICS', 'event_key': event},
                observed_at=t, collected_at=t, available_at=t), now=t)
    items = build_context(store, NOW)['items']
    assert [i['record_id'] for i in items] == ['aramco2', 'wpi', 'plain']    # HIGH (newer copy of the story), MEDIUM, unlabelled
    assert items[0]['nifty_impact'] == 'NEGATIVE' and items[2]['nifty_impact'] is None
