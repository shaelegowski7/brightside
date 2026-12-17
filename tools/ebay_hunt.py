"""eBay -> Amazon on OA criteria v2 (vault: Projects/Brightside/OA Criteria v2.md).

Searches eBay UK (new, Buy It Now, located in GB) for each candidate product,
screens on price, then judges the cheap ones live with tools/oa_finder.assess()
at the eBay price (price + postage). While Amazon is out of stock the max is
the window max, which is how the first find worked: LEGO 76449 at £29.49 on
31 Oct 2026, Amazon out and selling at £55, window max £29.58.

    python tools/ebay_hunt.py <out.json> <candidates.json> [<candidates.json> ...] [--unconfirmed-demand]
                              [--skip-failed <earlier ebay_hunt/window_check.json> ...] [--dry-run]

Candidate files are lists (or {"rows": {...}}) of dicts with at least asin,
title and brand; LEGO rows may carry "set", any row may carry "eans". The
LEGO stock-out sheet (stockout_sheet.py) and oa_finder.py output both work.

eBay: Browse API with an application token (EBAY_CLIENT_ID / SECRET from
.env); free, 5,000 calls a day. Keepa: one full offers query per screened
product. Quota: every call is counted in ebay_calls.json and the run stops at
EBAY_DAILY_BUDGET (env var, default 4800 of the 5,000 default limit); searches
are cached 12 hours in ebay_search_cache.json, so re-running costs nothing for
products already searched.

Only shop-condition stock: box-damaged, opened, used, parts and
accessory listings are filtered out by title.

No call is spent on a product that can't pass whatever eBay charges (3 Nov:
80% of 2 Nov's 4,434 searches found nothing at all):
- Amazon's own brands (Amazon, Ring, Blink, eero): restricted for us.
- Products already turned down (REJECTED).
- Out-of-season stock (stale_seasonal): last year's advent calendars,
  calendars and annuals, and any advent calendar from 10 Dec to February.
  (No price floor since 17 Dec 2026: Shae, "under £8 could still be a
  bargain"; the £3 / 10% money rule decides.)
- --skip-failed: an earlier Keepa check (ebay_hunt / window_check output)
  failed it on the Amazon side. That verdict doesn't depend on the buy price,
  or its max is too far under the Amazon price for any complete new listing.
- A search that found nothing on eBay is trusted for EMPTY_TTL (7 days), so
  a barcode nobody lists is searched about once a week, not daily. On 4 Nov
  2026, re-searching 618 products that had been empty two days earlier found
  one listing (a £142 pan), so a shorter wait mostly wastes calls.
- A search whose cheapest acceptable listing was at least DEAR_RATIO (90%) of
  the Amazon price is trusted for DEAR_TTL (3 days); closer ones are re-priced
  after SEARCH_TTL (12 hours).
--dry-run prints how many searches a run would make, and makes none.

--keyword searches by name instead of barcode: brand + model code when the
Amazon title has one, otherwise brand + the product name at the head of the
title (name_query). eBay's barcode search only finds listings whose seller
entered the barcode: on 17 Dec 2026 it found 2 of the 20 YubiKey 5 NFC
listings a name search found. A name-only match is flagged "matched by name"
so it is checked by hand before it counts as a buy.

Multi-variant listings: a search result shows the cheapest option's price
(17 Dec: "YubiKey 5 NFC & Security Key NFC" at £22.02 was the Security Key;
the 5 NFC option was £41.78). A BUY/CLOSE on such a listing is re-priced on
the matching option (pick_variant: barcode first, then model code or name),
or flagged when no option can be matched.
"""
import argparse
import base64
import json
import os
import re
import sys
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.oa_finder import MIN_PER_SELLER, MIN_PROFIT, MIN_ROI, TARGET_ROI, assess  # noqa: E402

# --unconfirmed-demand: badge-less products need SellerAmp to show at least
# this many sales a month (and MIN_PER_SELLER per FBA seller) before buying.
UNCONFIRMED_MIN_MONTHLY = 5   # was 25; Shae, 28 Nov: 5+/mo is enough for a profitable item
from tools.scan_asin_list import _use_local_db  # noqa: E402

