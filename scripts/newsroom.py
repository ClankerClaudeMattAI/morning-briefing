"""Morning briefing. Commands: numbers | audition | build   (standard library + ffmpeg only)"""
import base64, datetime as dt, email.utils, html, json, os, pathlib, re, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config.json").read_text())
API = os.environ.get("GEMINI_BASE", "https://generativelanguage.googleapis.com/v1beta")
UTC = dt.timezone.utc
now = lambda: dt.datetime.now(UTC).replace(microsecond=0)

def load(p, default=None):
    p = ROOT / p
    return json.loads(p.read_text()) if p.exists() else default

def save(p, obj):
    p = ROOT / p
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")

def http(url, body=None, headers=None, tries=4):
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": "Mozilla/5.0 (morning-briefing)", **(headers or {})}
    if data: h["Content-Type"] = "application/json"
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, h), timeout=180) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:400]
            if e.code not in (429, 500, 502, 503, 504) or i == tries - 1 or "per day" in msg:
                raise RuntimeError(f"HTTP {e.code}: {msg}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if i == tries - 1: raise RuntimeError(str(e)) from None
        time.sleep(float(os.environ.get("RETRY_WAIT", 20)) * (i + 1))

# ---------- numbers and headlines ----------
def num(s):
    s = str(s or "").replace(",", "").replace("%", "").replace("+", "").strip()
    if s.upper() in ("UNCH", "UNCHANGED"): return 0.0
    try: return float(s)
    except ValueError: return None

def quotes():
    names = {sym: (g, n) for g, d in CFG["symbols"].items() for n, sym in d.items()}
    q = urllib.parse.urlencode({"symbols": "|".join(names), "requestMethod": "itv", "noform": 1,
                                "partnerId": 2, "fund": 1, "exthrs": 1, "output": "json"})
    raw = json.loads(http(CFG["quotes_url"] + "?" + q))
    rows = raw["FormattedQuoteResult"]["FormattedQuote"]
    save("data/raw_quotes.json", rows)
    before = {r["name"]: r for r in (load("data/numbers.json") or {}).get("quotes", [])}
    history = load("data/history.json", {})  # our own record of CNBC prices: {name: {date: price}}
    out, problems = [], []
    for r in rows if isinstance(rows, list) else [rows]:
        if r.get("symbol") not in names: continue
        group, name = names[r["symbol"]]
        last, chg, prev = num(r.get("last")), num(r.get("change")), num(r.get("previous_day_closing"))
        if last is None or chg is None:
            problems.append(f"{name}: no usable price"); continue
        # After the close CNBC sets "previous close" to today's price, so then work back from the change.
        rolled = prev is not None and prev == last
        base = last - chg if rolled or not prev else prev
        if abs((last - base) - chg) > max(abs(last) * 0.0005, 0.006):
            problems.append(f"{name}: price, change and previous close disagree, so it was left out"); continue
        said = num(r.get("change_pct"))
        if group != "Yields" and said is not None and abs((last / base - 1) * 100 - said) > 0.06:
            problems.append(f"{name}: its percentage doesn't match its price, so it was left out"); continue
        when = r.get("last_time") or ""
        if when[:10] > (now() + dt.timedelta(hours=14)).date().isoformat() or (group == "Commodities" and r.get("settleDate") and when[:10] > r["settleDate"] and when[:10] > now().date().isoformat()):
            when = r.get("settleDate")
        row = {"group": group, "name": name, "last": last, "previous_close": round(base, 4),
               "as_of": when, "instrument": r.get("name")}
        day, mine = when[:10], history.setdefault(name, {})
        older = [d for d in mine if d < day]
        if rolled and chg == 0 and older and (dt.date.fromisoformat(day) - dt.date.fromisoformat(max(older))).days <= 5:
            base = mine[max(older)]; row["previous_close"] = base; row["change_from"] = f"our saved CNBC price for {max(older)}"; rolled = False
        mine[day] = last; history[name] = dict(sorted(mine.items())[-40:])
        unknown = rolled and chg == 0  # the feed has reset, so the real move isn't known
        if unknown:
            row["previous_close"] = None; problems.append(f"{name}: level is fine, but its change isn't available")
        key, move = ("change_bp", round((last - base) * 100, 1)) if group == "Yields" else ("change_pct", round((last / base - 1) * 100, 2))
        row[key] = None if unknown else move
        if not unknown and abs(move) >= {"Shares": 2.5, "Yields": 10, "Commodities": 4, "Currencies": 1.5}[group]:
            row["confirm_before_use"] = True
        if group == "Commodities":
            old = before.get(name, {}).get("instrument")
            row["contract_changed"] = bool(old and old != row["instrument"])
        out.append(row)
    save("data/history.json", history)
    got = {r["name"] for r in out}
    problems += [f"{n}: missing" for _, n in names.values() if n not in got and not any(p.startswith(n + ":") for p in problems)]
    if not out: raise RuntimeError("No prices could be read: " + "; ".join(problems))
    y = {r["name"]: r for r in out}
    spread = None
    if {"France 10-year", "Germany 10-year"} <= y.keys():
        spread = round((y["France 10-year"]["last"] - y["Germany 10-year"]["last"]) * 100, 1)
    return {"snapshot_utc": now().isoformat(), "source": "CNBC quotes", "france_germany_spread_bp": spread,
            "quotes": out, "problems": problems}

DEAL = re.compile(r"bankrupt|chapter 11|insolven|restructur|creditor|merg|acqui|takeover|buyout|private.equity|"
                  r"\bbids?\b|\bto buy\b|\bstakes?\b|\bdeals?\b|\bLBO\b|divest|spin.?off|\boffer\b", re.I)

def clean(s, n=700):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()[:n]

def feed(url, since):
    items = []
    for it in ET.fromstring(http(url, tries=2)).iter("item"):
        try: when = email.utils.parsedate_to_datetime(it.findtext("pubDate"))
        except (TypeError, ValueError): continue
        if when.tzinfo is None: when = when.replace(tzinfo=UTC)
        if when >= since:
            items.append({"title": clean(it.findtext("title"), 200), "summary": clean(it.findtext("description")),
                          "url": (it.findtext("link") or "").strip(), "published": when.astimezone(UTC).isoformat()})
    return sorted(items, key=lambda x: x["published"], reverse=True)

def headlines():
    ep = load("data/episode.json", {})
    try: since = dt.datetime.fromisoformat(ep["written_at"])
    except (KeyError, ValueError): since = now() - dt.timedelta(hours=36)
    since = max(since, now() - dt.timedelta(days=5))
    out, problems = {}, []
    for key, urls in CFG["feeds"].items():
        seen, items = set(), []
        for u in urls:
            try: got = feed(u, since)
            except Exception as e: problems.append(f"{u}: {str(e)[:120]}"); continue
            for i in got:
                if i["title"] not in seen: seen.add(i["title"]); items.append(i)
        if key == "wsj_deals": items = [i for i in items if DEAL.search(i["title"] + " " + i["summary"])]
        if key == "rest_is_politics":
            for i in items: i["url"] = CFG["rest_is_politics_page"]
        out[key] = items[:25]
    return {"fetched_utc": now().isoformat(), "since": since.isoformat(), "feeds": out, "problems": problems}

def cmd_numbers():
    h = headlines(); save("data/headlines.json", h)
    n = quotes(); save("data/numbers.json", n)
    print(f"{len(n['quotes'])} prices;", {k: len(v) for k, v in h["feeds"].items()})
    for p in n["problems"] + h["problems"]: print("::warning::" + p)

# ---------- voices ----------
MODEL = CFG["tts_model"]
def gemini(path, body=None):
    return json.loads(http(API + path, body, {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}))

def speak(text, voice, style):
    global MODEL
    try: return speak_with(MODEL, text, voice, style)
    except RuntimeError as e:
        backup = CFG.get("tts_backup_model")
        if "per day" not in str(e) or not backup or MODEL == backup: raise
        print(f"::warning::Daily limit reached on {MODEL}; using {backup} for the rest"); MODEL = backup
        return speak_with(MODEL, text, voice, style)

def speak_with(model, text, voice, style):
    r = gemini("/interactions", {
        "model": model,
        "input": [{"type": "user_input", "content": [{"type": "text", "text": text,
                   "annotations": [{"type": "speech_metadata", "style": style}]}]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]}})
    for step in r.get("steps", []):
        for c in step.get("content") or []:
            if c.get("type") == "audio" and c.get("data"): return base64.b64decode(c["data"])
    raise RuntimeError("Google returned no audio")

def ffmpeg(*a): subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, a)], check=True)

