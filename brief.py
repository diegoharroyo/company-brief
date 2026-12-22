"""Company website -> short brief where every fact carries the exact sentence and URL that support it.

    uv run brief.py companies.csv            # csv with columns: name,website

Writes out/briefs.jsonl (one validated brief per company), out/dropped.jsonl (every claim the check threw out, with the
reason), out/run.csv (one log row per company) and prints a summary.
"""
import asyncio
import bisect
import csv
import json
import os
import re
import statistics
import sys
import textwrap
import time
import tomllib
import unicodedata
from decimal import Decimal
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

import httpx
import trafilatura
from lxml import html as lxml_html
from pydantic import BaseModel, Field, ValidationError, field_validator

CFG = tomllib.loads((Path(__file__).parent / "config.toml").read_text())
if CFG["provider"] not in ("openai", "anthropic"):
    sys.exit(f'provider in config.toml must be "openai" or "anthropic", not "{CFG["provider"]}"')
KEY_ENV = CFG.get("api_key_env") or ("OPENAI_API_KEY" if CFG["provider"] == "openai" else "ANTHROPIC_API_KEY")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


# ---------- output schema (swap in your own) ----------

class Quote(BaseModel):
    text: str  # sentence copied verbatim from the page
    url: str


class Fact(BaseModel):
    text: str
    quotes: list[Quote] = Field(min_length=1)


class Brief(BaseModel):
    company: str
    website: str
    sells: list[Fact]
    sells_to: list[Fact]
    notable: list[Fact]


# ---------- what the model answers ----------

class Claim(BaseModel):
    text: str
    sources: list[str]

    @field_validator("sources", mode="before")
    @classmethod
    def one_or_many(cls, v):  # "H1" -> ["H1"], "h1, H2" -> ["H1", "H2"], 3 -> ["3"] (an id that doesn't exist)
        if not isinstance(v, list):
            v = [] if v is None else re.split(r"[,\s]+", str(v))
        return [str(i).strip().upper() for i in v if i is not None and str(i).strip()]


class Answer(BaseModel):
    sells: list[Claim] = []
    sells_to: list[Claim] = []
    notable: list[Claim] = []

    @field_validator("sells", "sells_to", "notable", mode="before")
    @classmethod
    def none_is_empty(cls, v):
        return v or []


PROMPT = """You write short sales-research briefs about a company from its own website.
The website text comes as numbered sentences: H = homepage, A = about page.

Rules:
- Use only what the sentences say. No outside knowledge, no guessing.
- Every fact cites the sentence ids that support it in "sources", like ["H3"] or ["A4", "A9"]: at most {max_sources}.
- "text": one short, plain English sentence, third person, naming the company instead of "we". Build it from the words of the cited sentences: reuse their own nouns and verbs, keep names and numbers exactly as written, and add no word they don't contain (no "supports", "provides", "leading", "over" unless the sentence says it); only the company name and small linking words may be new.
- Skip customer reviews, testimonials, quotes from press or famous people, discounts, shipping offers, slogans, legal disclaimers and footnotes: they say nothing checkable about the company.
- sells: what they sell, by its main categories (for example "payroll software", "running shoes"), never who buys it; a slogan ("we make real food"), a single promo, a new arrival or a gift card is not what a company sells. sells_to: who buys from them, as the page states it (industries, company sizes, roles, regions, named customers); a product made "for men" or "for small businesses" names its buyers; people who merely use or receive the product, and use cases, are not buyers; never just "customers" or "people" (a count of customers is notable, not sells_to); a shop filter or product label ("Oily skin", "For dry, frizzy hair") names no buyer. Leave it empty if the page doesn't say. A fact about buyers goes only in sells_to, never in sells: "sells grooming products for men" is two facts, "sells grooming products" in sells and "sells to men" in sells_to. notable: something recent or distinctive, such as a new product, a launch, an award, a partnership or a big number. Up to 3 facts in each; an empty list is fine. Group items from one list into one fact instead of one fact per item; for a long list, name at most 8 main kinds and cite only the sentences that show them, never more than {max_sources}.

Reply with JSON only:
{{"sells": [{{"text": "...", "sources": ["H3"]}}], "sells_to": [...], "notable": [...]}}""".format(max_sources=CFG["max_sources"])


# ---------- text ----------