SCREEN_RATIO = 0.80   # eBay total must be under this share of the best Amazon price we know of to get a Keepa check
# Amazon's own brands: restricted for this account even though they're on the
# approved list (Blink doorbells 31 Oct-2 Nov, Ring 2 Nov).
OWN_BRANDS = {"amazon", "ring", "blink", "eero"}
# Products Shae has turned down; they're never searched again.
REJECTED = {
    "B0002JHA3O": "Rico soprano sax reeds: SellerAmp private-label flag (1 Nov)",
    "B0BN4BQ1DM": "Tapo C225 German-titled duplicate listing; Amazon sells it at £44.99 on the main one (2 Nov)",
    "B0BSKZ8HVD": "ASUS B650EM MAX GAMING WIFI: Shae called it a dud (3 Nov; 0 offers, PL warning, 21 drops/90d)",
    # Gated for us at ASIN level although the brand checked open (SP-API
    # APPROVAL_REQUIRED). Remove an entry if that approval comes through.
    "B0FHJ1QRQT": "eufyCam outdoor camera: APPROVAL_REQUIRED (6 Nov)",
    "B09XBPKD97": "SCI-MX Total Protein 900g: needs approval in Seller Central (6 Nov)",
    "B07Y8GLRHD": "Jellycat Amuseable Croissant: APPROVAL_REQUIRED (7 Nov)",
    "B0DC84J6YS": "Jellycat Bashful Red Love Heart Bunny: APPROVAL_REQUIRED (7 Nov)",
    "B0FNWZ81F1": "Jellycat Halloween Broox Bat: APPROVAL_REQUIRED (7 Nov)",
    "B0FVTXP4G4": "Albee Bee by Jellycat: APPROVAL_REQUIRED (7 Nov)",
    "B07Z9M5LQZ": "Jellycat Smudge Rabbit Tiny: APPROVAL_REQUIRED (9 Nov)",
    "B0020K966M": "Fluval U1 filter: every barcode match is U-series filter media, not the filter (7 and 9 Nov)",
    "B09RZZZ1Z1": "Scalextric C1432M 1980's Grand Prix: APPROVAL_REQUIRED (10 Nov)",
    "B000UXZQ42": "Logitech H390 headset: APPROVAL_REQUIRED (11 Nov)",
    "B08GZ3DRLW": "Game & Watch Super Mario Bros: APPROVAL_REQUIRED (12 Nov)",
    "B0DK5FH9L8": "eufy SoloCam E30: APPROVAL_REQUIRED (12 Nov)",
    "B0D98T6RJJ": "Funko POP Rides House of the Dragon Aegon: APPROVAL_REQUIRED (12 Nov)",
    "B07D4RN9NH": "Crayola Twistables 50 pencils: APPROVAL_REQUIRED (13 Nov)",
    "B0DT5146M3": "Bburago Pit Stop McLaren MCL38 Norris: APPROVAL_REQUIRED (13 Nov)",
    "B0C277MHX7": "eufy S220 SoloCam 2-pack: APPROVAL_REQUIRED (13 Nov)",
    "B096W27VNC": "Pokemon: Brilliant Diamond (Nintendo Switch): APPROVAL_REQUIRED (12 Nov)",
    "B0BV9SV2WV": "amiibo Link: Tears of the Kingdom: APPROVAL_REQUIRED (12 Nov)",
    "B0BTDLF9RB": "Minecraft Legends Deluxe Edition (Nintendo Switc: APPROVAL_REQUIRED (12 Nov)",
    "B09S77J9TX": "Mario Strikers: Battle League Football (Nintendo: APPROVAL_REQUIRED (12 Nov)",
    "B0BX2P43PX": "Nintendo Pokemon Go Plus +: APPROVAL_REQUIRED (12 Nov)",
    "B00NBK5JHK": "Yves Saint Laurent Black Opium Edp Spray 90 ml 9: NOT_ELIGIBLE (12 Nov)",
    "B0CFWQF39W": "Yves Saint Laurent MYSLF Eau de Parfum 100ml: NOT_ELIGIBLE (12 Nov)",
    "B09NP2P25T": "Barbie Fashionistas Ultimate Closet Portable Fas: APPROVAL_REQUIRED (12 Nov)",
    "B01N4ND1T2": "Nintendo Switch: APPROVAL_REQUIRED (12 Nov)",
    "B083T58PKM": "Learning Resources Botley 2.0 Coding Robot STEM: APPROVAL_REQUIRED (12 Nov)",
    "B0F3JNJXQ5": "Nintendo Switch 2 Camera: APPROVAL_REQUIRED (12 Nov)",
    "B0BXRK4BP2": "POP Funko TV: Netflix Stranger Things: APPROVAL_REQUIRED (12 Nov)",
    "B00067U6R4": "Gibsons 221B Baker Street Mystery Board Game: APPROVAL_REQUIRED (12 Nov)",
    "B07J3G2F9H": "Nintendo Mario Kart 8 Luigi Mini Anti-Gravity RC: APPROVAL_REQUIRED (12 Nov)",
    "B074PR845Q": "Yves Saint Laurent Black Opium Eau De Parfum 50m: APPROVAL_REQUIRED (12 Nov)",
    "B0BLT6F5VY": "Fantasy Flight Games| Star Wars: The Deck-Buildi: APPROVAL_REQUIRED (12 Nov)",
    "B0CW7443Y3": "Thames & Kosmos Science Advent Calendar Vol. 2 (: APPROVAL_REQUIRED (12 Nov)",
    "B0DXGPHGGG": "Bratz x Mean Girls Spring Fling Doll Janis: APPROVAL_REQUIRED (12 Nov)",
    "B0DM6DJC7Y": "Ninja Blast Max 570ml Portable Blender, 3 Functi: APPROVAL_REQUIRED (12 Nov)",
    "B0DM6GWM46": "Ninja Blast Max 570ml Portable Blender, 3 Functi: APPROVAL_REQUIRED (12 Nov)",
    "B0F3XG9VHK": "eufy Security eufyCam E40 Add-On Camera, Solar S: APPROVAL_REQUIRED (12 Nov)",
    "B088TT4KTT": "Ninja 2-in-1 Blender with 3 Automatic Programmes: APPROVAL_REQUIRED (12 Nov)",
    "B01J4NB6CO": "Asmodee: APPROVAL_REQUIRED (12 Nov)",
    "B07XCC3GDX": "eufy Security eufyCam 2C Wireless Home Security: APPROVAL_REQUIRED (12 Nov)",
    "B0FR9G4N9S": "Metroid Prime 4: Beyond: APPROVAL_REQUIRED (12 Nov)",
    "B0DQLN8CK6": "Fisher-Price Little People Disney Princess Pull-: APPROVAL_REQUIRED (12 Nov)",
    "B09QLHBWT4": "Fisher-Price DJ Bouncin’ Beats, Baby Toy, UK Eng: APPROVAL_REQUIRED (12 Nov)",
    "B0FJRQWQLN": "Peppa Pig Whizz Around Peppa’s Runabout Town Set: APPROVAL_REQUIRED (12 Nov)",
    "B088X4YC4X": "TOMY Screwball Scramble Level 2: APPROVAL_REQUIRED (12 Nov)",
    "B0FHL2SB62": "Marvel Legends Series Wolverine, Marvel Studios': APPROVAL_REQUIRED (12 Nov)",
    "B0DLBWLCFH": "Barbie Fashionistas Ken Doll #241 with Blonde Ha: APPROVAL_REQUIRED (12 Nov)",
    "B0FBWRDGM8": "Imaginext Disney and Pixar Toy Story Garbage Tru: APPROVAL_REQUIRED (12 Nov)",
    "B07T4KFV73": "Ravensburger Jaws Family Strategy Game for Adult: APPROVAL_REQUIRED (12 Nov)",
    "B0G1TXHCM1": "Marvel Legends Series Hulk, Spider-Man: Brand Ne: APPROVAL_REQUIRED (12 Nov)",
    "B0G1TXWSG4": "Marvel Legends Series Spider-Man, Spider-Man: Br: APPROVAL_REQUIRED (12 Nov)",
    "B0H4R7W5YM": "Fire Emblem: Fortune's Weave Dagdan Collection: APPROVAL_REQUIRED (12 Nov)",
    "B0DXGRBRV3": "Bratz Very Merry Cloe: APPROVAL_REQUIRED (12 Nov)",
    "B0G44WMYL7": "Barbie Pets Skate and Run Brunette Doll: APPROVAL_REQUIRED (12 Nov)",
    "B0G21TMWS8": "Squishmallows Original 12-inch Gio the Grey Spec: APPROVAL_REQUIRED (12 Nov)",
    "B0BCWV6H3B": "FireAngel FA3820 twin pack: every eBay barcode hit is a single alarm (19 and 22 Nov)",
    "B0CPN9X2KL": "Exploding Kittens Danger Danger: restricted in SellerAmp (3 Dec)",
    "B0BSHZ9TGW": "Thames & Kosmos LOTR Adventure to Mount Doom: restricted (before 4 Dec)",
}
# eBay listings already opened and found to be something else. Dropped so they
# stop costing a Keepa check each day. (The product itself is still searched.)
BAD_LISTINGS = {
    "227507620210": "Theonia collagen: the listing is labelled Hey Nutrition (3 Nov)",
    "318860890773": "Ninja BN750UK: the blender cup and lid only (3 Nov)",
    "840059056244": "Ninja Detect TB201UK: the motor base only, model XBASETB201UK, no jug (17 Dec)",
    "366763364827": "Belkin Pro iPad case: a generic 'Magic-Style' case (3 Nov)",
    "354008966818": "Kodak Gold 120: a 2-pack against Amazon's 5-pack (4 Nov)",
    "960150280960": "LEGO 76316: the Galactus figure only (4 Nov)",
    "406870642417": "LEGO 42154: a clone, polybag, made in China (4 Nov)",
    "147662559612": "Pokemon Worlds deck: the 2025 deck against Amazon's 2024 one (5 Nov)",
    "336780017058": "Pokemon Shrouded Fable: a Pecharunt 3-pack blister, not the Kingambit collection (5 Nov)",
    "336704514997": "LEGO 21267: listed New but photographed built, figures out of the box (6 Nov)",
    "287675309814": "YSL Black Opium 50ml: private seller at 80% positive with a stack of boxes; fake risk (6 Nov)",
    "398428033510": "Integral 8GB SO-DIMM: photo shows a Samsung 4GB stick in the Integral pack, 'HP 4GB' handwritten (6 Nov)",
    "134414022378": "Fluval Poly-Max filter media for U2/U3/U4, not the Fluval U1 filter it barcode-matched (7 Nov)",
    "940041538936": "Russell Hobbs 24440 steam generator: photos show the box opened and the iron out (9 Nov)",
    "323496386759": "Zone valve head that 'can replace' Honeywell V4043H1056, not the Honeywell valve (9 Nov)",
    "377332633103": "Pokémon Gem Vol. 4: a set of 13 single cards, not the booster box (9 Nov)",
    "920030378678": "Aico Ei630iRF: a bare alarm head with no retail box, electrician's spare (9 Nov)",
    "332838196690": "Zone valve actuator head that 'replaces' Honeywell, not the Honeywell valve (10 Nov)",
    "147647261853": "Titled LEGO 75304 but the item specifics and photo are the 75307 Advent Calendar (10 Nov)",
    "321992036368": "Hansen synchronous motor 'for Honeywell' zone valve, a part (11 Nov)",
    "161702873932": "fixtheboguk zone valve head that 'can replace' Honeywell V4043H1106 (11 Nov)",
    "151678646532": "fixtheboguk zone valve head that 'can replace' Honeywell V4043H1056 (11 Nov)",
    "181744225689": "fixtheboguk 3-port head that 'can replace' Honeywell V4043H1056 (11 Nov)",
    "128179898334": "Integral 8GB SO-DIMM: photos show the clamshell opened and the label torn (12 Nov)",
    "158334828566": "Persona 5 Royal Switch: a messaged download key, not the boxed game (12 Nov)",
    "146222986920": "Honeywell V4043H1056: listed New but photographed loose with no box (12 Nov)",
    "298496337759": "WWE Bloodline Rules playset: listed New but photographed loose with no box (12 Nov)",
    "178195308759": "Titled LEGO 43268 but the box and MPN are 43280 Beach Fun with Lilo & Stitch, a 113-piece 4+ set (12 Nov)",
    "257470655179": "Banico zone valve head that 'can replace' Honeywell V4043H1056 (12 Nov)",
    "375270112121": "Karcher RM110: a single 1L bottle against Amazon's 6 x 1L pack (13 Nov)",
    "257847652620": "Tapo C410: a single camera against Amazon's 2-pack (13 Nov)",
    "186980909779": "Zone valve head that 'replaces' Honeywell V4043H1056 (13 Nov)",
    "128016953559": "4 mixed Chinese Pokémon packs, not the Gem Vol. 4 CBB4C box (16 Nov)",
    "297989345883": "plain black RS120 in the yellow box, not the RS120 ARGB White (17 Nov)",
    "126841348115": "Barbie Chelsea Can Be Toy Store playset, not the Hot Wheels City Shark set (17 Nov)",
    "168854527618": "Honeywell V4043H overhaul & conversion kit, not the V4043H1056 zone valve (18 Nov)",
    "318887804783": "10 loose Pokémon Gem Vol. 4 packs, not the CBB4C box (18 Nov)",
    "227619878717": "unbranded valve that 'fits Honeywell V4043H', not the Honeywell V4043H1056 (19 Nov)",
    "237185817989": "storage case for the TP-Link M7000, not the MiFi router (19 Nov)",
    "318625896513": "single FireAngel FA3820; B0BCWV6H3B is the twin pack (19 Nov)",
    "336897663460": "Honeywell R200C-1 with '7 year life left' (old stock) (19 Nov)",
    "147693930608": "titled LEGO 76325 but item specifics say set 76356 (Venom bust, 413 pcs), not the Quinjet (23 Nov)",
    "366827813553": "titled LEGO 76325 but item specifics say set 76356 (Venom bust, 413 pcs), not the Quinjet (23 Nov)",
    "147698781861": "jeempo-75 relist: titled LEGO 76325, item specifics say set 76356 (Venom bust) (27 Nov)",
    "227316756503": "Chinese Pokemon Gem Vol.4 'Flutter Mane 6 cards set', loose cards, not the sealed product (27 Nov)",
    "354689100150": "'Kraftform Kompakt' bit set with Brand 'Unbranded' and no Wera in the title: not proven Wera (28 Nov)",
    "227627731382": "LEGO 43015 Messi: used, rebuilt, no box or instructions, item type Incomplete Set (28 Nov)",
    "327476717070": "Ninja DZ300UK at £108.26, mawj_shop: MPN 'DZ400UKREF, DZ300UK' (REF = refurbished?), 67 fb, no returns (27 Nov)",
    "327399102532": "a Jabra QD-to-3.5mm cable (EAN 5706991005622) that matched the ASUS TUF 850W PSU B0BK541686 (28 Nov)",
    "327328710750": "VTech Kidizoom Duo 5.0 'Benelux Version', 'New But Packing Damaged': not the UK 507153 (28 Nov)",
    "860073389581": "regular Black Opium EDP 75ml, matched to Black Opium Illicit Green 75ml B09R29YM1G (28 Nov)",
    "257873596339": "Hot Wheels City MEGA Garage (box photo, 40+ cars, 70cm) carrying the Ultimate Garage barcode GJL14 (30 Nov)",
    "157378013796": "Hot Wheels City MEGA Garage carrying the Ultimate Garage barcode GJL14, sajijar0 (30 Nov)",
    "407067494277": "LEGO 42204: 'Box torn' (30 Nov)",
    "137901652738": "Logitech Crayon, anz-brands: 'box opened for photos' (30 Nov)",
    "377657649750": "Ninja DZ300UK, techtrustcore: MPN 'DZ400UKREF, DZ300UK', as on the mawj_shop listing (30 Nov)",
}
# Sellers whose every listing is suspect, e.g. LEGO clones sold under LEGO titles.
BAD_SELLERS = {
    "the_unreal_itemshop": "sells LEGO-compatible copies as LEGO; feedback says 'not real Lego but a copy' (10 Nov)",
    "offtek.memory": "sells RAM titled with the motherboard or laptop it fits ('8GB RAM Memory Asus B550-F') (11 Nov)",
    "abisvix": "'LEGO 31136 NEW & SEALED' is a 'mini building blocks set' with no original box: a clone (22 Nov)",
    "shahbabaltd01": "same clone listing as abisvix: 'LEGO 31136 NEW & SEALED', 'No Original Box', 'Mini Building Blocks Set' (23 Nov)",
    "pakchau-27": "'LEGO 31136 (NEW & SEALED)' whose description calls it a 'BEAST KINGDOM toy': a clone (27 Nov)",
    "jeempo-75": "keeps listing the Venom bust (76356) under the Quinjet's set number 76325 (23 and 27 Nov)",
    "mati-2027": "'LEGO Botanicals Peace Lily 11504' that is 'a Led Lighting Kit only', no set (28 Nov)",
    "bricksaretheway": "'Not Lego 75375': sells alternative-brand copies (30 Nov)",
}
YEAR = re.compile(r"\b20[1-3]\d\b")
BAD = re.compile(
    r"damage|damaged|dent|crush|box wear|worn box|tatty|opened|open box|used|pre-?owned|minifig|instructions? only|"
    # 30 Nov: "... Brick Set Not Lego 75375", "(not LEGO)", "Alt Brand", "Box torn"
    r"\bnot lego\b|\balt(?:ernative)? brand\b|\btorn\b|"
    r"sticker|display (?:case|stand|frame)|light(?:ing)? kit|\bled\b|wall mount|bricks only|no box|without box|"
    r"incomplete|spares|for parts|compatible|\bmoc\b|unbranded|custom|replica|empty box|box only|faulty|"
    r"read desc|see desc|job lot|bundle|joblot|bulk|wholesale lot|polybag only|"
    # minifigure codes: SW1234 (Star Wars), NJO1039 (3 Nov: "Zane Dragon Form | Set 71854" at £13.06), SH, HP, CTY...
    r"instruction|manual|booklet|mini ?figures?\b|figures? only|\b(?:sw|njo|sh|hp|cty|jw|col|dis|lor|frnd|idea)\d{3,4}\b|"
    r"\bfrom (?:the |set )|\bplate \d|"
    r"\bbrick \d|\bbar \d|flag|banner|\bpcs from|spare|replacement|key ?chain|key ?ring|magnet|"
    # 31 Oct second pass: "Car Only No Minfigures", "Build only", "NO Mosasaurus",
    # "Rear Carriage", "Wall Display for LEGO", "Vase for LEGO", "part - torso"
    r"\bonly\b|\bno (?:mini|fig|box|figure|minf)|\bno [A-Z][a-z]+|\bwithout\b|\bcarriage\b|display|\bvase\b|"
    r"\bparts?\b|\btorso\b|\bfor lego\b|\bfits lego\b|\blot\b|\bsheet\b|\bwings?\b(?=.*\bsets?\b)|"
    # 1 Nov: "30 LEGO parts tile 2x1 printed from MINECRAFT 21267"
    r"\btiles?\b|printed from|"
    # 1 Nov: "Smart Darth Vader figure from 75421"
    r"figure from|\bfrom \d{4,6}\b", re.I)