def cmd_audition():
    site = ROOT / "site"; site.mkdir(exist_ok=True); cards, found = [], []
    try: existing = {v.get("display_name"): v["id"] for v in gemini("/voices?type=prompted&page_size=200").get("voices", [])}
    except RuntimeError as e: existing = {}; print(f"::warning::Could not list voices: {e}")
    print("Already designed:", sorted(existing))
    for lang, code, sex in (("en", "en-GB", "male"), ("fr", "fr-FR", "female")):
        options = []
        for i, desc in enumerate(CFG["audition"][lang]):
            name = f"Briefing {lang} {i+1}"
            if name in existing:  # already designed on an earlier run
                options.append((existing[name], desc, None)); continue
            try:
                v = gemini("/voices", {"store": True, "voice": {"model": CFG["tts_model"], "type": "prompted",
                    "display_name": name, "gender": sex, "language_code": code, "prompted": {"input": desc}}})
                v = v.get("voice", v); options.append((v["id"], desc, (v.get("sample_audio") or {}).get("data")))
            except (RuntimeError, KeyError) as e: print(f"::warning::Voice design {lang}{i+1}: {e}")
        if not options:  # designed voices unavailable: use Google's ready-made ones
            q = urllib.parse.urlencode({"language_code": code, "gender": sex, "context": "News", "type": "prebuilt"})
            options = [(v["id"], v.get("description") or v.get("display_name", ""), None) for v in gemini("/voices?" + q).get("voices", [])[:3]]
        for i, (vid, desc, sample) in enumerate(options):
            label = ("British " if lang == "en" else "French ") + "ABC"[i]; f = f"{lang}{i+1}"
            try: audio = speak(CFG["audition_text"][lang], vid, CFG["style"][lang])
            except RuntimeError as e:
                print(f"::warning::{label}: {e}")
                if not sample: continue
                audio = base64.b64decode(sample)
            (site / f"{f}.wav").write_bytes(audio); ffmpeg("-i", site / f"{f}.wav", site / f"{f}.mp3"); (site / f"{f}.wav").unlink()
            found.append({"label": label, "lang": lang, "id": vid, "description": desc})
            cards.append(f'<section><h2>{label}</h2><p>{html.escape(desc)}</p><audio controls src="{f}.mp3"></audio></section>')
    if not found: raise SystemExit("No voices were made")
    save("data/voices.json", found)
    (site / "index.html").write_text(page("Voice auditions", "<h1>Pick your presenters</h1>" + "".join(cards)))

