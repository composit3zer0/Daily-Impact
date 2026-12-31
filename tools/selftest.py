"""Offline self-tests for the Daily Impact pipeline (no network, no API calls).

Run:  python3 tools/selftest.py
The self-repair workflow runs this before merging any automatic fix, so keep it
fast and deterministic. Exit code 0 = all tests passed.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import traceback
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import claude_llm            # noqa: E402
import essential_reading as er  # noqa: E402
import generate_report as gr     # noqa: E402

NOW = datetime(2026, 11, 8, 1, 0, tzinfo=timezone.utc)
RESULTS = []


def test(fn):
    try:
        fn()
        RESULTS.append((fn.__name__, None))
    except Exception:  # noqa: BLE001
        RESULTS.append((fn.__name__, traceback.format_exc()))
    return fn


def page(sections=gr.REQUIRED_SECTIONS, closed=True):
    body = ''.join(f'<div class="card"><div class="section-header">{s}</div><p>{"text " * 300}</p></div>'
                   for s in sections)
    html = f'<!DOCTYPE html><html><head><title>t</title></head><body><div class="page">{body}</div>'
    return html + ('</body></html>' if closed else '')


# ----------------------------------------------------------------- briefing

@test
def briefing_complete_page_passes():
    assert gr.completeness_problems(page()) == []


@test
def briefing_cut_off_page_is_rejected():
    probs = gr.completeness_problems(page(sections=['News', 'Editorial'], closed=False))
    assert any('</html>' in p for p in probs), probs
    assert any('Dhamma Corner' in p for p in probs) and any('Personal Reflection' in p for p in probs), probs


@test
def briefing_preamble_is_stripped():
    assert gr.extract_html('Here you go:\n' + page()).startswith('<!DOCTYPE html>')


@test
def briefing_retries_once_then_refuses_to_publish():
    calls = []
    real = claude_llm.ask
    claude_llm.ask = lambda prompt, **kw: calls.append(prompt) or page(sections=['News'], closed=False)
    try:
        try:
            gr.generate_briefing(NOW, 'system')
            raise AssertionError('incomplete briefing was accepted')
        except SystemExit as e:
            assert 'not publishing' in str(e)
        assert len(calls) == 2 and 'rejected' in calls[1]
    finally:
        claude_llm.ask = real


# ------------------------------------------------------------ news freshness

BKK_NOW = datetime(2026, 11, 18, 7, 50, tzinfo=gr.BANGKOK)


def news_page(stories, label=None):
    """A complete page whose News section holds the given (title, published, kind) stories."""
    def story(title, published, kind, url=None):
        date = ('' if published is None else
                f'<div class="story-date" data-published="{published}" data-kind="{kind}">Published</div>')
        url = url or 'https://example.com/news/' + re.sub(r'\W+', '-', title.lower())
        return (f'<div class="story"><div class="story-title">{title}</div>{date}'
                f'<div class="story-summary">{"text " * 20}</div>'
                f'<div class="story-source"><a href="{url}" target="_blank">Example</a></div></div>')
    news = (f'<div class="card"><div class="section-header">News</div><div class="news-scroll">'
            + (f'<div class="subsection-label">{label}</div>' if label else '')
            + ''.join(story(*s) for s in stories) + '</div></div>')
    p = page()
    return p.replace('<div class="card"><div class="section-header">News</div><p>' + 'text ' * 300 + '</p></div>', news)


def titles(report):
    return [s['title'] for s in gr.news_stories(report)]


@test
def news_freshness_limits_market_24h_other_48h():
    h = lambda n: (BKK_NOW - timedelta(hours=n)).isoformat()
    report = news_page([('Market fresh', h(20), 'market'), ('Market stale', h(30), 'market'),
                        ('General fresh', h(30), 'general'), ('General stale', h(50), 'general'),
                        ('Undated', None, None), ('Unlabelled', h(30), ''),
                        ('Far future', (BKK_NOW + timedelta(days=2)).isoformat(), 'general'),
                        ('UTC stamp', '2026-11-17T12:00:00Z', 'general')])
    assert len(gr.news_stories(report)) == 8
    stale = {st['title'] for st, _ in gr.stale_news(report, BKK_NOW)}
    assert stale == {'Market stale', 'General stale', 'Undated', 'Unlabelled', 'Far future'}, stale
    out = gr.finish_briefing(report, BKK_NOW)
    assert titles(out) == ['Market fresh', 'General fresh', 'UTC stamp'], titles(out)
    assert gr.completeness_problems(out) == [] and out.count('<div') == out.count('</div')
    assert '.story-date' in out, 'date line style not added'


@test
def news_all_stale_leaves_a_note_not_a_blank_section():
    out = gr.finish_briefing(news_page([('Old', '2026-02-26T10:00+07:00', 'general')], label='Southeast Asia'),
                             BKK_NOW)
    assert 'freshness rules' in out and 'Southeast Asia' not in out and 'Old' not in titles(out)
    assert gr.completeness_problems(out) == []


@test
def briefing_retries_stale_news_then_publishes_without_it():
    calls = []
    stale_page = news_page([('Fresh', (BKK_NOW - timedelta(hours=2)).isoformat(), 'general'),
                            ('Nine months old', '2026-02-26T10:00+07:00', 'general')])
    real = claude_llm.ask
    claude_llm.ask = lambda prompt, **kw: calls.append(prompt) or stale_page
    try:
        out = gr.generate_briefing(BKK_NOW, 'system')
        assert len(calls) == 2 and 'Nine months old' in calls[1] and 'freshness' in calls[1]
        assert 'within the last 24 hours' in calls[0] and 'data-published' in calls[0]
        assert titles(out) == ['Fresh']
    finally:
        claude_llm.ask = real



@test
def briefing_with_too_few_fresh_stories_retries_and_keeps_the_fuller_one():
    h = lambda n: (BKK_NOW - timedelta(hours=n)).isoformat()
    thin = news_page([('A', h(30), 'general'), ('B', h(10), 'general')])
    full = news_page([(f'S{i}', h(i + 1), 'general') for i in range(6)])
    for second, want in ((full, 6), (news_page([('C', h(5), 'general')]), 2)):
        calls, pages = [], [thin, second]
        real = claude_llm.ask
        claude_llm.ask = lambda prompt, **kw: calls.append(prompt) or pages[len(calls) - 1]
        try:
            out = gr.generate_briefing(BKK_NOW, 'system')
            assert len(calls) == 2 and 'only 2 News stories' in calls[1], calls[1:]
            assert 'Do not include anything older' in calls[1]
            assert len(titles(out)) == want, titles(out)
        finally:
            claude_llm.ask = real
    # A briefing that already has enough fresh stories is not retried.
    calls = []
    real = claude_llm.ask
    claude_llm.ask = lambda prompt, **kw: calls.append(prompt) or full
    try:
        gr.generate_briefing(BKK_NOW, 'system')
        assert len(calls) == 1
    finally:
        claude_llm.ask = real


@test
def briefing_with_search_page_links_is_retried_once():
    h = lambda n: (BKK_NOW - timedelta(hours=n)).isoformat()
    g = 'https://news.google.com/search?q=Story+2026'
    searchy = news_page([(f'S{i}', h(i + 1), 'general', g) for i in range(6)])
    good = news_page([(f'S{i}', h(i + 1), 'general') for i in range(6)])
    assert len(gr.search_links(searchy)) == 6 and gr.search_links(good) == []
    for second, want_links in ((good, 0), (searchy, 6)):
        calls, pages = [], [searchy, second]
        real = claude_llm.ask
        claude_llm.ask = lambda prompt, **kw: calls.append(prompt) or pages[len(calls) - 1]
        try:
            out = gr.generate_briefing(BKK_NOW, 'system')
            assert len(calls) == 2 and 'search page' in calls[1], calls[1:]
            assert 'news.google.com/search' in calls[0]          # the rule is in the first prompt too
            assert len(gr.search_links(out)) == want_links and len(titles(out)) == 6
        finally:
            claude_llm.ask = real


@test
def news_story_whose_web_address_is_older_than_its_date_is_stale():
    u = gr.url_date
    assert u('https://www.sciencedaily.com/releases/2026/11/261130075014.htm') == (datetime(2026, 11, 30).date(), True)
    assert u('https://www.abc.net.au/news/2026-12-07/asx/107467882') == (datetime(2026, 12, 7).date(), True)
    assert u('https://example.com/2026/11/slug') == (datetime(2026, 11, 30).date(), False)
    assert u('https://www.nationthailand.com/news/politics/40074354') is None
    assert u('https://site.com/a?id=20261101') is None                  # query strings are ignored
    h = lambda n: (BKK_NOW - timedelta(hours=n)).isoformat()
    report = news_page([
        ('Relabelled', h(20), 'general', 'https://www.sciencedaily.com/releases/2026/11/261110075014.htm'),
        ('Month only', h(20), 'general', 'https://example.com/2026/10/slug'),
        ('Same day', h(20), 'general', 'https://example.com/2026/11/17/slug'),
        ('Yesterday in URL', h(5), 'general', 'https://example.com/2026/11/17/other'),   # time-zone slack
        ('No date in URL', h(20), 'general', 'https://example.com/news/123')])
    stale = {st['title']: why for st, why in gr.stale_news(report, BKK_NOW)}
    assert set(stale) == {'Relabelled', 'Month only'}, stale
    assert 'web address' in stale['Relabelled']
    assert titles(gr.finish_briefing(report, BKK_NOW)) == ['Same day', 'Yesterday in URL', 'No date in URL']

@test
def reading_age_limit_is_three_months():
    assert er.MAX_AGE_DAYS == 90


# --------------------------------------------------------------- reading

@test
def article_checks_parse_dates_and_paywalls():
    from bs4 import BeautifulSoup
    h = ('<html><head><script type="application/ld+json">{"@graph":[{"datePublished":'
         '"2026-11-01T08:00:00+07:00","isAccessibleForFree":"False"}]}</script></head><body></body></html>')
    soup = BeautifulSoup(h, 'html.parser')
    d, src = er.extract_published(soup)
    assert d == datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc) and src == 'json-ld'
    assert er.detect_paywall(soup, h)


@test
def focus_keywords_match_conditions_not_lookalikes():
    cfg = er.load_json(er.SOURCES_FILE, {})
    spec = er.load_focus(cfg)[3]
    assert er.focus_topics(spec, 'Adults with ADHD at work') == ['ADHD']
    assert er.focus_topics(spec, 'Veterans living with C-PTSD') == ['PTSD']
    assert er.focus_topics(spec, 'Mania for crypto') == []


@test
def reading_pipeline_end_to_end_with_stub_claude():
    tmp = tempfile.mkdtemp()
    saved = (er.HERE, er.HISTORY_FILE, er.fetch_feed, er.HTTP.get, claude_llm.ask)
    try:
        er.HISTORY_FILE = os.path.join(tmp, 'reading_history.json')
        er.HERE = tmp
        with open(er.HISTORY_FILE, 'w') as f:
            json.dump([], f)

        def fake_feed(url, now=None):
            slug = re.sub(r'\W+', '-', url)[-30:]
            title = 'New thinking on ADHD' if 'adhd' in url else 'Article'
            return [{'title': f'{title} {i} {slug}', 'url': f'https://{er.domain_of(url)}/a/{slug}-{i}',
                     'published': NOW - timedelta(days=i + 1), 'summary': 'teaser'} for i in range(2)], None

        class R:
            def __init__(self, url):
                self.url, self.status_code = url, 200
                self.text = ('<html><head><meta property="og:title" content="T"><script type="application/'
                             'ld+json">{"datePublished":"2026-11-06T00:00:00Z"}</script></head><body><article><p>'
                             + 'word ' * 2400 + '</p></article></body></html>')

        def fake_ask(prompt, schema=None, **kw):
            if 'Step 1 of 2' in prompt:
                out, taken = {}, set()
                for n in range(1, 8):
                    block = prompt.split(f'## Category {n}:')[1].split('## Category')[0]
                    ids = [i for i in re.findall(r'^(F\d+) \|', block, re.M) if i not in taken][:3]
                    taken.update(ids)
                    out[str(n)] = ids
                return out
            if 'Step 2 of 2' in prompt:
                out = {}
                for n in schema['required']:
                    block = prompt.split(f'## Category {n}:')[1].split('## Category')[0]
                    ids = re.findall(r'^### ([FS]\d+) \|', block, re.M)
                    out[n] = {'id': ids[0], 'summary': ' '.join(['insight'] * 100)} if ids else {'id': None, 'reason': 'none'}
                return out
            return {'urls': []}

        er.fetch_feed, er.HTTP.get, claude_llm.ask = fake_feed, lambda url, **kw: R(url), fake_ask
        out = er.add_essential_reading(page(), NOW)
        sec = out[out.index("Today's Essential Reading"):]
        assert out.index("Today's Essential Reading") < out.index('Personal Reflection'), 'section misplaced'
        assert sec.count('<a href') == 7, f"expected 7 picks, got {sec.count('<a href')}"
        hist = json.load(open(er.HISTORY_FILE))
        assert len(hist) == 7 and len({h['url'] for h in hist}) == 7, 'picks must be unique'
        assert any(h['focus'] for h in hist if h['category'] == 3), 'category 3 must be a focus pick'
    finally:
        er.HERE, er.HISTORY_FILE, er.fetch_feed, er.HTTP.get, claude_llm.ask = saved
        shutil.rmtree(tmp, ignore_errors=True)


@test
def reading_rescue_round_fills_a_category_claude_left_empty():
    tmp = tempfile.mkdtemp()
    saved = (er.HERE, er.HISTORY_FILE, er.fetch_feed, er.HTTP.get, claude_llm.ask)
    try:
        er.HISTORY_FILE = os.path.join(tmp, 'reading_history.json')
        er.HERE = tmp
        with open(er.HISTORY_FILE, 'w') as f:
            json.dump([], f)

        def fake_feed(url, now=None):
            slug = re.sub(r'\W+', '-', url)[-30:]
            title = 'New thinking on ADHD' if 'adhd' in url else 'Article'
            return [{'title': f'{title} {i} {slug}', 'url': f'https://{er.domain_of(url)}/a/{slug}-{i}',
                     'published': NOW - timedelta(days=i + 1), 'summary': 'teaser'} for i in range(2)], None

        class R:
            def __init__(self, url):
                self.url, self.status_code = url, 200
                self.text = ('<html><head><meta property="og:title" content="T"><script type="application/'
                             'ld+json">{"datePublished":"2026-11-06T00:00:00Z"}</script></head><body><article><p>'
                             + 'word ' * 2400 + '</p></article></body></html>')

        searched = []

        def fake_ask(prompt, schema=None, **kw):
            if 'Step 1 of 2' in prompt:
                out, taken = {}, set()
                for n in range(1, 8):
                    block = prompt.split(f'## Category {n}:')[1].split('## Category')[0]
                    ids = [i for i in re.findall(r'^(F\d+) \|', block, re.M) if i not in taken][:3]
                    taken.update(ids)
                    out[str(n)] = ids
                return out
            if 'Step 2 of 2' in prompt:
                out = {}
                rescue = 'RESCUE ROUND' in prompt
                for n in schema['required']:
                    block = prompt.split(f'## Category {n}:')[1].split('## Category')[0]
                    ids = re.findall(r'^### ([FS]\d+) \|', block, re.M)
                    if n == '5' and not rescue:
                        ids = []                       # Claude turns down every feed candidate
                    if rescue:
                        ids = [i for i in ids if i.startswith('S')]
                    out[n] = {'id': ids[0], 'summary': ' '.join(['insight'] * 100)} if ids else {'id': None, 'reason': 'off-topic'}
                return out
            if "None of today's candidates for category 5" in prompt:
                searched.append(prompt)
                return {'urls': ['https://herbs.example.net/turmeric-review']}
            return {'urls': []}

        er.fetch_feed, er.HTTP.get, claude_llm.ask = fake_feed, lambda url, **kw: R(url), fake_ask
        out = er.add_essential_reading(page(), NOW)
        sec = out[out.index("Today's Essential Reading"):]
        assert out.index("Today's Essential Reading") < out.index('Personal Reflection'), 'section misplaced'
        assert searched and 'off-topic' in searched[0], 'rescue search must say why candidates failed'
        assert 'herbs.example.net/turmeric-review' in sec, 'category 5 should be rescued'
        assert sec.count('<a href') == 7, f"expected 7 picks, got {sec.count('<a href')}"
        hist = json.load(open(er.HISTORY_FILE))
        assert len(hist) == 7 and len({h['url'] for h in hist}) == 7, 'picks must be unique'
        assert any(h['focus'] for h in hist if h['category'] == 3), 'category 3 must be a focus pick'
    finally:
        er.HERE, er.HISTORY_FILE, er.fetch_feed, er.HTTP.get, claude_llm.ask = saved
        shutil.rmtree(tmp, ignore_errors=True)


def run_reading_with(step2, search=lambda prompt: {'urls': []}):
    """Run the reading section offline. `step2(n, ids, prompt)` answers one category of a
    choose-and-write call; `search(prompt)` answers web searches. URLs containing 'old'
    are dated 2025 (too old). Returns (section html, history)."""
    tmp = tempfile.mkdtemp()
    saved = (er.HERE, er.HISTORY_FILE, er.fetch_feed, er.HTTP.get, claude_llm.ask)
    try:
        er.HISTORY_FILE = os.path.join(tmp, 'reading_history.json')
        er.HERE = tmp
        with open(er.HISTORY_FILE, 'w') as f:
            json.dump([], f)

        def fake_feed(url, now=None):
            slug = re.sub(r'\W+', '-', url)[-30:]
            title = 'New thinking on ADHD' if 'adhd' in url else 'Article'
            return [{'title': f'{title} {i} {slug}', 'url': f'https://{er.domain_of(url)}/a/{slug}-{i}',
                     'published': NOW - timedelta(days=i + 1), 'summary': 'teaser'} for i in range(2)], None

        class R:
            def __init__(self, url):
                date = '2025-01-06' if 'old' in url else '2026-11-06'
                self.url, self.status_code = url, 200
                self.text = ('<html><head><meta property="og:title" content="T"><script type="application/'
                             'ld+json">{"datePublished":"' + date + 'T00:00:00Z"}</script></head><body><article><p>'
                             + 'word ' * 2400 + '</p></article></body></html>')

        def fake_ask(prompt, schema=None, **kw):
            if 'Step 1 of 2' in prompt:
                out, taken = {}, set()
                for n in range(1, 8):
                    block = prompt.split(f'## Category {n}:')[1].split('## Category')[0]
                    ids = [i for i in re.findall(r'^(F\d+) \|', block, re.M) if i not in taken][:3]
                    taken.update(ids)
                    out[str(n)] = ids
                return out
            if 'Step 2 of 2' in prompt:
                out = {}
                for n in schema['required']:
                    block = prompt.split(f'## Category {n}:')[1].split('## Category')[0]
                    out[n] = step2(n, re.findall(r'^### ([FS]\d+) \|', block, re.M), prompt)
                return out
            return search(prompt)

        er.fetch_feed, er.HTTP.get, claude_llm.ask = fake_feed, lambda url, **kw: R(url), fake_ask
        out = er.add_essential_reading(page(), NOW)
        return out[out.index("Today's Essential Reading"):], json.load(open(er.HISTORY_FILE))
    finally:
        er.HERE, er.HISTORY_FILE, er.fetch_feed, er.HTTP.get, claude_llm.ask = saved
        shutil.rmtree(tmp, ignore_errors=True)


def pick(ids, words=100):
    return {'id': ids[0], 'summary': ' '.join(['insight'] * words)} if ids else {'id': None, 'reason': 'none'}


@test
def reading_correction_that_comes_back_empty_keeps_the_original_pick():
    # 26 Dec 2026: category 7's pick was 121 words; the correction answered null and the
    # category was published empty.
    def step2(n, ids, prompt):
        if 'CORRECTIONS NEEDED' in prompt:
            return {'id': None, 'reason': 'could not shorten'}
        return pick(ids, 121 if n == '7' else 100)
    sec, hist = run_reading_with(step2)
    assert sec.count('<a href') == 7, f"expected 7 picks, got {sec.count('<a href')}"
    assert any(h['category'] == 7 for h in hist), 'category 7 must keep its pick'


@test
def reading_rescue_searches_again_when_the_first_finds_only_old_articles():
    # 30-31 Dec 2026: rescue searches returned articles months past the limit, so the
    # category stayed empty. The search must state the cutoff date and get a second try.
    searches = []

    def step2(n, ids, prompt):
        if n == '4':
            ids = [i for i in ids if i.startswith('S')] if 'RESCUE ROUND' in prompt else []
        return pick(ids)

    def search(prompt):
        if "None of today's candidates for category 4" not in prompt:
            return {'urls': []}
        searches.append(prompt)
        if len(searches) == 1:
            return {'urls': ['https://culture.example.org/old-essay']}
        return {'urls': ['https://culture.example.org/fresh-essay']}

    sec, hist = run_reading_with(step2, search)
    assert len(searches) == 2, f'expected a second rescue search, got {len(searches)}'
    cutoff = (NOW - timedelta(days=er.MAX_AGE_DAYS)).strftime('%d %B %Y').lstrip('0')
    assert cutoff in searches[0], 'rescue search must state the oldest allowed date'
    assert 'old-essay' in searches[1] and 'too old' in searches[1], 'second search must say what failed'
    assert 'culture.example.org/fresh-essay' in sec, 'category 4 should be rescued'
    assert 'old-essay' not in sec, 'an article past the age limit must never be published'
    assert sec.count('<a href') == 7, f"expected 7 picks, got {sec.count('<a href')}"


@test
def reading_rescue_gives_declined_feed_candidates_a_last_chance():
    # 31 Dec 2026: category 2 had 3 verified articles, Claude declined them all ("repeats a
    # recent theme") and the rescue search found nothing usable.
    def step2(n, ids, prompt):
        if n == '2' and 'RESCUE ROUND' not in prompt:
            return {'id': None, 'reason': 'repeats a recent theme'}
        return pick(ids)
    sec, hist = run_reading_with(step2)
    assert sec.count('<a href') == 7, f"expected 7 picks, got {sec.count('<a href')}"
    assert any(h['category'] == 2 for h in hist), 'category 2 should get a pick in the rescue round'


@test
def reading_rescue_still_respects_a_category_with_nothing_that_fits():
    def step2(n, ids, prompt):
        return {'id': None, 'reason': 'nothing fits'} if n == '6' else pick(ids)
    sec, hist = run_reading_with(step2)
    assert sec.count('<a href') == 6 and 'nothing fits' in sec, 'an honest empty category stays empty'


@test
def reading_failure_never_breaks_the_briefing():
    real, real_hist = claude_llm.ask, er.HISTORY_FILE
    tmp = tempfile.mkdtemp()
    try:
        er.HISTORY_FILE = os.path.join(tmp, 'h.json')

        def boom(*a, **k):
            raise claude_llm.ClaudeError('down')
        claude_llm.ask = boom
        saved_feed = er.fetch_feed
        er.fetch_feed = lambda url, now=None: ([], 'offline')
        out = er.add_essential_reading(page(), NOW)
        er.fetch_feed = saved_feed
        assert 'Personal Reflection' in out and out.count('No recommendation today') == 7
    finally:
        claude_llm.ask, er.HISTORY_FILE = real, real_hist
        shutil.rmtree(tmp, ignore_errors=True)


@test
def section_is_inserted_before_personal_reflection():
    out = er.insert_section(page(), '<div class="card essential-reading">X</div>')
    assert out.index('essential-reading') < out.index('Personal Reflection')


@test
def source_list_is_valid():
    cfg = er.load_json(er.SOURCES_FILE, None)
    assert cfg and cfg['sources'], 'reading_sources.json missing or empty'
    for s in cfg['sources']:
        for url, cats in er.feeds_of(s):
            assert url.startswith('https://') and set(cats) <= set(range(1, 8)), (s['name'], url)



# --------------------------------------------------------- edition standard

sys.path.insert(0, os.path.join(ROOT, 'tools'))
import check_edition as ce  # noqa: E402


def full_edition(n_news=6, picks=7, url=None):
    h = lambda n: (BKK_NOW - timedelta(hours=n)).isoformat()
    report = news_page([(f'S{i}', h(i + 1), 'general', url) for i in range(n_news)])
    chosen = {num: ({'url': f'https://example.org/r{num}', 'title': f'R{num}', 'source': 'Ex',
                     'published': '2026-11-01T00:00:00+00:00', 'minutes': 5, 'summary': 'x ' * 90}
                    if num <= picks else {'omitted': 'nothing fit'}) for num, _ in er.CATEGORIES}
    return er.insert_section(report, er.render_section(chosen))


@test
def edition_standard_check_flags_each_shortfall():
    assert ce.edition_problems(full_edition(), BKK_NOW) == []
    assert ce.shortfall(full_edition()) == 0
    probs = ce.edition_problems(full_edition(n_news=2, picks=6, url='https://news.google.com/search?q=x'), BKK_NOW)
    assert any('only 2 stories' in p for p in probs), probs
    assert any('search page' in p for p in probs), probs
    assert any('6/7' in p for p in probs), probs
    late = BKK_NOW + timedelta(hours=60)                 # every story now outside 48 h
    assert any('freshness' in p for p in ce.edition_problems(full_edition(), late))
    assert any('Essential Reading section is missing' in p for p in ce.edition_problems(news_page([]), None))
    assert ce.shortfall(full_edition(n_news=2)) > ce.shortfall(full_edition(n_news=4)) > 0


@test
def same_day_rerun_never_replaces_a_better_edition():
    tmp, cwd = tempfile.mkdtemp(), os.getcwd()
    try:
        os.chdir(tmp)
        name = '2026-11-18.html'
        with open(name, 'w') as f:
            f.write(full_edition())
        assert gr.keep_earlier_edition(name, full_edition(n_news=2)) is True
        assert gr.keep_earlier_edition(name, full_edition()) is False      # as good: publish the new one
        assert gr.keep_earlier_edition('2026-11-19.html', full_edition(n_news=1)) is False  # first run
        with open(gr.READING_HISTORY, 'w') as f:
            f.write('[1]')
        before = gr.read_reading_history()
        with open(gr.READING_HISTORY, 'w') as f:
            f.write('[1, 2]')
        gr.restore_reading_history(before)
        assert open(gr.READING_HISTORY).read() == '[1]'
    finally:
        os.chdir(cwd)
        shutil.rmtree(tmp, ignore_errors=True)


@test
def watchdog_reruns_a_below_standard_edition_once_a_day():
    import run_watchdog as wd
    saved = (wd.gh, wd.alert, wd.open_issue, wd.set_output, wd.published_edition, wd.resolve)
    outputs, alerts, state = {}, [], {'comments': 0, 'html': full_edition(n_news=2)}
    def fake_gh(*args, check=True):
        if args[:2] == ('run', 'view'):
            return '[reading] section published with 7/7 recommendations'
        if args[0] == 'api' and 'comments' in args[1]:
            return str(state['comments'])
        return ''
    try:
        wd.gh = fake_gh
        wd.alert = lambda title, body, repairable=False: alerts.append((title, repairable))
        wd.open_issue = lambda: 42
        wd.set_output = lambda **kv: outputs.update(kv)
        wd.published_edition = lambda: state['html']
        os.environ.update(RUN_ID='1', RUN_CONCLUSION='success', RUN_BRANCH='main',
                          RUN_STARTED=BKK_NOW.isoformat())
        wd.after_run()
        assert alerts == [('edition below standard', False)] and outputs.get('rerun') == 'true', (alerts, outputs)
        alerts.clear(); outputs.clear(); state['comments'] = 1
        wd.after_run()
        assert alerts and 'rerun' not in outputs, 'only one automatic re-run a day'
        alerts.clear(); state['html'] = full_edition()
        resolved = []
        wd.resolve = lambda url: resolved.append(url)
        wd.after_run()
        assert not alerts and resolved, 'a healthy edition closes the alert'
    finally:
        wd.gh, wd.alert, wd.open_issue, wd.set_output, wd.published_edition, wd.resolve = saved
        for k in ('RUN_ID', 'RUN_CONCLUSION', 'RUN_BRANCH', 'RUN_STARTED'):
            os.environ.pop(k, None)

if __name__ == '__main__':
    os.chdir(ROOT)
    failed = [(n, tb) for n, tb in RESULTS if tb]
    for name, tb in RESULTS:
        print(('FAIL ' if tb else 'ok   ') + name)
        if tb:
            print(tb)
    print(f'{len(RESULTS) - len(failed)}/{len(RESULTS)} passed')
    sys.exit(1 if failed else 0)