# Amazon LEGO listings that are two sets sold together; a search on the first
# set number finds that set alone (1 Nov: "TIE Fighter All-In-One Set 75421 &
# Luke's Landspeeder", "42161 Lamborghini ... & Technic Mercedes-AMG F1 W14",
# 2 Nov: "Millenium Falcon 25th Anniversary ... Set & 75328 ... Mandalorian Helmet").
LEGO_BUNDLE = re.compile(r"\bbundle\b|\bset \d{5}\s*(?:&|\band\b)|&\s*(?:lego|technic|star wars|city|duplo|\d{5})\b", re.I)
# A title naming other 5-digit sets is a different set or a part that lists
# what it fits (1 Nov: "LEGO City 60469 Central Train Station ... 60337 60197"
# passed as 60337 at £89.09).
SET_NO = re.compile(r"\b\d{5}\b")
# The same barcode search returns other sizes (1 Nov: amika The Kure 250ml on
# Amazon, 100ml on eBay at £15.88). Both titles state a size in the same unit
# and none of them agree -> different product.
SIZE = re.compile(r"(\d+(?:\.\d+)?)\s?(ml|l|ltr|litre|g|kg|oz)\b", re.I)
_UNIT = {"ml": ("ml", 1), "l": ("ml", 1000), "ltr": ("ml", 1000), "litre": ("ml", 1000),
         "g": ("g", 1), "kg": ("g", 1000), "oz": ("oz", 1)}