# ---------- episode ----------
CSS = """:root{color-scheme:light dark;--b:light-dark(#f7f5f0,#14171c);--t:light-dark(#1d2026,#eceae4);--m:light-dark(#5d626c,#a4a9b3);--l:light-dark(#d9d5cb,#30353e);--a:light-dark(#8a2432,#f0929d);--u:light-dark(#1f6b45,#7fd0a3);--d:light-dark(#a3302f,#f29a94)}
*{box-sizing:border-box}body{margin:0;background:var(--b);color:var(--t);font:17px/1.55 Georgia,serif}main{max-width:680px;margin:auto;padding:28px 18px 60px}h1{font-size:30px;line-height:1.15;margin:0 0 4px}h2{font-size:20px;margin:34px 0 8px}p{margin:6px 0}audio{width:100%;margin:16px 0 0}a{color:var(--a);text-underline-offset:3px}small,.m{color:var(--m);font:14px/1.45 system-ui,sans-serif}table{width:100%;border-collapse:collapse;font:15px/1.4 system-ui,sans-serif;font-variant-numeric:tabular-nums}td{padding:7px 0;border-bottom:1px solid var(--l)}td+td{text-align:right;padding-left:12px}th{text-align:left;padding:16px 0 4px;color:var(--m);font-weight:600}.u{color:var(--u)}.d{color:var(--d)}article{padding:12px 0;border-bottom:1px solid var(--l)}article a{font-weight:700}"""
def page(title, body):
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>{html.escape(title)}</title><style>{CSS}</style><main>{body}</main></html>')

def check(ep):
    e = []
    try: dt.date.fromisoformat(ep.get("date", ""))
    except (ValueError, TypeError): e.append("date must be YYYY-MM-DD")
    seg = ep.get("segments") or []
    if not seg: e.append("no segments")
    if any(s.get("voice") not in ("en", "fr") or not str(s.get("text", "")).strip() for s in seg): e.append("each segment needs voice en/fr and text")
    if not any(s.get("voice") == "fr" for s in seg): e.append("the French section is missing")
    if any(c.get("confidence") not in ("widely reported", "one source", "unclear") for c in ep.get("causes", [])): e.append("bad confidence label")
    links = ep.get("reads", []) + ([ep["podcast"]] if ep.get("podcast") else [])
    if any(not str(l.get("url", "")).startswith("https://") for l in links): e.append("links must start https://")
    if e: raise SystemExit("episode.json problems: " + "; ".join(e))

def chunks(segs, limit=1800):
    out = []
    for s in segs:
        t = s["text"].strip()
        if out and out[-1][0] == s["voice"] and len(out[-1][1]) + len(t) < limit: out[-1][1] += "\n\n" + t
        else: out.append([s["voice"], t])
    return out

