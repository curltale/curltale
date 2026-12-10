"""Every number, amount, percentage, date and code a page states must appear in the text it was written from.

Deterministic, no model, the same for every language. A page's numbers are compared as values, not as strings:
  - 1,000 and 1000 and 1.000,00 and 1 000 and 1'000 are one number; 29.00 is 29; 03 is 3; digits of other scripts (٣, ३) are their value;
  - a date written 2026-03-01 or 01.03.2026 matches 1 March 2026 and 1 marzo 2026: its parts are numbers, and a month's name in the text counts
    as its number;
  - number words in the text count as their digits ("three", "tre", "einundzwanzig", "vingt et un");
  - a time 18:00 matches 6 pm (and 08:00 matches 8 am: minutes of 00 need no support); ½ supports 0.5 and 50 (per cent).
Month names (Unicode CLDR) and number words of 56 languages are in numwords.json, built by devtools/numwords_build.py; all are used whatever the
collection's language, as they can only make a number count as supported.

The texts are read as they are. On the page, citation markers, link targets, the labels of links to other topics, list numbering and the title
(the first `#` heading, which names the subject) are not part of what it states, and its own step numbers may be referred to ("see step 5"). A
code (letters and digits: RC-07, ISO27001, Apache-2.0) must appear in the texts as written."""
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