SPLIT = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"”]))(?<!\b[A-Z]\.)(?<!\b(?:Mr|Ms|Dr|St|Jr|vs|Co|No)\.)(?<!\b(?:Mrs|Inc|Ltd|e\.g|i\.e)\.)(?<!\bApprox\.)\s+(?=[\"“(]?[A-Z0-9])|(?<=[a-z]{3}\.)(?=[A-Z][a-z]{2})")  # '...products.Mamaearth Sale'
JUNK = re.compile(r"(use|accept|allow)s? (all )?cookies|cookie (policy|settings|preferences)|^(privacy policy|accept all)$|"
                  r"terms of (service|use)|sign up for (our|the) newsletter|\d+ ?% off|free (shipping|returns)|"
                  r"subject to (credit )?approval|member fdic|terms (and conditions )?apply|is issued by|pursuant to|"
                  r"by continuing|you (agree|understand|acknowledge|consent)|findings based on", re.I)
QUOTED = re.compile(r"^[\"“]|[\"”]$")  # a testimonial, in quote marks
BOX = re.compile(r"(?:^|[\s_-])(testimonials?|reviews?|quotes?|cookies?|consent|onetrust|disclaimers?|footnotes?|legal|"
                 r"newsletter|navbar|mega-?menu|nav-?menu)(?:$|[\s_-])", re.I)  # class/id of boxes to cut
QUAL = re.compile(r"\b(up to|over|more than|at least|nearly|almost|around|about|roughly|approximately|less than|under)\s*[$€£₹]?\s*$", re.I)
SHELL = re.compile(r"enable javascript|<div id=\"(root|app|__next)\"[^>]*>\s*</div>", re.I)
KEY = re.compile(r"[a-z][a-z0-9_-]*(\.[a-z0-9_-]+)+")  # untranslated template keys like 'homepage.banner.cta'
STAT = re.compile(r"[$€£₹]?\d[\d.,]*\s*(k|m|b|bn|cr|million|billion|thousand)?\s*[+%]?", re.I)
ABOUT = re.compile(r"\b(about|our[- ]story|who[- ]we[- ]are|our[- ]mission)\b", re.I)  # link text
ABOUT_PATH = re.compile(r"/(about|our-story|who-we-are)(?:[-_/.]|$)|^/company/?$", re.I)  # /about-us, not /aboutface
DANGLING = re.compile(r"\b(in|for|of|the|to|and|with|a|an|by|on|at|from|&)$", re.I)  # a line can't end on these
NUM = re.compile(r"(?<![^\W\d_])((?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})+,\d{3}|\d+)(?:\.\d+)?)\s*(k|thousand|m|mn|million|b|bn|billion|cr|crores?|lakhs?)?\b", re.I)
NEG = re.compile(r"\b(not|no|never|without|none|cannot)\b|n[’']t\b", re.I)
NUMWORD = set("""one two three four five six seven eight nine ten eleven twelve fifteen twenty dozen dozens hundred hundreds
thousands millions billions thousand million billion""".split())  # magnitudes only without a digit before: 'a million'
SUPER = set("only first largest biggest leading best top fastest most".split())  # must be on the page if the fact has it
RATING = re.compile(r"\d\.\d\b(?!\s*(%|x\b|[mbk]\b|million|billion|crore|lakh))", re.I)  # a product card: '4.8 ✍️ Engraving Available'
NEGSKIP = re.compile(r"(\bnot|n[’']t) (just|only)\b|\bno (matter|mistake|doubt|wonder)\b", re.I)  # 'not just shoes, but socks' negates nothing
MULT = {"k": 10**3, "thousand": 10**3, "m": 10**6, "mn": 10**6, "million": 10**6, "b": 10**9, "bn": 10**9,
        "billion": 10**9, "cr": 10**7, "crore": 10**7, "crores": 10**7, "lakh": 10**5, "lakhs": 10**5}


def sentences(text: str) -> list[str]:
    """One entry per sentence; every line (heading, bullet) is at least its own entry. Cookie/legal lines, menu entries
    (under 3 words, no number, no full stop) and rating-led product cards are dropped."""
    lines = []
    for line in text.splitlines():
        line = re.sub(r"^(•\s*|[-*]\s+)", "", " ".join(line.split()))  # bullets, not a minus sign: '-20%'
        if KEY.fullmatch(line):
            continue
        if line and lines and lines[-1][-1] not in ".!?:" and (line[0].islower() or DANGLING.search(lines[-1])):
            lines[-1] += " " + line  # split mid-phrase: '3500+ real' / 'devices', 'Named Leader in' / 'Magic Quadrant'
        elif line:
            lines.append(line)
    out, seen = [], set()
    for line in tiles(lines):
        for s in SPLIT.split(line):
            s = re.sub(r"^(.{6,}?) \1$", r"\1", s)  # a heading rendered twice: 'FSA Eligible FSA Eligible'
            menu = len(s.split()) < 3 and not re.search(r"\d|[.!?]$", s) or RATING.match(s)
            if not menu and not JUNK.search(s) and not QUOTED.search(s) and norm(s) not in seen:  # grids repeat lines
                seen.add(norm(s))
                out.append(s)
    return out


