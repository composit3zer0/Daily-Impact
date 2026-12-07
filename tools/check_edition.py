"""Check a published Daily Impact edition against the standard.

Used by tools/run_watchdog.py right after every run (on the live index.html), and by
generate_report.py to avoid replacing a better same-day edition with a worse re-run.

The standard:
  - every required section is present and the page is complete (ends with </html>)
  - News has at least MIN_NEWS_STORIES stories
  - every News story is dated inside the owner's limits (24 h market / 48 h other)
  - every News story links to the article itself, not a search page
  - Today's Essential Reading has all 7 recommendations

Usage: python3 tools/check_edition.py [file.html]   (default index.html; exit 1 if below standard)
"""
import os
import re
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import generate_report as gr  # noqa: E402

READING_TARGET = 7


def reading_counts(html):
    """(recommendations published, categories shown) in Today's Essential Reading; None if absent."""
    m = re.search(r"Today(?:'|&#x27;|&#39;|’)s Essential Reading", html)
    if not m:
        return None
    sec = html[m.end():]
    cats = len(re.findall(r'class="reading-category"', sec))
    omitted = len(re.findall(r'class="[^"]*reading-omitted', sec))
    return cats - omitted, cats


def edition_problems(html, now=None):
    """Ways the edition falls short of the standard (empty list = meets it).

    `now` is when the edition was generated (Bangkok-aware datetime); without it
    the freshness check is skipped.
    """
    problems = list(gr.completeness_problems(html))
    stories = gr.news_stories(html)
    if len(stories) < gr.MIN_NEWS_STORIES:
        problems.append(f'News has only {len(stories)} stories (standard: at least {gr.MIN_NEWS_STORIES})')
    if now is not None:
        for st, reason in gr.stale_news(html, now):
            problems.append(f'News story outside the freshness limits ({reason}): {st["title"]}')
    links = gr.search_links(html)
    if links:
        problems.append(f'{len(links)} of {len(stories)} News stories link to a search page or have no '
                        f'source link instead of the article')
    counts = reading_counts(html)
    if counts is None:
        problems.append("Today's Essential Reading section is missing")
    elif counts[0] < READING_TARGET:
        problems.append(f"Today's Essential Reading has {counts[0]}/{READING_TARGET} recommendations")
    return problems


def shortfall(html):
    """How far an edition falls short (0 = meets the standard; freshness not counted).

    Used to compare two editions of the same day: an incomplete page counts most, then each
    missing News story, each missing reading recommendation, and each search-page link.
    """
    score = 100 * len(gr.completeness_problems(html))
    score += 3 * max(0, gr.MIN_NEWS_STORIES - len(gr.news_stories(html)))
    counts = reading_counts(html)
    score += 2 * (READING_TARGET - (counts[0] if counts else 0))
    score += len(gr.search_links(html))
    return score


def main(argv):
    path = argv[1] if len(argv) > 1 else os.path.join(ROOT, 'index.html')
    with open(path, encoding='utf-8') as f:
        html = f.read()
    problems = edition_problems(html, datetime.now(gr.BANGKOK) if '--fresh' in argv else None)
    for p in problems:
        print('BELOW STANDARD: ' + p)
    if not problems:
        print('Edition meets the standard.')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