_SEP = '[    \'’]'                                    # thousands written with a (no-break, thin) space or an apostrophe
_GROUPED = re.compile(rf'(?<![\w.,])\d{{1,3}}(?:{_SEP}\d{{3}})+(?:[.,]\d+)?(?![\w])')
_NUM = re.compile(r'(?<![\w])\d+(?:[.,]\d+)*')
_TIME = re.compile(r'(?<![\w:])(\d{1,2}):(\d{2})(?![\w:])')
_AMPM = re.compile(r'(?<![\w])(\d{1,2})(?::\d{2})?\s*([ap])\.?\s?m\b\.?', re.I)
_CODE = re.compile(r'\b[A-Za-z]{1,10}[-_]?\d+(?:\.\d+)*[A-Za-z0-9]*\b')
_ID = re.compile(r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b')     # a UUID (citations, links) states no number
_STEP = re.compile(r'(?m)^\s*(\d+)[.)]\s|^#{1,6}\s*(?:[^\W\d_]+\s+)?(\d+)\b')
_FRACTIONS = {'½': ('0.5', '50'), '¼': ('0.25', '25'), '¾': ('0.75', '75')}
_NOISE = [re.compile(p) for p in (
    r'\[source:[^\]]*\]',                                  # citation markers
    r'\[[^\]\n]*\]\((?!https?:)[^)\s]*\)',                 # links to other topics: their label is another page's title
    r'\]\([^)]*\)',                                        # link targets
    r'https?://\S+',
    r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b',
    r'(?m)^\s*\d+[.)]\s',                                  # ordered-list numbering
    r'(?m)^#{1,6}\s*(?:[^\W\d_]+\s+)?\d+(?:\.\d+)*\.?:?\s',  # numbered headings (Step 3, Passo 3, 3.1)
)]
_EXTRA = {'dozen': ('12',), 'once': ('1',), 'twice': ('2',), 'single': ('1',), 'double': ('2',), 'half': ('0.5', '50'), 'quarter': ('0.25', '25')}
_LONGEST = 4                                                               # words in the longest number phrase looked up ("vingt et un", "treinta y cinco")


def _fold(text):
    """Lower case, accents removed, hyphens as spaces: 'Ventitré' and 'ventitre', 'twenty-five' and 'twenty five' read the same."""
    t = unicodedata.normalize('NFKD', text.lower())
    t = ''.join(ch for ch in t if not unicodedata.combining(ch))
    return re.sub(r'[-­‐‑]', ' ', t)


@lru_cache(maxsize=1)
def _words():
    """{folded phrase: {values}} for month names and number words of every language in numwords.json, plus a few English quantities."""
    data = json.loads((Path(__file__).parent / 'numwords.json').read_text(encoding='utf-8'))
    table = {}
    for part in ('months', 'numbers'):
        for k, vs in data[part].items():
            table.setdefault(_fold(k).strip(), set()).update(str(v) for v in vs)
    for k, vs in _EXTRA.items():
        table.setdefault(k, set()).update(vs)
    return table


def _ascii_digits(x):
    return ''.join(str(unicodedata.digit(ch)) if ch.isdigit() else ch for ch in x)


def _plain(text):
    text = re.sub(r'\A\s*#\s[^\n]*', ' ', text)                                 # the title names the subject: not a statement
    for p in _NOISE:
        text = p.sub(' ', text)
    return text


def _canon(x):
    """'1000', '29.5', ...: the forms one written number may stand for (comma or point as the decimal mark, any grouping)."""
    x = re.sub(_SEP, '', _ascii_digits(x))
    out = set()
    for dec, thou in (('.', ','), (',', '.')):
        s = x.replace(thou, '')
        if s.count(dec) > 1:
            continue
        a, _, b = s.partition(dec)
        a, b = a.lstrip('0') or '0', b.rstrip('0')
        out.add(f'{a}.{b}' if b else a)
    return out


def values(text):
    """The numbers a text states, each in its canonical forms, with the numbers its month names, number words and times stand for."""
    text = _ID.sub(' ', text or '')
    out = set()
    for m in _GROUPED.finditer(text):
        out |= _canon(m.group(0))
    for x in _NUM.findall(text):
        out |= _canon(x)
        if len(re.findall(r'[.,]', x)) > 1:                                    # 01.03.2026 is also a date: its parts
            out |= {v for p in re.split(r'[.,]', x) for v in _canon(p)}
    for h, _ in _TIME.findall(text):                                            # 18:00 also reads as 6 (pm)
        h = int(_ascii_digits(h))
        if 12 < h < 24:
            out.add(str(h - 12))
    for h, ap in _AMPM.findall(text):                                           # 6 pm also reads as 18
        h = int(_ascii_digits(h))
        if ap.lower() == 'p' and h < 12:
            out.add(str(h + 12))
    for ch, vs in _FRACTIONS.items():
        if ch in text:
            out.update(vs)
    table, words = _words(), re.findall(r'[^\W\d_]+', _fold(text))
    for i in range(len(words)):
        for n in range(1, _LONGEST + 1):
            vs = table.get(' '.join(words[i:i + n]))
            if vs:
                out |= vs
    return out


def unsupported(page, sources):
    """The numbers and codes of `page` that no text in `sources` contains, in page order, each once."""
    have = set()
    low = ''
    for s in sources:
        have |= values(s)
        low += '\n' + _ID.sub(' ', s or '').lower()
    have |= {_ascii_digits(x).lstrip('0') or '0' for m in _STEP.finditer(page or '') for x in m.groups() if x}     # "step 5" of its own list
    page = _plain(page or '')
    out = []
    for code in dict.fromkeys(_CODE.findall(page)):                               # a code the texts lack is named whole ("RC-08", not "08")
        if code.lower() not in low:
            out.append(code)
    page = _CODE.sub(' ', page)
    for m in _TIME.finditer(page):                                                # 08:00: the hour must be supported, minutes of 00 need nothing
        h, mins = m.groups()
        if not (_canon(h) & have) or (mins != '00' and not (_canon(mins) & have)):
            out.append(m.group(0))
    page = _TIME.sub(' ', page)
    for m in _GROUPED.finditer(page):                                             # 10 000: as one number, or each part on its own
        if not (_canon(m.group(0)) & have) and not all(_canon(p) & have for p in re.split(_SEP, m.group(0))):
            out.append(m.group(0))
    page = _GROUPED.sub(' ', page)
    for x in dict.fromkeys(_NUM.findall(page)):
        parts = re.split(r'[.,]', x)
        if not (_canon(x) & have) and not (len(parts) > 2 and all(_canon(p) & have for p in parts)):     # 01.03.2026: a date, part by part
            out.append(x)
    return list(dict.fromkeys(out))