def tiles(lines: list[str]) -> list[str]:
    """Stat tiles: '1400+' on one line and 'Customers' on the next become '1400+ Customers'. In a run that alternates
    numbers and short labels, an even run that starts with a label has the label first ('Customers', '1400+'); an odd
    one is left unpaired, since the first line may be a heading, unless its first label comes back later in the run
    (a carousel)."""
    kinds = ["n" if STAT.fullmatch(x) else "l" if len(x.split()) <= 6 and not re.search(r"\d|[.!?:]$", x) else ""
             for x in lines]
    out, i = [], 0
    while i < len(lines):
        j = i + 1
        while kinds[i] and j < len(lines) and kinds[j] and kinds[j] != kinds[j - 1]:
            j += 1
        run, tail = lines[i:j], []
        if kinds[i] == "l" and len(run) % 2:
            if run[0] in run[2::2]:  # a carousel repeats its labels; the odd one out is the next heading
                tail = [run.pop()]
            else:  # 'Our impact, 1400+, Customers' or 'Customers, 1400+, Countries'? Can't tell, so no pairs
                out += run
                i = j
                continue
        out += [f"{a} {b}" for a, b in zip(run[::2], run[1::2])]
        if len(run) % 2:
            out.append(run[-1])  # a number with no label
        out += tail
        i = j
    return out


def norm(s: str) -> str:
    """Lowercase, unify quotes and accents, keep words only: 'Rothy’s  Flats!' -> "rothy s flats"."""
    s = re.sub(r"[™®©℠]", " ", s)  # NFKD would turn 'CRM™' into 'CRMTM'
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^\w$%€£]+", " ", s).split())


STOP = set("""a an the and or but of for to in on at by with from as into through about over than also more other such
it its it s they their them we our us you your this that these those which who whose is are was were be been has have had
company brand business sells sell sold offers offer offered provides provide makes make made products product range
including includes include like various i he she his her serves serve served supports
plus thousand million billion mn bn crore crores lakh lakhs percent cent""".split())  # magnitudes: numbers_fit checks those


def stem(w: str) -> str:
    """'launched', 'launches', 'launch' -> 'launch'; 'agencies' -> 'agency'; 'integrations' -> 'integrat'. Crude on purpose: only for matching words."""
    if len(w) <= 4:
        return re.sub(r"(?<=..)(?<!s)s$", "", w)  # apps, teas, APIs
    return re.sub(r"(ions?|ing|ed|es|e|(?<!s)s|ly)$", "", re.sub(r"ies$", "y", w))  # not -er: founder is not founded; business stays


def content(text: str, company: str = "") -> list[str]:
    """Stemmed content words. The company's own name doesn't count: the model is told to use it instead of 'we'."""
    text = f" {norm(text)} "
    if company:
        text = text.replace(f" {norm(company)} ", " ")
    return ["found" if stem(w) in FOUND else stem(w) for w in text.split() if w not in STOP]  # founded = began


def relevant(fact: str, sentence: str, company: str) -> bool:
    """A cited sentence that shares no word with the fact is left out of its quotes ('Their love and support inspires
    us' under 'sells audio products'). One with a number stays: '$5M' and '5 million' share no word."""
    return bool(set(content(fact, company)) & set(content(sentence))) or bool(re.search(r"\d", sentence))


def support(fact: str, cited: str, company: str) -> float:
    """Share of the fact's content words found in the cited text, word endings aside."""
    need = [w for w in content(fact, company) if not re.search(r"\d", w)]  # numbers_fit checks those
    have = set(content(cited))
    return sum(w in have for w in need) / len(need) if need else 0.0


def items_fit(fact: str, cited: str, company: str) -> bool:
    """Every part of the fact between commas, 'and' and 'or' has at least one of its words in the cited text, so one made-up item
    can't ride along in a list the rest of which is on the page ('cards, treasury investment services, software')."""
    have = set(content(cited))
    for part in re.split(r";|,(?!\d{3}\b)|\band\b|\bor\b|&", fact):  # not the comma in '50,000'
        need = [w for w in content(part, company) if not re.search(r"\d", w)]
        if need and not any(w in have for w in need):
            return False
    return True


