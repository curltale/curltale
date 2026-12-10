"""Build studio/library/numwords.json: the month names and number words of many languages, for the number check (library/numcheck.py).

The app does not depend on the libraries used here: they run once, in a throwaway container, and their output is committed.
    docker run --rm -v "$PWD":/w -w /w python:3.12-slim sh -c "pip install -q babel==2.19.0 num2words==0.5.14 && python devtools/numwords_build.py"
(from backend/). To add a language, add it below (or update the libraries) and run it again.

Month names: Unicode CLDR through Babel (BSD-3-Clause; the CLDR data is under the Unicode License v3, notice in the file).
Number words: generated with num2words (LGPL; used only to write this file, not shipped)."""
import json
import re
from pathlib import Path

import babel
from babel.dates import get_month_names
from num2words import CONVERTER_CLASSES, num2words

# the PostgreSQL text search languages (Settings > Library), and every language num2words spells
PG = {'arabic': 'ar', 'armenian': 'hy', 'basque': 'eu', 'catalan': 'ca', 'danish': 'da', 'dutch': 'nl', 'english': 'en', 'finnish': 'fi', 'french': 'fr',
      'german': 'de', 'greek': 'el', 'hindi': 'hi', 'hungarian': 'hu', 'indonesian': 'id', 'irish': 'ga', 'italian': 'it', 'lithuanian': 'lt', 'nepali': 'ne',
      'norwegian': 'nb', 'portuguese': 'pt', 'romanian': 'ro', 'russian': 'ru', 'serbian': 'sr', 'spanish': 'es', 'swedish': 'sv', 'tamil': 'ta',
      'turkish': 'tr', 'yiddish': 'yi'}
SPELLED = sorted(CONVERTER_CLASSES)
CARDINALS = list(range(0, 101)) + list(range(200, 1000, 100)) + [1000, 1000000, 1000000000]
ORDINALS = range(1, 101)


def key(text):
    return re.sub(r'\s+', ' ', re.sub(r'[-­‐‑]', ' ', text.lower())).strip(' .')


def add(table, word, value):
    k = key(word)
    if k and not re.search(r'\d', k):
        table.setdefault(k, set()).add(value)


def main():
    months, numbers = {}, {}
    locales = sorted(set(PG.values()) | {c.split('_')[0] for c in SPELLED if c not in ('ce', 'kz', 'tet', 'tg')})
    for loc in locales:
        try:
            babel.Locale.parse(loc)
        except Exception:
            continue
        for width in ('wide', 'abbreviated'):
            for context in ('format', 'stand-alone'):
                for n, name in get_month_names(width, context, loc).items():
                    add(months, name, n)
    for lang in SPELLED:
        for n in CARDINALS:
            try:
                add(numbers, num2words(n, lang=lang), n)
            except Exception:
                pass
        for n in ORDINALS:
            try:
                add(numbers, num2words(n, lang=lang, to='ordinal'), n)
            except Exception:
                pass
    out = {'_about': 'Month names and number words of many languages, for the number check (record 0000, decision 16). Built by devtools/numwords_build.py; '
                     'do not edit by hand.',
           '_notice': 'Month names: Unicode CLDR data, Copyright (c) 1991-2025 Unicode, Inc., under the Unicode License v3 (https://www.unicode.org/license.txt), '
                      'read through Babel (BSD-3-Clause). Number words: generated with num2words.',
           'month_languages': locales, 'number_languages': SPELLED,
           'months': {k: sorted(v) for k, v in sorted(months.items())},
           'numbers': {k: sorted(v) for k, v in sorted(numbers.items())}}
    p = Path(__file__).resolve().parent.parent / 'studio' / 'library' / 'numwords.json'
    p.write_text(json.dumps(out, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    print(p, len(out['months']), 'month names,', len(out['numbers']), 'number words,', p.stat().st_size // 1024, 'KB')


main()