def _sizes(text: str | None) -> set[tuple[str, int]]:
    return {(_UNIT[u.lower()][0], round(float(n) * _UNIT[u.lower()][1])) for n, u in SIZE.findall(text or "")}


def size_mismatch(amazon_title: str | None, ebay_title: str) -> bool:
    a, e = _sizes(amazon_title), _sizes(ebay_title)
    return any(not ({v for d2, v in a if d2 == d} & {v for d2, v in e if d2 == d})
               for d in {d for d, _ in a} & {d for d, _ in e})


# Barcode searches also return sibling models and colours (1 Nov: Amazon
# "Glorious Model O- ... (Matte White)", eBay "Glorious Model D- ... Glossy
# White" at £20.37). Both titles name a model / a colour and none agree ->
# different product. A title that names neither is left alone.
MODEL = re.compile(r"\bmodel\s+([a-z0-9]+)", re.I)
COLOUR = re.compile(r"\b(black|white|silver|grey|gray|blue|red|green|pink|purple|gold|yellow|orange|brown|beige|"
                    r"navy|rose gold|space gr[ae]y)\b", re.I)


# Single instrument strings: the note is the product (1 Nov: Amazon Helicore
# "Bass Single A String", eBay "3/4 Double Bass G String"). Case-sensitive so
# "a string" (the article) doesn't count.
STRING_NOTE = re.compile(r"\b([A-G]) [Ss]tring\b")


def _norm_colour(c: str) -> str:
    return {"gray": "grey", "space gray": "space grey"}.get(c.lower(), c.lower())


def variant_mismatch(amazon_title: str | None, ebay_title: str) -> bool:
    for pat, norm in ((MODEL, str.lower), (COLOUR, _norm_colour), (STRING_NOTE, str)):
        a = {norm(m) for m in pat.findall(amazon_title or "")}
        e = {norm(m) for m in pat.findall(ebay_title)}
        if a and e and not a & e:
            return True
    # matte vs glossy is a finish, not a colour: both stated and different -> mismatch
    fa = {f for f in ("matte", "glossy") if f in (amazon_title or "").lower()}
    fe = {f for f in ("matte", "glossy") if f in ebay_title.lower()}
    return bool(fa and fe and not fa & fe)
# A complete new item is never this far under the Amazon price; anything
# cheaper is a part, a manual or a minifigure that named the set (31 Oct:
# "Instruction 75393" at £3.95, "Plate 2x2 from 11384" at £4.49).
MIN_SHARE_OF_AMAZON = 0.40


# --- eBay Browse quota -------------------------------------------------------
# Default limit is 5,000 calls/day, reset at midnight Pacific (07:00 UK in
# late Oct, 08:00 after the US clocks go back). 31 Oct 2026 ran it to zero
# (HTTP 429), partly through duplicate runs. So every call is counted in a
# file shared by all runs, searches are cached, and the scan stops at
# EBAY_DAILY_BUDGET instead of finding out from a 429. Raise the budget in
# .env once the Application Growth Check has been approved.
BUDGET = int(os.environ.get("EBAY_DAILY_BUDGET", 4800))
SEARCH_TTL = 12 * 3600   # a listing priced under the Amazon price is gone or repriced within hours; a day-old "no" is still good
EMPTY_TTL = 7 * 24 * 3600   # "nothing on eBay at all" rarely changes: 1 of 618 had a listing two days later (4 Nov)
# Listings all priced near or over Amazon's price don't get cheap overnight: of
# 1,092 such searches on 3 Nov, 1 had a listing under 80% of Amazon on 4 Nov.
# Those are trusted for DEAR_TTL; anything closer is re-priced after SEARCH_TTL.
DEAR_TTL = 3 * 24 * 3600
DEAR_RATIO = 0.90
CALLS_FILE = ROOT / "ebay_calls.json"
CACHE_FILE = ROOT / "ebay_search_cache.json"
KEEP = ("title", "price", "shippingOptions", "legacyItemId", "itemWebUrl", "seller", "categories", "buyingOptions",
        "itemGroupHref", "itemGroupType")
# 4 Nov: "Lego 76316 Galactus Figure NEW" (£27.72 against a £29.76 max) was just
# the big figure from the set, filed by the seller under Bricks, Pieces & Parts.
# The title can't tell it apart (Amazon calls the whole set a "Construction
# Figure"), but eBay's category can, at no extra call.
LEGO_PART_CATEGORY = re.compile(r"pieces|parts|minifig", re.I)
_lock = threading.Lock()
_stats = {"calls": 0, "cache_hits": 0, "skipped": 0}
_cache: dict = {}
_exhausted = False


def _quota_day() -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    except Exception:   # no tzdata: fixed PST, off by an hour in summer
        return datetime.now(timezone(timedelta(hours=-8))).date().isoformat()