FOUND = {"found", "establish", "began", "begin", "start", "born"}  # stems: founded, established, began, started


def numbers_fit(fact: str, cited: list[str], company: str) -> bool:
    """Each number in the fact sits in a cited sentence that also has a word next to it in the fact, so a number can't
    be borrowed from a sentence about something else. A year needs one of the two words before it ('founded in 2014' is
    not backed by 'After graduating from MIT in 2014', while '2,000' and '2000+' are counts); other numbers take the word
    before or one of the two after ('1,200 enterprise customers')."""
    if company:
        fact = re.sub(re.escape(company), " ", fact, flags=re.I)  # the 1 in '1Password' is not a claim
    for m in NUM.finditer(fact):
        year = m[2] is None and re.fullmatch(r"(19|20)\d\d", m[1]) and fact[m.end():m.end() + 1] != "+"
        before = [w for w in content(fact[:m.start()], company) if re.fullmatch(r"[^\W\d_]{2,}", w)][-2 if year else -1:]
        after = [w for w in content(fact[m.end():], company) if re.fullmatch(r"[^\W\d_]{2,}", w)][:2]
        near = set(before or after) if year else set(before + after)
        b, u = bound(fact, m), unit(fact, m)
        if not any(value(n) == value(m) and unit(s, n) == u and bound(s, n) in (b, "over" if b == "" else b)
                   and (not near or beside(s, n, near))
                   for s in cited for n in NUM.finditer(s)):
            return False
    return True


def beside(s: str, n: re.Match, near: set[str]) -> bool:
    """A word next to the number in the fact is near this number on the page: within 6 words of it, and no closer to
    another number. '50,000 enterprises' is not backed by '500 enterprises and 50,000 users'. Numbers joined only by
    small words ('from 18% to 5%') share their words, and a code like 'HSN-3305' is not a number."""
    starts = [w.start() for w in re.finditer(r"\S+", s)]
    words = s.split()
    at = lambda pos: bisect.bisect_right(starts, pos) - 1  # index of the word holding this character
    nums = sorted({at(o.start()) for o in NUM.finditer(s) if not re.search(r"[^\W\d_]-$", s[:o.start()])} | {at(n.start())})
    k = nums.index(at(n.start()))
    lo = hi = k
    joined = lambda a, b: b - a <= 3 and all(not content(w) for w in words[a + 1:b])
    while lo > 0 and joined(nums[lo - 1], nums[lo]):
        lo -= 1
    while hi < len(nums) - 1 and joined(nums[hi], nums[hi + 1]):
        hi += 1
    group, others = nums[lo:hi + 1], nums[:lo] + nums[hi + 1:]
    dist = lambda i, idx: min(abs(i - j) for j in idx) if idx else 99
    mine = [w for i, w in enumerate(words) if dist(i, group) <= 6 and dist(i, group) <= dist(i, others)]
    have = set(content(" ".join(mine)))
    return bool(near & have or near & FOUND and have & FOUND)  # 'founded in 2012' = 'began in 2012'


def unit(text: str, m: re.Match) -> str:
    """'40%' is not '40', '$5 million' is not '€5 million'."""
    after, before = text[m.end():m.end() + 9].lstrip().lower(), text[:m.start()].rstrip()[-1:]
    return "%" if after.startswith(("%", "percent")) else before if before in "$€£₹" and before else ""


def wording_fit(fact: str, cited: str, company: str) -> str | None:
    """Things a word count misses: a 'not' the page doesn't have, a number written as a word ('five offices'), a
    token like '1st' or '10x', and a name ('in Italy') that isn't in the cited text. Returns what is missing."""
    have, f = norm(cited), re.sub(re.escape(company), " ", fact, flags=re.I) if company else fact
    fn, cn = negated(f, company), negated(cited, company)
    if any(not any(x & c for c in cn) if x else not cn for x in fn):
        return "a negation not in the cited text"
    fw = set(content(f, company))
    if any(c & fw and not any(c & x for x in fn) for c in cn):
        return "drops a negation in the cited text"
    toks = norm(f).split()
    for i, w in enumerate(toks):
        if w in NUMWORD and w not in have.split() and not (i and toks[i - 1][-1:].isdigit()):  # '5 million' is numbers_fit's
            return "number not backed by the cited text"
        if w in SUPER and w not in have.split():
            return "a superlative not in the cited text"
    for t in re.findall(r"\w*\d\w*", f):
        if re.search(r"[^\W\d_]", t) and not NUM.fullmatch(t) and t.lower() not in have.split():
            return "number not backed by the cited text"
    stems = set(content(cited))
    for w in re.findall(r"(?<=\s)[A-Z][\w’'-]*", f):  # capitalised, and not the first word
        if all(s not in stems for s in content(w)) and norm(w) not in have:
            return "a name not in the cited text"
    return None