def cmd_build():
    ep = load("data/episode.json") or {}; check(ep)
    if not all(CFG["voices"].values()): raise SystemExit("Choose the voices first (config.json > voices)")
    site = ROOT / "site"; site.mkdir(exist_ok=True); parts, tested = [], []
    for i, (lang, text) in enumerate(chunks(ep["segments"])):
        raw, wav = site / f"{i}.raw.wav", site / f"{i}.wav"
        raw.write_bytes(speak(text, CFG["voices"][lang], CFG["style"][lang]))
        level = ",loudnorm=I=-16:TP=-1.5"
        ffmpeg("-i", raw, "-af", CFG["mic_filters"][CFG["mic_distance"]] + level + ",apad=pad_dur=0.6", "-ar", 44100, "-ac", 1, wav)
        if CFG.get("mic_test") and lang not in tested:
            tested.append(lang)
            for d, f in CFG["mic_filters"].items():
                ffmpeg("-i", raw, "-t", 14, "-af", f + level, "-ar", 44100, "-ac", 1, "-b:a", "128k", site / f"mic-{lang}-{d}.mp3")
        raw.unlink(); parts.append(wav)
    lst = site / "list.txt"; lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
    ffmpeg("-f", "concat", "-i", lst, "-b:a", "128k", site / "latest.mp3")
    for p in parts + [lst]: p.unlink()
    x, n = html.escape, load("data/numbers.json", {"quotes": []})
    n["quotes"] = [q for q in n["quotes"] if q["name"] not in ep.get("hide", [])]
    day = dt.date.fromisoformat(ep["date"]); b = [f'<h1>Morning briefing</h1><p class="m">{day:%A} {day.day} {day:%B %Y}</p><audio controls src="latest.mp3?{ep["date"]}-{now():%H%M}"></audio>']
    reads = list(ep.get("reads", [])); pod = ep.get("podcast")
    if reads or pod:
        b.append("<h2>Reading list</h2>")
        for r in reads: b.append(f'<article><a href="{x(r["url"], True)}">{x(r["title"])}</a><p>{x(r.get("why",""))}</p><small>{x(r.get("source",""))}</small></article>')
        if pod: b.append(f'<article><a href="{x(pod["url"], True)}">{x(pod["title"])}</a><p>{x(pod.get("summary",""))}</p><small>The Rest Is Politics, new episode</small></article>')
    if ep.get("causes"):
        b.append("<h2>What moved, and why</h2>" + "".join(f'<article><b>{x(c["move"])}</b><p>{x(c["why"])}</p><small>{x(c["confidence"].capitalize())}{": " + x(", ".join(c.get("sources", []))) if c.get("sources") else ""}</small></article>' for c in ep["causes"]))
    if n["quotes"]:
        b.append("<h2>The numbers</h2><table>"); g = None
        for r in n["quotes"]:
            if r["group"] != g: g = r["group"]; b.append(f'<tr><th colspan="3">{g}</th></tr>')
            c = r.get("change_bp", r.get("change_pct")); u = " bp" if "change_bp" in r else "%"
            shown = "n/a" if c is None else f'{c:+.{1 if u == " bp" else 2}f}{u}'; c = c or 0
            fig = f'{r["last"]:.2f}%' if g == "Yields" else f'{r["last"]:,.4f}' if g == "Currencies" and r["last"] < 10 else f'{r["last"]:,.2f}'
            b.append(f'<tr><td>{x(r["name"])}</td><td>{fig}</td><td class="{"u" if c > 0 else "d" if c < 0 else ""}">{shown}</td></tr>')
        t = dt.datetime.fromisoformat(n["snapshot_utc"])
        b.append(f'</table><p class="m">{x(n["source"])}, all taken at {t:%H:%M} UTC on {t.day} {t:%B}. Changes are against the previous close.</p>')
    if ep.get("question"): b.append(f'<h2>Today\'s question</h2><p>{x(ep["question"])}</p>')
    if tested:
        b.append("<h2>Microphone test</h2>" + "".join(f'<article><b>{"British" if l == "en" else "French"}, {d}</b><audio controls src="mic-{l}-{d}.mp3"></audio></article>' for l in tested for d in CFG["mic_filters"]))
    (site / "index.html").write_text(page("Morning briefing", "".join(b)))
    (site / "links.txt").write_text("\n".join([r["url"] for r in reads] + ([pod["url"]] if pod else [])))
    (site / "date.txt").write_text(ep["date"])

if __name__ == "__main__":
    {"numbers": cmd_numbers, "audition": cmd_audition, "build": cmd_build}[sys.argv[1]]()
