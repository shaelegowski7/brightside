"""Shop product name -> Amazon ASIN through Keepa's Product Finder, for shops
whose listing pages carry no barcode (Argos, Smyths, HotUKDeals titles).

Product Finder's title filter only returns products whose title contains
every keyword, as whole words. A shop's full product name rarely survives
that: Smyths writes "PS5" where Amazon writes "PlayStation 5", adds its own
sizes ("20cm") and catalogue numbers (Funko "1297"), and punctuation and
accents count as words ("Pokémon", "&", ":"). On 5 Dec 2026 162 of 229 Smyths
clearance names found nothing, and when something was found the first result
(the best seller) was often a different variant (another XSHOT blaster,
another Tommee Tippee bag).

So: build a short keyword query, fall back to shorter ones when nothing comes
back, then score every candidate by how many of the shop name's words its
title contains (platform included) and keep the best, not the first.
"""
import re
import unicodedata

from app import keepa_client
from app.matching import title_search_cache

STOP = set("""a an and the with by for of in on to x vs plus new exclusive original official edition series
assortment pack set piece pieces kids kid kids' toy toys age ages years year months month inch cm mm
black white pink blue green grey gray red yellow purple orange silver gold rose shale midnight almond stormy
tonal oatmeal star sky marl colour color multicolour""".split())
PLATFORM_ALIASES = [(r"\bps5\b", "playstation 5"), (r"\bps4\b", "playstation 4"),
                    (r"\bxbox series x\|s\b", "xbox series x")]
PLATFORMS = {"playstation", "xbox", "switch", "pc"}
SIZE = re.compile(r"\d+(?:\.\d+)?(?:cm|mm|ml|l|v|g|kg|w|pcs?)")
MIN_SCORE = 0.6      # share of the shop name's words the Amazon title must contain
CANDIDATES = 8


def words(text: str) -> list[str]:
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    for pat, rep in PLATFORM_ALIASES:
        s = re.sub(pat, rep, s)
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", s)


def keywords(name: str) -> list[str]:
    out = []
    for w in words(name):
        if w in STOP or SIZE.fullmatch(w) or w in out:
            continue
        out.append(w)
    return out


def queries(name: str) -> list[str]:
    """Product Finder queries, most specific first. Platform words and short
    numbers (Funko and catalogue numbers, "1:14" scales) are left out of the
    query, since Amazon often words them differently; scoring still uses them."""
    kw = [w for w in keywords(name) if w not in PLATFORMS and len(w) >= 2 and not (w.isdigit() and len(w) < 5)]
    qs = [kw[:6], kw[:4], sorted(kw, key=len, reverse=True)[:3]]
    out = []
    for q in qs:
        s = " ".join(q)
        if len(q) >= 2 and s not in out:
            out.append(s)
    return out or ([" ".join(kw)] if kw else [])


_DF: dict[str, int] = {}


def set_corpus(names: list[str]) -> None:
    """Word counts across the batch of shop names being matched. A word found
    in only one name ("Gina", "Blaze", "Starfire", "Destruction") is what tells
    that product apart from its siblings, so score() insists on it."""
    _DF.clear()
    for n in names:
        for w in set(keywords(n)):
            _DF[w] = _DF.get(w, 0) + 1


def distinctive(name: str) -> list[str]:
    # Digits count when they're 3+ long: "007" (First Light) is what separates
    # one limited-edition DualSense from another (5 Dec: it matched Ghost of Yotei).
    return [w for w in keywords(name) if _DF.get(w) == 1 and w not in PLATFORMS
            and (len(w) >= 3 if w.isdigit() else len(w) >= 4)]


def score(name: str, title: str) -> float:
    src = set(keywords(name))
    if not src:
        return 0.0
    t = set(words(title))
    s = len(src & t) / len(src)
    src_plat, t_plat = src & PLATFORMS, t & PLATFORMS
    if src_plat and t_plat and not (src_plat & t_plat):
        s -= 0.5      # PS5 game matched to the Xbox listing
    d = distinctive(name)
    if d and sum(w in t for w in d) / len(d) < 0.5:
        # 5 Dec: Squishmallows "Gina" matched "Jericho", Sonic x DC "Blaze"
        # matched "Rouge" -- same brand words, different character.
        s = min(s, MIN_SCORE - 0.01)
    return s


def match(db, client, name: str):
    """(Stage1Result, score, query) for the best Amazon match, or (None, 0, query)."""
    key = "tm:" + name
    hit, cached = title_search_cache.get_cached(db, key)
    if hit:
        if not cached:
            return None, 0.0, "(cached: none)"
        r = keepa_client.stage1_screen(db, [cached], is_ean=False).get(cached)
        return r, score(name, (r.title if r else "") or ""), "(cached)"
    asins, used = [], ""
    for q in queries(name):
        used = q
        asins = client.product_finder({"title": q}, domain=keepa_client.KEEPA_DOMAIN, wait=True,
                                      n_products=CANDIDATES) or []
        if asins:
            break
    if not asins:
        title_search_cache.record(db, key, None)
        return None, 0.0, used
    s1 = keepa_client.stage1_screen(db, asins[:CANDIDATES], is_ean=False)
    scored = sorted(((score(name, r.title or ""), a) for a, r in s1.items() if r), reverse=True)
    if not scored:
        title_search_cache.record(db, key, None)
        return None, 0.0, used
    best_score, best = scored[0]
    title_search_cache.record(db, key, best if best_score >= MIN_SCORE else None)
    return s1[best], best_score, used