def negated(text: str, company: str = "") -> list[set[str]]:
    """For each 'not', 'never', 'without'..., the next two content words: what it negates."""
    text = NEGSKIP.sub(" ", text)
    return [set(content(re.split(r"[.!?;]", text[m.end():])[0], company)[:2]) for m in NEG.finditer(text)]  # same sentence


def bound(text: str, m: re.Match) -> str:
    """How a number is hedged: 'over 100' and '100+' are "over", 'up to 44%' is "up to", 'nearly 50' is "about".
    The fact must keep the page's hedge; it may only drop an "over" ('100,000+ teams' backs '100,000 teams')."""
    q = (QUAL.search(text[:m.start()]) or [""," "])[1].lower()
    if q in ("over", "more than", "at least") or text[m.end():m.end() + 1] == "+":
        return "over"
    return {"up to": "up to", "less than": "up to", "under": "up to", " ": ""}.get(q, "about")


def value(m: re.Match) -> Decimal:
    return Decimal(m[1].replace(",", "")) * MULT.get((m[2] or "").lower(), 1)


def numbers(text: str) -> set[Decimal]:
    """'1,000' and '1000' are the same number, and so are '$400M' and '400 million'; '$5 billion' is not '$5 million'."""
    return {value(m) for m in NUM.finditer(text)}


def words(text: str) -> int:
    return len(text.split())


def extract(html: str, url: str) -> str:
    """Main text without menus, footers, banners, testimonials and fine print."""
    return trafilatura.extract(strip(html), url=url, favor_recall=True, include_comments=False) or "" if html else ""


def strip(html: str) -> str:
    """Cut nav, footer, sidebars, dialogs, quotes and boxes whose class or id says cookie/testimonial/legal..., so
    neither the model nor trafilatura (which keeps more with favor_recall) sees them."""
    try:
        tree = lxml_html.fromstring(html)
    except Exception:  # empty or not HTML
        return html
    cut = tree.xpath("//nav|//footer|//aside|//dialog|//blockquote|//*[@role='navigation' or @role='contentinfo' "
                     "or @role='dialog' or @aria-modal='true']")
    cut += [el for el in tree.xpath("//*[@class or @id]")
            if el.tag not in ("html", "body", "main") and BOX.search(f"{el.get('class', '')} {el.get('id', '')}")
            and not el.xpath(".//main|.//h1")]  # 'menu-open' on a page wrapper must not take the page with it
    for el in cut:
        if el.getparent() is not None:
            el.drop_tree()
    return lxml_html.tostring(tree, encoding="unicode")


def needs_browser(status: int, html: str, text: str) -> bool:
    return status == 0 or status >= 400 or words(text) < CFG["min_words"] or bool(SHELL.search(html))


def about_url(html: str, base: str) -> str | None:
    """Same-site link whose path starts a segment with about / our-story / who-we-are, or whose short text says one
    of those or 'our mission'. A path match wins, then a link that just says 'About', then the shortest URL."""
    host = urlparse(base).netloc.lower().removeprefix("www.")
    found = []
    for href, label in re.findall(r"<a\b[^>]*?\shref=[\"']?([^\"'\s>]+)[^>]*>(.*?)</a>", html, re.I | re.S):
        try:
            u = urldefrag(urljoin(base, href.strip()))[0].split("?")[0]
            p = urlparse(u)
        except ValueError:  # 'http://[object' and other broken links
            continue
        label = " ".join(re.sub(r"<[^>]+>", " ", label).split())
        if p.scheme not in ("http", "https") or p.netloc.lower().removeprefix("www.") != host or p.path.strip("/") == "":
            continue
        in_path = bool(ABOUT_PATH.search(p.path))
        if in_path or (len(label) < 30 and ABOUT.search(label)):
            exact = re.fullmatch(r"(about|about us|our story|who we are)", label, re.I)
            found.append((0 if in_path else 1 if exact else 2, len(u), u))
    return min(found)[2] if found else None


