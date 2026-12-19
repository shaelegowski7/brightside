import json, re, sys, time, urllib.request
out = sys.argv[1]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
items = {}
for p in range(1, 64):
    req = urllib.request.Request(f"https://www.lego.com/en-gb/categories/all-sets?page={p}", headers={"User-Agent": UA, "Accept-Language": "en-GB"})
    try:
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    except Exception as e:
        print("page", p, e, flush=True); time.sleep(3); continue
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        print("page", p, "no data", flush=True); continue
    A = json.loads(m.group(1))["props"]["pageProps"].get("__APOLLO_STATE__", {})
    deref = lambda x: A.get(x["__ref"]) if isinstance(x, dict) and "__ref" in x else x
    n = 0
    for k, prod in A.items():
        if not isinstance(prod, dict) or not prod.get("productCode") or not prod.get("variant"):
            continue
        v = deref(prod["variant"]) or {}
        pr, lp, at = deref(v.get("price")) or {}, deref(v.get("listPrice")) or {}, deref(v.get("attributes")) or {}
        items[prod["productCode"]] = {"code": prod["productCode"], "name": prod.get("name"), "price": pr.get("centAmount"),
            "list": lp.get("centAmount"), "avail": at.get("availabilityStatus"), "max": at.get("maxOrderQuantity"),
            "flags": "/".join(f.get("key", "") for f in (at.get("featuredFlags") or [])), "slug": prod.get("slug")}
        n += 1
    if n == 0 and p > 55:
        break
    time.sleep(1)
print(len(items), "products", flush=True)
rows = [i for i in items.values() if re.fullmatch(r"\d{4,6}", i["code"] or "") and re.search("AVAILABLE|BACKORDER", i["avail"] or "") and (i["price"] or 0) > 0]  # no £8 floor since 17 Dec 2026
rows.sort(key=lambda i: i["code"])
with open(out, "w", encoding="utf-8") as f:
    for i in rows:
        f.write("|".join(str(x) for x in [i["code"], i["price"], i["list"] or "", re.sub(r"^[A-Z]_", "", i["avail"]), i["max"] or "", i["flags"], re.sub(r"[|®™]", "", i["name"] or "")[:40], i["slug"] or ""]) + "\n")
print(len(rows), "buyable sets written", flush=True)