def _counter() -> dict:
    try:
        d = json.loads(CALLS_FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    return d if d.get("day") == _quota_day() else {"day": _quota_day(), "used": 0}


def _spend() -> bool:
    """Count one call against today's budget; False when it is spent."""
    with _lock:
        d = _counter()
        if d["used"] >= BUDGET:
            return False
        d["used"] += 1
        CALLS_FILE.write_text(json.dumps(d), encoding="utf-8")
        _stats["calls"] += 1
        return True


def sync_quota(tok: str) -> None:
    """Raise the local count to what eBay says is spent (other scripts or an
    earlier run elsewhere also draw on the same 5,000)."""
    try:
        r = requests.get("https://api.ebay.com/developer/analytics/v1_beta/rate_limit",
                         headers={"Authorization": f"Bearer {tok}"}, params={"api_context": "buy", "api_name": "Browse"},
                         timeout=30)
        rate = r.json()["rateLimits"][0]["resources"][0]["rates"][0]
        spent = int(rate["limit"]) - int(rate["remaining"])
    except Exception as e:
        print(f"[EBAY] could not read eBay's rate limit ({e!r}); trusting the local count", flush=True)
        return
    # 28 Nov 2026: at 08:02 UK, two minutes after the midnight-Pacific reset,
    # eBay's analytics still reported the previous day's 4,780 calls spent
    # (it showed 0 by 08:04). Copying that stale count blocked a fresh day's
    # run after 20 calls. Right after the reset, the shared local count is the
    # truth.
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        since_reset = now.hour * 60 + now.minute
    except Exception:
        since_reset = 24 * 60
    if since_reset < 15 and spent > _counter()["used"]:
        print(f"[EBAY] eBay reports {spent} spent {since_reset} min after the reset; its count lags, "
              f"so trusting the local count", flush=True)
        return
    with _lock:
        d = _counter()
        d["used"] = max(d["used"], spent)
        CALLS_FILE.write_text(json.dumps(d), encoding="utf-8")
    print(f"[EBAY] eBay reports {rate['remaining']}/{rate['limit']} calls left; local budget "
          f"{max(0, BUDGET - d['used'])} of {BUDGET} left today", flush=True)


def _api_get(tok: str, path: str, params: dict) -> dict | None:
    """One counted Browse call. None = not made or not answered (budget spent,
    429, network); {} = answered but not usable. Neither is cached."""
    global _exhausted
    if _exhausted or not _spend():
        _stats["skipped"] += 1
        return None
    hdr = {"Authorization": f"Bearer {tok}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_GB"}
    try:
        r = requests.get(f"https://api.ebay.com/buy/browse/v1/{path}", headers=hdr, params=params, timeout=30)
    except Exception:
        return None
    if r.status_code == 429:
        _exhausted = True
        print("[EBAY] HTTP 429: daily quota is gone, stopping eBay calls", flush=True)
        return None
    return r.json() if r.status_code == 200 else {}


def _load_cache() -> None:
    try:
        raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    now = time.time()
    _cache.update({k: v for k, v in raw.items() if now - v["at"] < (DEAR_TTL if v["items"] else EMPTY_TTL)})


def _fresh(c: dict, params: dict) -> bool:
    """Whether the cached answer for this search can stand in for a new call."""
    hit = _cache.get(json.dumps(params, sort_keys=True))
    if not hit:
        return False
    age = time.time() - hit["at"]
    if not hit["items"]:
        return age < EMPTY_TTL
    if age < SEARCH_TTL:
        return True
    if age >= DEAR_TTL:
        return False
    ok = [o for o in _acceptable(c, params, hit["items"]) if o["total"] >= MIN_SHARE_OF_AMAZON * c["ref"]]
    return not ok or ok[0]["total"] >= DEAR_RATIO * c["ref"]


def _save_cache() -> None:
    with _lock:
        CACHE_FILE.write_text(json.dumps(_cache), encoding="utf-8")


def ebay_token() -> str:
    from dotenv import dotenv_values
    # .env on the laptop; the service's own variables on Railway (no .env there).
    env = {**{k: os.environ[k] for k in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET") if os.environ.get(k)},
           **{k: v for k, v in dotenv_values(ROOT / ".env").items() if v}}
    auth = base64.b64encode(f"{env['EBAY_CLIENT_ID']}:{env['EBAY_CLIENT_SECRET']}".encode()).decode()
    r = requests.post("https://api.ebay.com/identity/v1/oauth2/token",
                      headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
                      data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
                      timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def _is_lego(c: dict) -> bool:
    return bool((c.get("brand") or "").upper() == "LEGO" and c.get("set"))


# Warnings, not filters: a barcode match can still be another product. 3 Nov,
# 3 of 4 non-LEGO BUYs were: "HEY NUTRITION collagen" for Theonia,
# "Magic-Style Keyboard Case" for Belkin, "Ninja ... blender cup with lid" for
# the blender. As hard filters these dropped ~1,900 good listings (records list
# the artist, not the label; resellers leave the brand out; "2x 470ml Cups"
# come with the blender), so a flagged listing is shown but not judged on.
PART_WORDS = re.compile(r"\b(cups?|jugs?|lids?|blades?|bowls?|refills?|cartridges?|nozzles?|filters?|brush heads?|"
                        r"earpads?|straps?|remote|batter(?:y|ies)|cables?|chargers?|"
                        # 3 Nov keyword pass: accessories that name the model they fit
                        r"mount(?:ing)?|bracket|pattress|base plate|rack|guide|book|paper|replace|replaces|"
                        r"compatible|expansion|accessory|accessories|receiver|sd card|memory card|skin|decal|"
                        # 11 Nov keyword pass: RAM "for" a motherboard, rack ears, a blender
                        # base alone, shaver foils, a Scalextric controller
                        r"ram|memory|rackmount|base unit|foil|cutters?|controller)\b", re.I)
# Pack counts: both titles state one and none agree -> another pack size
# (3 Nov: "120 Bags" vs "40 Pack", "Triple Fan Kit" vs "1x 120mm").
COUNT = re.compile(r"\b(?:set|pack) of (\d+)\b|\b(\d+)\s?-?(?:pack|pk|bags|sheets|pcs|pieces|count|rolls)\b|"
                   r"\((\d+)-pack\)|\b(\d+) ?x (?=\d*\s?[a-z])|\b(triple|twin|single|1x)\b", re.I)
_WORD_COUNT = {"triple": "3", "twin": "2", "single": "1", "1x": "1"}


def _counts(title: str | None) -> set[str]:
    return {next(g for g in m if g).lower() if not m[4] else _WORD_COUNT[m[4].lower()]
            for m in COUNT.findall(title or "")}


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower())


def listing_flags(c: dict, title: str) -> list[str]:
    if _is_lego(c):
        return []   # the set number in the title is already required
    flags = []
    brand = _norm(c.get("brand"))
    if len(brand) >= 3 and brand not in _norm(title):
        flags.append(f"no '{c['brand']}' in title")
    extra = {m.lower() for m in PART_WORDS.findall(title)} - {m.lower() for m in PART_WORDS.findall(c.get("title") or "")}
    if extra:
        flags.append("part? " + "/".join(sorted(extra)))
    if c.get("brand") and re.search(rf"\b(?:for|fits|compatible with)\s+(?:the\s+)?{re.escape(c['brand'])}", title, re.I):
        flags.append(f"accessory? 'for {c['brand']}'")
    ca, ce = _counts(c.get("title")), _counts(title)
    if ca and ce and not ca & ce:
        flags.append(f"pack size? Amazon {'/'.join(sorted(ca))}, eBay {'/'.join(sorted(ce))}")
    elif MODE["keyword"] and ca - {"1"} and not ce:
        # 11 Nov: single Tapo C410 cameras for the C410 2-pack, a single Corsair fan for
        # the triple pack. A keyword hit has no barcode to pin the pack size.
        flags.append(f"pack size? Amazon {'/'.join(sorted(ca))}, eBay not stated")
    # 5 Nov: "World Championships Deck 2025" under the 2024 deck's barcode
    ya, ye = set(YEAR.findall(c.get("title") or "")), set(YEAR.findall(title))
    if ya and ye and not ya & ye:
        flags.append(f"year? Amazon {'/'.join(sorted(ya))}, eBay {'/'.join(sorted(ye))}")
    return flags


# --keyword: brand + model code instead of the barcode, for listings with no
# barcode (1 Nov: the YubiKey 5C NFC at £29.42 had none; the barcode search's
# cheapest was £45). Auto-built word queries were mostly noise on 2 Nov
# (chargers, earpads, refills), so only a title with a model code is searched
# and a listing must contain that exact code.
MODE = {"keyword": False}
MODEL_CODE = re.compile(r"\b(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Z])[A-Za-z0-9][A-Za-z0-9-]{3,}\b")
UNIT_TOKEN = re.compile(r"^\d+(?:\.\d+)?(?:ml|mm|cm|m|w|v|mah|wh|gb|tb|mb|mbps|gbps|hz|khz|mhz|ghz|p|k|x|pcs|pc|pk|"
                        r"pack|l|ltr|kg|g|oz|in|inch|ft|db|rpm|cfm|lm|th|st|nd|rd|s|mp|fps|ah|a|psi|bar)$", re.I)


def model_code(title: str | None) -> str | None:
    """The most specific model-like token in an Amazon title (BN750UK, TL-PA4010PKIT, HS80), or None."""
    toks = [t.strip("-") for t in MODEL_CODE.findall(title or "")]
    # At least 2 digits, or all capitals (CBB4C): "3DWhite" is a Crest product line,
    # not a model, and matched toothpaste (11 Nov)
    toks = [t for t in toks if len(t) >= 4 and (sum(ch.isdigit() for ch in t) >= 2 or t == t.upper())
            and not UNIT_TOKEN.match(t) and not re.fullmatch(r"(?:19|20)\d\d", t)
            and not re.fullmatch(r"\d+-in-\d+|\d+-(?:pack|piece|pcs|port|way|ply|layer|tier|seater)", t, re.I)
            and not re.search(r"\dx\d|\dk-\d|^par\d", t, re.I)    # 130X160cm, 2500K-6500K, Par16 bulbs
            and not re.fullmatch(r"\d+-[A-Za-z]+|(?:axe?|ac|be)\d{3,}|(?:cat|ddr|usb|hdmi|wifi|wpa|ipx?|obd|gen|mk)\d+[a-z]?",
                                 t, re.I)  # 8-Inch, AX1800 (but the Archer AX53 is a model), WPA3
            # speed / capacity classes: AC1200Mbps picked over TL-WA1201 matched an Archer T4E (3 Nov)
            and not re.search(r"\d(?:mbps|gbps|mah|wh|hz|mm|cm|ml|gb|tb)$", t, re.I)]
    return max(toks, key=lambda t: (sum(ch.isdigit() for ch in t) > 0 and sum(ch.isalpha() for ch in t) > 0, len(t)),
               default=None)


def _code_match(amazon_title: str | None, ebay_title: str) -> bool:
    """Whether the eBay title has the Amazon model code as a whole code, not as the
    start of a longer one (11 Nov: EJ38 matched EJ38H Nashville strings, and
    TL-WPA4220 matched the TL-WPA4220KIT for the TKIT). A suffix still counts when
    the Amazon title has that same word right after the code (TL-WPA4220 KIT)."""
    code = _norm(model_code(amazon_title))
    if not code:
        return False
    pat = r"[\s\-/]?".join(map(re.escape, code))
    a = re.search(rf"(?<![a-z0-9]){pat}[\s\-]*([a-z0-9]*)", (amazon_title or "").lower())
    after = a.group(1) if a else ""
    return any(not m.group(1) or m.group(1) == after
               for m in re.finditer(rf"(?<![a-z0-9]){pat}([a-z0-9]*)", ebay_title.lower()))


NAME_STOP = {"the", "and", "with", "for", "of", "a", "an", "in", "to", "by", "new", "uk", "official", "genuine"}
NAME_WORDS = 5


def _fold(s: str | None) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _tokens(s: str | None) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:\.\d+)?", _fold(s).replace("-", " "))


def name_query(c: dict) -> list[str] | None:
    """Brand + the product name at the head of the Amazon title, for a name
    search when the title has no model code: "Yubico - YubiKey 5 NFC - Two
    Factor ..." -> yubico yubikey 5 nfc. None when there's too little to go on."""
    brand, title = _fold(c.get("brand")).strip(), _fold(c.get("title"))
    if len(_norm(brand)) < 2 or not title:
        return None
    rest = re.sub(rf"^\s*{re.escape(brand)}\b[\s\-–:|,]*", "", title)
    head = re.split(r"\s[-–|:]\s|[,(\[|]", rest)[0]
    btok = _tokens(brand)[:1]
    words = [w for w in _tokens(head) if w not in NAME_STOP and w not in btok][:NAME_WORDS]
    if len(words) < 2 and not (words and re.search(r"\d", words[0])):
        return None
    return btok + words


def _words_match(words: list[str], ebay_title: str) -> bool:
    """Every name word except the brand is a whole word of the listing title
    ("5" must be there as itself: "5C" is another YubiKey)."""
    toks = set(_tokens(ebay_title))
    return all(w in toks for w in words[1:])


SEASONAL = re.compile(r"\badvent\b|\bcalendars?\b|\bannual\b|\bdiary\b|\bplanner\b", re.I)


def stale_seasonal(title: str | None, today: date | None = None) -> str | None:
    """Stock that can't sell before its season ends (17 Dec 2026: a 2025 LEGO
    Friends advent calendar came through as a buy)."""
    title, today = title or "", today or date.today()
    if not SEASONAL.search(title):
        return None
    years = [int(y) for y in YEAR.findall(title)]
    if years and (max(years) < today.year or (max(years) == today.year and today.month >= 11)):
        return f"out of season ({max(years)})"
    if re.search(r"\badvent\b", title, re.I) and ((today.month == 12 and today.day >= 10) or today.month <= 2):
        return "advent calendar, too late to sell"
    return None


def seller_risk(feedback: int | None, qty: int | None) -> str | None:
    """A seller with almost no feedback and a stack of stock is the classic
    scam (17 Dec: YubiKey 5C Nano, 1 feedback, '10 available', shown as a buy
    four days running)."""
    if feedback is None:
        return None
    if feedback < 5 and (qty or 0) >= 3:
        return f"seller risk: {feedback} feedback with {qty} available"
    if feedback == 0:
        return "seller risk: no feedback"
    return None


def _variant_label(it: dict, varying: set[str]) -> str:
    return " ".join(a.get("value") or "" for a in it.get("localizedAspects") or [] if a.get("name") in varying)


def pick_variant(c: dict, items: list[dict]) -> tuple[dict | None, str]:
    """The option of a multi-variant listing that is this product: its barcode,
    else its model code or name words in the option's own values, else the one
    option left after the colour/size checks. (None, why) when it can't tell."""
    if not items:
        return None, "no options returned"
    eans = {e.zfill(13) for e in c.get("eans") or []}
    for it in items:
        if (it.get("gtin") or "").zfill(13) in eans and it.get("gtin"):
            return it, "barcode"
    values: dict[str, set] = {}
    for it in items:
        for a in it.get("localizedAspects") or []:
            values.setdefault(a.get("name"), set()).add(a.get("value"))
    varying = {n for n, v in values.items() if len(v) > 1}
    labels = [(it, _variant_label(it, varying)) for it in items]
    code, words = model_code(c.get("title")), name_query(c)
    if code:
        strong = [it for it, lab in labels if _code_match(c.get("title"), lab)]
    elif words:
        strong = [it for it, lab in labels if _words_match(words, lab)]
    else:
        strong = []
    if len(strong) == 1:
        return strong[0], "option name"
    weak = [it for it, lab in labels
            if not variant_mismatch(c.get("title"), lab) and not size_mismatch(c.get("title"), lab)]
    if len(weak) == 1:
        return weak[0], "only matching option"
    return None, f"none of its {len(items)} options matched for sure"


def search_params(c: dict) -> dict | None:
    """The Browse query for one candidate; None when no listing could match."""
    is_lego = _is_lego(c)
    # Two set numbers in the Amazon title is a bundle too (1 Nov: "10941 DUPLO
    # ... Birthday Train ... & 10913 DUPLO Classic Brick Box" matched 10941 alone).
    if is_lego and (LEGO_BUNDLE.search(c.get("title") or "")
                    or len(set(SET_NO.findall(c.get("title") or ""))) > 1):
        return None   # no single eBay listing matches a two-set bundle
    params = {"filter": "conditionIds:{1000},buyingOptions:{FIXED_PRICE},itemLocationCountry:GB",
              "sort": "price", "limit": 50}
    if MODE["keyword"]:
        if is_lego or len(_norm(c.get("brand"))) < 2:
            return None   # LEGO is already searched by set number
        code = model_code(c.get("title"))
        if code:
            params["q"] = f"{c['brand']} {code}"
        else:
            words = name_query(c)
            if not words:
                return None
            params["q"] = " ".join(words)
    elif is_lego:
        params["q"] = f"lego {c['set']}"
    elif c.get("eans"):
        params["gtin"] = sorted(c["eans"], key=len)[-1].zfill(13)
    else:
        return None
    return params


def skip_reason(c: dict, prior: dict | None, unconfirmed: bool) -> str | None:
    """Why a search for this candidate can't produce a buy, or None to search."""
    if (c.get("brand") or "").lower() in OWN_BRANDS:
        return "Amazon's own brand"
    if c["asin"] in REJECTED:
        return "rejected before"
    stale = stale_seasonal(c.get("title"))
    if stale:
        return stale
    if search_params(c) is None:
        return "nothing to search on (no barcode or model code, or a two-set bundle)"
    if prior:
        # 28 Nov: the per-seller rule was dropped and the ROI floor went from 30%
        # to 10%, so old "/seller" and "no profit" fails no longer count, and an
        # old max is scaled up to roughly what the 10% floor allows. 17 Dec: the
        # £8 floor went too, so an old "price 650" fail doesn't count either.
        why = [w for w in prior.get("why") or [] if not w.endswith("/seller") and w != "no profit at any price"
               and not re.fullmatch(r"price [1-7]\d{2}|price \d{1,2}", w)]
        demand_only = all(w.startswith("demand ") for w in why)
        if why and not (unconfirmed and not prior.get("monthly") and demand_only):
            return "failed on Amazon in an earlier check"
        target = prior.get("window_max") if prior.get("window") else prior.get("safe_max")
        if target and "roi" not in prior:   # assessed before 28 Nov, at the 30% floor
            target = round(target * 1.30 / (1 + MIN_ROI))
        # listings under MIN_SHARE_OF_AMAZON are dropped as parts, so nothing left can be within CLOSE of the max
        if (target or 0) * 1.10 < MIN_SHARE_OF_AMAZON * c["ref"]:
            return "max under 40% of the Amazon price"
    return None


def ebay_search(tok: str, c: dict) -> list[dict] | None:
    """Acceptable new listings for one candidate, cheapest first. None when
    the quota stopped the search (distinct from [] = searched, nothing)."""
    params = search_params(c)
    if params is None:
        return []   # no call spent
    key = json.dumps(params, sort_keys=True)
    if _fresh(c, params):
        _stats["cache_hits"] += 1
        items = _cache[key]["items"]
    else:
        d = _api_get(tok, "item_summary/search", params)
        if d is None:
            return None
        items = [{k: it.get(k) for k in KEEP} for it in d.get("itemSummaries") or []]
        if "total" in d:   # a real answer, including "no results"; errors come back as {}
            with _lock:
                _cache[key] = {"at": time.time(), "items": items}
                if len(_cache) % 50 == 0:
                    CACHE_FILE.write_text(json.dumps(_cache), encoding="utf-8")
    return _acceptable(c, params, items)


def _acceptable(c: dict, params: dict, items: list[dict]) -> list[dict]:
    """The listings among a search's raw results that are this product, new and
    complete, with UK postage, cheapest first."""
    is_lego = _is_lego(c)
    out = []
    for it in items:
        if it.get("legacyItemId") in BAD_LISTINGS or ((it.get("seller") or {}).get("username") or "").lower() in BAD_SELLERS:
            continue
        title = it.get("title") or ""
        # LEGO without the word LEGO is a clone or an add-on (4 Nov: "Technical Set
        # 42154 2022 Ford GT Building Blocks", polybag, made in China, at £41.99
        # against a £49.63 max; 34 of the 37 such titles in the cache were MOC
        # clones or third-party stands)
        if BAD.search(title) or (is_lego and (not re.search(r"\blego", title, re.I) or c["set"] not in title
                                              or any(n != c["set"] for n in SET_NO.findall(title)))) \
                or size_mismatch(c.get("title"), title) or variant_mismatch(c.get("title"), title):
            continue
        by_name = None
        if "q" in params and not is_lego:
            if model_code(c.get("title")):
                if not _code_match(c.get("title"), title):
                    continue   # keyword hit without the exact model code
            else:
                words = name_query(c)
                if not words or not _words_match(words, title):
                    continue   # name hit without every word of the product name
                by_name = "matched by name: check it's the same product"
        if is_lego and LEGO_PART_CATEGORY.search(" ".join(k.get("categoryName") or "" for k in it.get("categories") or [])):
            continue   # a figure or pieces from the set, not the boxed set
        ship = it.get("shippingOptions") or []
        cost = ship[0].get("shippingCost", {}).get("value") if ship else None
        if cost is None:
            continue   # collection only / no UK postage quoted
        total = round((float(it["price"]["value"]) + float(cost)) * 100)
        seller = it.get("seller") or {}
        out.append({"total": total, "title": title, "item": it.get("legacyItemId"), "url": it.get("itemWebUrl", "").split("?")[0],
                    "seller": seller.get("username"), "feedback": seller.get("feedbackScore"),
                    "positive": seller.get("feedbackPercentage"),
                    "flags": listing_flags(c, title) + ([by_name] if by_name else []),
                    "best_offer": "BEST_OFFER" in (it.get("buyingOptions") or []),
                    "group": bool(it.get("itemGroupHref") or it.get("itemGroupType"))})
    return sorted(out, key=lambda o: o["total"])


def _verdict(r: dict, target: int | None, total: int) -> str:
    verdict = "BUY" if r["pass"] and target and total <= target else (
        "CLOSE" if r["pass"] and target and total <= target * 1.10 else "NO")
    return verdict + "?" if verdict != "NO" and r.get("demand_unconfirmed") else verdict


def ebay_item(tok: str, legacy_id: str) -> dict:
    d = _api_get(tok, "item/get_item_by_legacy_id", {"legacy_item_id": legacy_id}) or {}
    return _item_fields(d)


def ebay_variant(tok: str, legacy_id: str, c: dict) -> dict:
    """ebay_item() for a multi-variant listing: the option that is this
    product (pick_variant), or {"variant_unmatched": why} when none can be told apart."""
    d = _api_get(tok, "item/get_items_by_item_group", {"item_group_id": legacy_id}) or {}
    it, how = pick_variant(c, d.get("items") or [])
    if it is None:
        return {"total": None, "variant_unmatched": how}
    values: dict[str, set] = {}
    for x in d.get("items") or []:
        for a in x.get("localizedAspects") or []:
            values.setdefault(a.get("name"), set()).add(a.get("value"))
    label = _variant_label(it, {n for n, v in values.items() if len(v) > 1})
    return {**_item_fields(it), "variant": label, "variant_by": how}


def _item_fields(d: dict) -> dict:
    av = (d.get("estimatedAvailabilities") or [{}])[0]
    price = (d.get("price") or {}).get("value")
    postage = [float(o["shippingCost"]["value"]) for o in d.get("shippingOptions") or []
               if (o.get("shippingCost") or {}).get("value") is not None]
    return {"total": round((float(price) + min(postage)) * 100) if price and postage else None,
            "account": (d.get("seller") or {}).get("sellerAccountType"),
            "qty": av.get("estimatedAvailableQuantity"), "sold": av.get("estimatedSoldQuantity"),
            "returns": (d.get("returnTerms") or {}).get("returnsAccepted"),
            "best_offer": "BEST_OFFER" in (d.get("buyingOptions") or []),
            "condition": d.get("condition"), "condition_note": d.get("conditionDescription")}


def load(paths: list[Path]) -> dict[str, dict]:
    cands = {}
    for p in paths:
        d = json.loads(p.read_text(encoding="utf-8"))
        rows = d.get("rows", d) if isinstance(d, dict) else d
        rows = rows.values() if isinstance(rows, dict) else rows
        for r in rows:
            if not r.get("asin"):
                continue
            ref = max([v for v in (r.get("live_pence"), r.get("normal_pence"), r.get("buybox_pence"), r.get("live"),
                                   r.get("bb_avg90"), r.get("bb_now"), r.get("safe_sell")) if v] or [0])
            m = re.search(r"\b(\d{4,6})\b", r.get("title") or "")
            setno = r.get("set") or (m.group(1) if m and (r.get("brand") or "").upper() == "LEGO" else None)
            c = cands.setdefault(r["asin"], {"asin": r["asin"], "title": r.get("title"), "brand": r.get("brand") or
                                             ("LEGO" if setno and "LEGO" in (r.get("title") or "") else None),
                                             "set": setno, "eans": r.get("eans") or [], "ref": 0, "rank": r.get("rank")})
            c["ref"] = max(c["ref"], ref)
    return cands


def main() -> None:
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("out", type=Path)
    ap.add_argument("candidates", type=Path, nargs="+")
    ap.add_argument("--unconfirmed-demand", action="store_true")
    ap.add_argument("--skip-failed", type=Path, nargs="+", default=[])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keyword", action="store_true", help="search brand + model code instead of the barcode")
    a = ap.parse_args()
    MODE["keyword"] = a.keyword
    unconfirmed, out_path = a.unconfirmed_demand, a.out
    cands = load(a.candidates)
    prior = {r["asin"]: r for p in a.skip_failed for r in json.loads(p.read_text(encoding="utf-8")) if r.get("asin")}
    tok = ebay_token()
    sync_quota(tok)
    _load_cache()
    todo, skipped = [], Counter()
    for c in cands.values():
        why = "no Amazon price" if not c["ref"] else skip_reason(c, prior.get(c["asin"]), unconfirmed)
        if why:
            skipped[why] += 1
        else:
            todo.append(c)
    # Best-selling first, so a short quota goes on the likeliest sellers.
    todo.sort(key=lambda c: c.get("rank") or 10**9)
    cached = sum(1 for c in todo if _fresh(c, search_params(c)))
    print(f"[EBAY] {len(cands)} candidates; not searched: "
          + (", ".join(f"{n} {why}" for why, n in skipped.most_common()) or "none"), flush=True)
    print(f"[EBAY] {len(todo)} products to search: {len(todo) - cached} API calls, {cached} from cache "
          f"(nothing-found answers trusted {EMPTY_TTL // 3600}h)", flush=True)
    if a.dry_run:
        return
    with ThreadPoolExecutor(8) as pool:
        for c, found in zip(todo, pool.map(lambda c: ebay_search(tok, c), todo)):
            c["ebay"] = [o for o in found or [] if o["total"] >= MIN_SHARE_OF_AMAZON * c["ref"]][:3]
    _save_cache()
    print(f"[EBAY] searches: {_stats['calls']} API calls, {_stats['cache_hits']} from cache, "
          f"{_stats['skipped']} skipped (quota)", flush=True)
    screened = [c for c in todo if c["ebay"] and c["ebay"][0]["total"] <= SCREEN_RATIO * c["ref"]]
    print(f"[EBAY] {sum(1 for c in todo if c['ebay'])} found on eBay; {len(screened)} under "
          f"{SCREEN_RATIO:.0%} of the Amazon price -> Keepa", flush=True)

    _use_local_db()
    from app import candidate_finder, keepa_client
    from app.config import get_config
    from app.database import SessionLocal
    from app.decision.engine import DecisionConfig, cost_breakdown
    from app.pricing.fees import SizeDims, build_fee_provider
    db = SessionLocal()
    app_cfg = get_config()
    cfg = replace(DecisionConfig.from_app_config(app_cfg), min_roi=MIN_ROI, min_net_profit_pence=MIN_PROFIT)
    fees = build_fee_provider(db, app_cfg)
    client = keepa_client._get_client()
    # Cheapest relative to Amazon first, so the likeliest buys are checked
    # (and printed) before the Keepa tokens run low.
    screened.sort(key=lambda c: c["ebay"][0]["total"] / c["ref"])
    by_asin = {c["asin"]: c for c in screened}
    results = []
    asins = list(by_asin)
    g = lambda v: f"£{v / 100:.2f}" if v is not None else "-"  # noqa: E731
    order = {"BUY": 0, "BUY?": 1, "CLOSE": 2, "CLOSE?": 3, "NO": 4}
    for i in range(0, len(asins), 25):
        for p in client.query(asins[i:i + 25], domain=keepa_client.KEEPA_DOMAIN, stats=90, history=True, offers=20,
                              buybox=True, only_live_offers=True, wait=True, progress_bar=False):
            if p.get("asin") not in by_asin:
                continue
            r = assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims)
            if unconfirmed and not r["monthly"] and all(w.startswith("demand ") or w.endswith("/seller")
                                                        for w in r["why"]):
                # No badge, and demand is all that failed: judge the rest, and
                # say what SellerAmp's Est. Sales must show for it to stand.
                r = {**r, "pass": True, "why": [], "demand_unconfirmed": True,
                     "needs_monthly": max(UNCONFIRMED_MIN_MONTHLY, round(MIN_PER_SELLER * (r["fba"] + 1)))}
            c = by_asin[p["asin"]]
            target = r["window_max"] if r["window"] else r["safe_max"]
            # judge on the cheapest listing with no warning; a cheaper flagged one is printed to check by hand
            best = next((o for o in c["ebay"] if not o.get("flags")), c["ebay"][0])
            flagged = [o for o in c["ebay"] if o.get("flags") and o["total"] < best["total"]]
            verdict = _verdict(r, target, best["total"])
            li = None
            if verdict != "NO":
                # A multi-variant listing's search price is its cheapest option's,
                # so price the option that is this product. A plain lookup of one
                # comes back empty, which also catches groups the search didn't mark.
                li = ebay_variant(tok, best["item"], c) if best.get("group") else ebay_item(tok, best["item"])
                if not best.get("group") and li.get("total") is None:
                    lv = ebay_variant(tok, best["item"], c)
                    if lv.get("variant_unmatched") != "no options returned":
                        li = lv
                # Search results can quote less postage than the listing charges (7 Nov:
                # £2.26 on two listings whose pages and item lookups said £2.94 and
                # £3.38), so judge on the listing's own price and postage.
                if li.get("total") and li["total"] != best["total"]:
                    best = {**best, "total": li["total"], "search_total": best["total"]}
                    verdict = _verdict(r, target, best["total"])
                warn = [w for w in (f"multi-option listing, {li['variant_unmatched']}: check the option and its price"
                                    if li.get("variant_unmatched") else None,
                                    seller_risk(best.get("feedback"), li.get("qty"))) if w]
                if warn:
                    best = {**best, "flags": [*(best.get("flags") or []), *warn]}
                c["ebay"] = [best if o["item"] == best["item"] else o for o in c["ebay"]]
            profit = target + max(MIN_PROFIT, round(MIN_ROI * target)) - best["total"] if target else None
            roi = profit / best["total"] if profit is not None and best["total"] else None
            r = {**r, "set": c["set"], "ebay": c["ebay"], "target": target, "profit": profit, "verdict": verdict,
                 "roi": round(roi, 3) if roi is not None else None}
            if li is not None:
                r["listing"] = li
            if verdict != "NO":
                demand = (f"SellerAmp needs {r['needs_monthly']}+/mo ({r.get('drops30')} rank drops/30d)"
                          if r.get("demand_unconfirmed") else f"{r['monthly']:.0f}/mo")
                if r.get("per_seller"):   # our share's pace; quick flips first for cash flow (Shae, 28 Nov)
                    demand += f" ~{30 / r['per_seller']:.0f}d/sale"
                if r.get("offers_now") is not None and r.get("offers_avg90"):
                    demand += f" offers {r['offers_now']} (90d {r['offers_avg90']})"
                print(f"{verdict:6} {r['set'] or r['asin']} {(r['title'] or '')[:46]:46} | eBay {g(best['total'])} "
                      f"max {g(target)}{' WIN' if r['window'] else ''} profit {g(profit)}"
                      + (f" ROI {roi:.0%}{'' if roi >= TARGET_ROI else ' (under 30%)'}" if roi is not None else "")
                      + f" | {demand} {r['fba']}FBA qty {r['buy_qty']} | {best['seller']} ({best['feedback']}, "
                      f"{li.get('account')}, avail {li.get('qty')}, returns {li.get('returns')}) {best['url']}"
                      + (f" option '{li['variant']}' ({li['variant_by']})" if li.get("variant") else "")
                      + (f" CHECK: {'; '.join(best['flags'])}" if best.get("flags") else ""), flush=True)
            elif r["pass"] and target and flagged and flagged[0]["total"] <= target:
                f0 = flagged[0]
                print(f"CHECK  {r['set'] or r['asin']} {(r['title'] or '')[:46]:46} | eBay {g(f0['total'])} under max "
                      f"{g(target)} but {'; '.join(f0['flags'])}: {f0['title'][:60]} {f0['url']}", flush=True)
            results.append(r)
        results.sort(key=lambda r: (order[r["verdict"]], -(r["profit"] or -9999)))
        out_path.write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
        print(f"[EBAY] Keepa checked {min(i + 25, len(asins))}/{len(asins)}", flush=True)

    print(f"[EBAY] done: " + ", ".join(f"{sum(r['verdict'] == v for r in results)} {v}" for v in order if v != "NO")
          + f" of {len(results)} checked", flush=True)


if __name__ == "__main__":
    main()