# ---------- checking the model's answer ----------

def verify(answer: Answer, sents: dict[str, tuple[str, str]], company: str) -> tuple[dict[str, list[Fact]], list[dict]]:
    """Keep a claim only if it cites 1 to max_sources sentences that exist, every number in it is in the cited text,
    enough of its words are (min_support in config), and so is part of every list item. Returns the kept facts and the
    dropped claims with the reason."""
    kept, dropped = {}, []
    for field in ("sells", "sells_to", "notable"):
        kept[field], seen = [], set()
        for c in getattr(answer, field):
            ids = list(dict.fromkeys(c.sources))
            if not ids:
                reason = "cites no sentence"
            elif len(ids) > CFG["max_sources"]:
                reason = f"cites more than {CFG['max_sources']} sentences"
            elif any(i not in sents for i in ids):
                reason = "cites a sentence id that doesn't exist"
            elif not (ids := [i for i in ids if relevant(c.text, sents[i][0], company)]):
                reason = "cites no sentence that shares a word with it"
            elif frozenset(ids) in seen:
                reason = "same sentences as an earlier fact in this section"
            elif not numbers_fit(c.text, cited := [sents[i][0] for i in ids], company):
                reason = "number not backed by the cited text"
            elif support(c.text, " ".join(cited), company) < CFG["min_support"]:
                reason = "too few of its words in the cited text"
            elif not items_fit(c.text, " ".join(cited), company):
                reason = "a list item with none of its words in the cited text"
            elif wrong := wording_fit(c.text, " ".join(cited), company):
                reason = wrong
            else:
                seen.add(frozenset(ids))
                kept[field].append(Fact(text=c.text, quotes=[Quote(text=t, url=u) for t, u in dict.fromkeys(sents[i] for i in ids)]))
                continue
            dropped.append({"field": field, **c.model_dump(), "reason": reason,
                            "cited": [sents[i][0] for i in dict.fromkeys(c.sources) if i in sents]})  # so a person can check the drop
    return kept, dropped


# ---------- fetching ----------

_browser, _browser_lock = None, asyncio.Lock()


async def browser():
    global _browser
    async with _browser_lock:
        if _browser is None:
            from playwright.async_api import async_playwright
            _browser = await (await async_playwright().start()).chromium.launch()
    return _browser


async def get_http(http: httpx.AsyncClient, url: str) -> tuple[int, str, str]:
    r = await http.get(url)
    if r.status_code == 429 or r.status_code >= 500:
        r.raise_for_status()  # retried
    return r.status_code, str(r.url), r.text


async def get_browser(url: str) -> tuple[int, str, str]:
    from playwright.async_api import TimeoutError as PWTimeout
    page = await (await browser()).new_page(user_agent=UA)
    try:
        r = await page.goto(url, wait_until="domcontentloaded", timeout=CFG["timeout_s"] * 1000)
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except PWTimeout:
            pass  # pages with endless trackers never go idle; what's rendered is enough
        return (r.status if r else 0), page.url, await page.content()
    finally:
        await page.close()


def transient(e: Exception) -> bool:
    """Timeouts, dropped connections, 408, 429 and 5xx may pass on a retry; a 401, a 404 or a bug won't."""
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    if isinstance(status, int):
        return status in (408, 429) or status >= 500
    return (isinstance(e, (httpx.TransportError, TimeoutError, ConnectionError))
            or any(w in type(e).__name__ for w in ("Timeout", "Connection")))


async def retry(fn, *args, wait=1):
    for attempt in range(CFG["retries"] + 1):
        try:
            return await fn(*args)
        except Exception as e:
            if attempt == CFG["retries"] or not transient(e):
                raise
            await asyncio.sleep(wait * 2 ** attempt)


async def load(http, url) -> dict:
    """Plain HTTP first; a headless browser only when that gives too little text or an error."""
    try:
        status, final, html = await retry(get_http, http, url)
    except Exception as e:
        status, final, html = getattr(getattr(e, "response", None), "status_code", 0), url, ""
    page = {"url": final, "html": html, "text": extract(html, final), "status": status, "via": "http"}
    tried = ""
    if needs_browser(status, html, page["text"]):
        try:
            b_status, b_final, b_html = await retry(get_browser, url)
            b_text = extract(b_html, b_final)
            tried = f"HTTP {b_status}, {words(b_text)} words"
            if b_status < 400 and (page["status"] >= 400 or page["status"] == 0 or words(b_text) > words(page["text"])):
                page = {"url": b_final, "html": b_html, "text": b_text, "status": b_status, "via": "browser"}
        except Exception as e:
            tried = f"{type(e).__name__}: {e}"
    if page["status"] == 0 or page["status"] >= 400 or words(page["text"]) < 20:
        raise RuntimeError(f"no readable text at {url} (HTTP {page['status']}; browser: {tried or 'not tried'})")
    if words(page["text"]) < 80 and re.search(r"can[’']?t (seem to )?find (the|this) page|page (was )?not found", page["text"], re.I):
        raise RuntimeError(f"{url} answered with a 'page not found' page (HTTP {page['status']}, via {page['via']})")
    return page


# ---------- the model ----------

_client = None


async def ask(user: str) -> tuple[str, int, int]:
    """Returns (reply, input tokens, output tokens). retry() does the retrying, so the SDK retries are off."""
    global _client
    if CFG["provider"] == "openai":
        import openai
        _client = _client or openai.AsyncOpenAI(  # base_url: any OpenAI-compatible API (Gemini, a local model...)
            base_url=CFG.get("base_url") or None, api_key=os.environ[KEY_ENV],
            max_retries=0, timeout=90)
        r = await _client.chat.completions.create(
            model=CFG["model"], response_format={"type": "json_object"}, max_completion_tokens=16000,
            **{k: CFG[k] for k in ("temperature", "reasoning_effort") if k in CFG},
            messages=[{"role": "system", "content": PROMPT}, {"role": "user", "content": user}])
        if r.choices[0].finish_reason == "length":
            raise RuntimeError("the model's reply was cut off at the token limit")
        u = r.usage  # some OpenAI-compatible APIs leave it out
        # Gemini's endpoint leaves thinking tokens out of completion_tokens but bills them as output; the total has them
        out = max(u.completion_tokens or 0, (u.total_tokens or 0) - (u.prompt_tokens or 0)) if u else 0
        return r.choices[0].message.content or "", u.prompt_tokens if u else 0, out
    import anthropic
    _client = _client or anthropic.AsyncAnthropic(api_key=os.environ[KEY_ENV], max_retries=0, timeout=90)
    r = await _client.messages.create(model=CFG["model"], max_tokens=16000, system=PROMPT,
                                      messages=[{"role": "user", "content": user}])
    if r.stop_reason == "max_tokens":
        raise RuntimeError("the model's reply was cut off at the token limit")
    return "".join(b.text for b in r.content if b.type == "text"), r.usage.input_tokens, r.usage.output_tokens


# ---------- one company ----------

async def research(http, sem, name: str, website: str) -> tuple[dict, Brief | None, list[dict]]:
    row = {"company": name, "website": website, "status": "ok", "error": "", "home_via": "", "about_url": "",
           "about_via": "", "sells": 0, "sells_to": 0, "facts": 0, "dropped": 0, "drop_reasons": "", "tokens_in": 0, "tokens_out": 0,
           "cost_usd": "", "seconds": 0.0}
    brief, dropped = None, []
    async with sem:
        t = time.monotonic()  # time per company, not counting the wait for a free slot
        try:
            if "://" not in website:
                website = "https://" + website
            pages = [("H", await load(http, website))]
            row["home_via"] = pages[0][1]["via"]
            a = about_url(pages[0][1]["html"], pages[0][1]["url"])
            if a and a.rstrip("/") != pages[0][1]["url"].rstrip("/"):
                row["about_url"] = a
                try:
                    about = await load(http, a)
                    if about["url"].rstrip("/") != pages[0][1]["url"].rstrip("/"):  # it may redirect home
                        pages.append(("A", about))
                        row["about_via"] = about["via"]
                except Exception as e:
                    row["about_via"] = f"failed: {e}"[:120]
            cap = CFG["max_sentences_per_page"]
            sents = {f"{p}{i}": (s, page["url"].split("?")[0]) for p, page in pages  # no tracking parameters
                     for i, s in enumerate(sentences(page["text"])[:cap], 1)}
            user = f"Company: {name}\nWebsite: {website}\n\n" + "\n".join(f"{k}: {s}" for k, (s, _) in sents.items())
            for attempt in range(2):  # one more try if the reply isn't valid JSON for the schema
                reply, tin, tout = await retry(ask, user, wait=10)  # per-minute quotas: wait 10, 20, 40 s
                row["tokens_in"] += tin
                row["tokens_out"] += tout
                try:
                    answer = Answer.model_validate_json(reply[reply.find("{"): reply.rfind("}") + 1])
                    break
                except ValidationError:
                    if attempt:
                        raise
            kept, dropped = verify(answer, sents, name)
            brief = Brief(company=name, website=website, **kept)
            row["sells"], row["sells_to"] = len(kept["sells"]), len(kept["sells_to"])
            row["facts"] = sum(len(v) for v in kept.values())
            row["dropped"] = len(dropped)
            row["drop_reasons"] = "; ".join(d["reason"] for d in dropped)
            if not row["facts"]:
                row["status"] = "no verified facts"
        except Exception as e:
            row["status"], row["error"] = "failed", textwrap.shorten(f"{type(e).__name__}: {e}", 300, placeholder="…")
    pin, pout = CFG["price_per_mtok"]
    row["cost_usd"] = f"{(row['tokens_in'] * pin + row['tokens_out'] * pout) / 1e6:.6f}"
    row["seconds"] = round(time.monotonic() - t, 1)
    print(f"{row['status']:>17}  {name}  ({row['facts']} facts, {row['dropped']} dropped, {row['seconds']} s)",
          file=sys.stderr)
    return row, brief, [{"company": name, **d} for d in dropped]


async def main(path: str):
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:  # -sig: Excel's CSVs start with a BOM
            recs = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(f)]
        companies = list(dict.fromkeys((r["name"], r["website"]) for r in recs if r.get("name") and r.get("website")))
    except (OSError, UnicodeDecodeError) as e:
        sys.exit(f"can't read {path}: {e} (save it as CSV UTF-8)")
    if not companies:
        sys.exit(f"no rows with name and website in {path}")
    if not os.environ.get(KEY_ENV):
        sys.exit(f"{KEY_ENV} is not set (config.toml picks the provider; see 'Run it' in the README)")
    global START
    START = time.monotonic()
    sem = asyncio.Semaphore(CFG["concurrency"])
    headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
    out = Path("out")
    out.mkdir(exist_ok=True)
    rows, log = [], None
    # each company is written as soon as it finishes, so a run stopped halfway keeps what it did
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=CFG["timeout_s"]) as http:
        with (open(out / "briefs.jsonl", "w", encoding="utf-8") as fb,
              open(out / "dropped.jsonl", "w", encoding="utf-8") as fd,
              open(out / "run.csv", "w", newline="", encoding="utf-8") as fr):
            for done in asyncio.as_completed([research(http, sem, n, w) for n, w in companies]):
                row, brief, dropped = await done
                if brief:
                    fb.write(brief.model_dump_json() + "\n")
                fd.writelines(json.dumps(d, ensure_ascii=False) + "\n" for d in dropped)  # with the reason
                if log is None:
                    log = csv.DictWriter(fr, fieldnames=list(row))
                    log.writeheader()
                log.writerow(row)
                for f in (fb, fd, fr):
                    f.flush()
                rows.append(row)
    if _browser:
        await _browser.close()
    print(json.dumps(summary(rows), indent=2))


def summary(rows: list[dict]) -> dict:
    ok = [r for r in rows if r["status"] == "ok"]
    secs = sorted(r["seconds"] for r in rows)
    reasons = {}
    for r in rows:
        for x in filter(None, r["drop_reasons"].split("; ")):
            reasons[x] = reasons.get(x, 0) + 1
    return {
        "companies": len(rows),
        "briefs_with_verified_facts": len(ok),
        "success_rate": f"{len(ok) / len(rows):.0%}",
        "briefs_saying_what_and_to_whom": sum(r["sells"] > 0 and r["sells_to"] > 0 for r in rows),
        "facts_kept": sum(r["facts"] for r in rows),
        "facts_dropped": sum(r["dropped"] for r in rows),
        "drop_reasons": reasons,
        "pages_read": sum(r["home_via"] in ("http", "browser") for r in rows) + sum(r["about_via"] in ("http", "browser") for r in rows),
        "pages_needing_browser": sum(r["home_via"] == "browser" for r in rows) + sum(r["about_via"] == "browser" for r in rows),
        "failed": {r["company"]: r["error"] for r in rows if r["status"] == "failed"},
        "cost_usd_total": round(sum(float(r["cost_usd"]) for r in rows), 4),
        "median_seconds": round(statistics.median([float(r["seconds"]) for r in rows if r["status"] != "failed"] or [0]), 1),
        "slowest_seconds": secs[-1],
        "wall_seconds": round(time.monotonic() - START, 1),
    }


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "companies.csv"))
