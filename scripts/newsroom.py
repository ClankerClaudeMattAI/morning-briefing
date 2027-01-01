"""Morning briefing. Commands: numbers | audition | build   (standard library + ffmpeg only)"""
import base64, datetime as dt, email.utils, hashlib, html, json, os, pathlib, re, shutil, subprocess, sys, time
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
CSS = """
:root{color-scheme:dark;--bg:#040403;--panel:#11100d;--line:#2b2720;--t:#ece7dd;--m:#a69d8d;--o:#f7a52b;--h:var(--o);--u:#4cd08a;--d:#ff7a70;--bar:#000;--f:Barlow,system-ui,sans-serif;--c:"Barlow Condensed",Barlow,system-ui,sans-serif}
[data-theme=midnight]{--bg:#14171c;--panel:#1c2027;--line:#30353e;--t:#eceae4;--m:#a4a9b3;--o:#f0929d;--h:#eceae4;--u:#7fd0a3;--d:#f29a94;--bar:#0f1216}
[data-theme=light]{color-scheme:light;--bg:#fcfbf8;--panel:#f1f0ea;--line:#dad8d0;--t:#1b1c1e;--m:#5f6368;--o:#0b57d0;--h:#1b1c1e;--u:#14713d;--d:#b3261e;--bar:#fff}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}body{margin:0;background:var(--bg);color:var(--t);font:18px/1.5 var(--f)}p{margin:6px 0}a{color:var(--o);text-underline-offset:3px}small,.m{color:var(--m);font-size:15px}.u{color:var(--u)}.d{color:var(--d)}a:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid var(--o);outline-offset:2px}
.tape{position:sticky;top:0;z-index:3;height:68px;background:var(--bar);border-bottom:1px solid var(--o);overflow:hidden}.tape iframe{display:block;border:0;width:100%;height:72px;color-scheme:normal}.tape>div{width:2300px;animation:pan 60s linear infinite alternate}.tape:hover>div{animation-play-state:paused}@keyframes pan{0%,4%{transform:none}96%,to{transform:translateX(calc(100vw - 2300px))}}@media(prefers-reduced-motion:reduce){.tape{overflow-x:auto}.tape>div{animation:none}}
.themes{display:flex;flex-wrap:wrap;gap:0;margin:8px 0 0 -8px}.themes button,#jump{font:500 16px var(--f);color:var(--m);background:none;border:0;cursor:pointer;min-height:44px;padding:0 8px;display:flex;align-items:center;gap:8px}.themes button[aria-pressed=true]{color:var(--t);text-decoration:underline;text-decoration-color:var(--o);text-underline-offset:6px;text-decoration-thickness:2px}.themes i{width:16px;height:16px;border-radius:50%;border:3px solid}
.top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap}.top>a{font-weight:600;padding:10px 0}.still{display:flex;justify-content:space-between;align-items:center;min-height:44px}
#q{width:100%;font:18px var(--f);color:var(--t);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px;margin:12px 0}#q:focus{outline:2px solid var(--o)}.arc details details{margin-left:14px}.arc summary{font:600 21px/44px var(--c);color:var(--h)}.arc details details summary{font-size:19px}.arc ul,ul.arc{list-style:none;margin:0 0 8px 14px;padding:0}ul.arc{margin-left:0}.arc li{padding:9px 0;border-bottom:1px solid var(--line)}.arc li a{font-weight:600}.arc li p{color:var(--m);font-size:16px;margin:2px 0}.arc mark{background:none;color:var(--o);font-weight:600}.say p{margin:12px 0}
#jump{position:fixed;right:14px;bottom:calc(14px + env(safe-area-inset-bottom));z-index:4;background:var(--panel);color:var(--t);border:1px solid var(--o);border-radius:22px;padding:0 16px;font-weight:600}
main{max-width:1180px;margin:auto;padding:22px 18px 90px}header{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:0 16px;margin-bottom:10px}h1{font:700 38px/1.1 var(--c);margin:0;color:var(--h)}h2{font:600 26px/1.2 var(--c);margin:0}.big{color:var(--h);margin:0 0 6px}h3{font:600 18px/1.3 var(--c);color:var(--m);margin:16px 0 2px}
.player{position:sticky;top:68px;z-index:2;background:var(--bg);padding:10px 0;border-bottom:1px solid var(--line)}audio{display:block;width:100%}
.note{padding:14px 0 14px 14px;border-left:3px solid transparent;border-bottom:1px solid var(--line);scroll-margin-top:148px}.note.on{border-left-color:var(--o);background:var(--panel)}.jump{all:unset;box-sizing:border-box;cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:12px;width:100%;min-height:44px;padding-right:10px}.jump span{font:500 17px var(--c);color:var(--o);font-variant-numeric:tabular-nums}
.note ul{margin:4px 0;padding-left:20px}.note li{margin:6px 0}.note li::marker{color:var(--o)}.note ul.chips{list-style:none;padding:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));gap:8px 16px;margin:2px 0 10px;font:500 20px/1.25 var(--c);font-variant-numeric:tabular-nums}.note .chips li{margin:0}.chips b{display:block;font:500 15px/1.3 var(--f);color:var(--m)}.chips span{display:block}.chips span,td span{white-space:nowrap}
.go{display:flex;flex-wrap:wrap;gap:0 22px}.go a{padding:9px 0;font-weight:600;font-size:16px}
.side>section,.links{margin-top:34px}.side article{padding:11px 0;border-bottom:1px solid var(--line)}.side article a{font-weight:600}table{width:100%;table-layout:fixed;border-collapse:collapse;font:500 18px/1.3 var(--c);font-variant-numeric:tabular-nums}td{padding:7px 0;border-bottom:1px solid var(--line)}td+td{text-align:right;padding-left:12px}td:first-child{width:42%}details{margin-top:8px}summary{cursor:pointer;min-height:44px;font-weight:600;line-height:44px;color:var(--o)}
.links{scroll-margin-top:132px;border-top:1px solid var(--o);padding-top:20px;display:grid;grid-template-columns:1fr 1fr;gap:20px 24px}.links h2{font-size:21px;color:var(--h);margin-bottom:4px}.links a{display:block;padding:9px 0;color:var(--t);text-decoration:none;font-size:17px}.links a:hover{color:var(--o)}
@media(min-width:900px){.cols{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(0,1fr);gap:44px;align-items:start}.side>section:first-child{margin-top:12px}.links{grid-template-columns:repeat(4,1fr)}}
section h2+audio{margin-top:10px}"""
JS = """(function(){var a=document.getElementById('a'),n=[].slice.call(document.querySelectorAll('.note')),cur=-1,touched=0;
function T(k){return+n[k].dataset.t}
['touchmove','wheel'].forEach(function(e){addEventListener(e,function(){touched=Date.now()},{passive:true})});
if(a){a.ontimeupdate=function(){var k=-1;for(var j=0;j<n.length;j++)if(a.currentTime>=T(j)-.3)k=j;if(k===cur)return;if(cur>=0)n[cur].classList.remove('on');cur=k;if(k<0)return;n[k].classList.add('on');
if(!a.paused&&Date.now()-touched>8000)n[k].scrollIntoView({behavior:matchMedia('(prefers-reduced-motion:reduce)').matches?'auto':'smooth',block:'start'})};
n.forEach(function(e,k){e.querySelector('.jump').onclick=function(){a.currentTime=T(k);a.play()}})}
var pace=document.querySelector('.tape>div');if(pace)pace.style.animationDuration=Math.max(20,(2300-innerWidth)/32)+'s';
var d=document.documentElement,b=[].slice.call(document.querySelectorAll('.themes button')),tape=document.querySelector('.tape>div'),shade='';
function banner(){var w=d.dataset.theme==='light'?'light':'dark';if(!tape||w===shade)return;shade=w;var f=document.createElement('iframe');f.title='Live prices from TradingView';f.src='https://www.tradingview-widget.com/embed-widget/tickers/?locale=en#'+encodeURIComponent(JSON.stringify({symbols:JSON.parse(tape.dataset.symbols).map(function(x){return{proName:x[0],title:x[1]}}),colorTheme:w,isTransparent:true,showSymbolLogo:false,width:'100%',height:72,utm_source:location.hostname,utm_medium:'widget',utm_campaign:'tickers'}));tape.replaceChildren(f)}
function theme(t){d.dataset.theme=t;b.forEach(function(x){x.setAttribute('aria-pressed',x.value===t)});document.querySelector('meta[name=theme-color]').content=getComputedStyle(d).getPropertyValue('--bg').trim();banner()}
b.forEach(function(x){x.onclick=function(){theme(x.value);try{localStorage.setItem('theme',x.value)}catch(e){}}});theme(d.dataset.theme||'terminal');
var j=document.getElementById('jump');if(!j)return;var l0=0,l=document.querySelector('.links'),low=false;
new IntersectionObserver(function(e){low=e[0].isIntersecting;j.textContent=low?'\u2191 Top':'\u2193 Links'}).observe(l);
j.onclick=function(){touched=Date.now();var how=matchMedia('(prefers-reduced-motion:reduce)').matches?'auto':'smooth';low?scrollTo({top:0,behavior:how}):l.scrollIntoView({behavior:how})}})();"""
def page(title, body, before=""):
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><link rel="manifest" href="{CFG["site_url"]}/manifest.json"><link rel="apple-touch-icon" href="{CFG["site_url"]}/icon.png"><link rel="icon" href="{CFG["site_url"]}/icon.png"><meta name="apple-mobile-web-app-title" content="Briefing"><meta name="theme-color" content="#040403"><script>try{{document.documentElement.dataset.theme=localStorage.getItem("theme")||"terminal"}}catch(e){{}}</script><title>{html.escape(title)}</title>'
            f'<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@500;600;700&family=Barlow:wght@400;500;600&display=swap"><style>{CSS}</style>{before}<main>{body}</main></html>')

def check(ep):
    e = []
    try: dt.date.fromisoformat(ep.get("date", ""))
    except (ValueError, TypeError): e.append("date must be YYYY-MM-DD")
    seg = ep.get("segments") or []
    if not seg: e.append("no segments")
    if any(s.get("voice") not in ("en", "fr") or not str(s.get("text", "")).strip() for s in seg): e.append("each segment needs voice en/fr and text")
    if not any(s.get("voice") == "fr" for s in seg): e.append("the French section is missing")
    if any(c.get("confidence") not in ("widely reported", "one source", "unclear") for c in ep.get("causes", [])): e.append("bad confidence label")
    links = ep.get("reads", []) + [l for n in ep.get("notes", []) for l in n.get("links", [])] + ([ep["podcast"]] if ep.get("podcast") else [])
    if any(not str(l.get("url", "")).startswith("https://") for l in links): e.append("links must start https://")
    at = [n.get("from") for n in ep.get("notes", [])]
    if not at or any(not isinstance(a, int) or not 0 <= a < len(seg) for a in at) or at != sorted(set(at)) or any(not n.get("heading") or not n.get("points") for n in ep["notes"]): e.append("notes need a heading, points and a rising 'from' segment number")
    if e: raise SystemExit("episode.json problems: " + "; ".join(e))

def chunks(segs, limit=1800):
    """Join neighbouring segments into few voice requests: [voice, text, [segment numbers]]"""
    out = []
    for n, s in enumerate(segs):
        t = s["text"].strip()
        if out and out[-1][0] == s["voice"] and len(out[-1][1]) + len(t) < limit: out[-1][1] += "\n\n" + t; out[-1][2].append(n)
        else: out.append([s["voice"], t, [n]])
    return out

def voiced(lang, text):
    """Reuse audio already made for identical words, so a page change costs no voice requests."""
    voice, style = CFG["voices"][lang], CFG["style"][lang]
    f = ROOT / "cache" / (hashlib.sha256(f"{voice}|{style}|{text}".encode()).hexdigest()[:24] + ".wav")
    if not f.exists(): f.parent.mkdir(exist_ok=True); f.write_bytes(speak(text, voice, style))
    return f.read_bytes()

def seconds(f):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)]))

def cmd_build():
    ep = load("data/episode.json") or {}; check(ep)
    if not all(CFG["voices"].values()): raise SystemExit("Choose the voices first (config.json > voices)")
    site = ROOT / "site"; site.mkdir(exist_ok=True); parts, tested, starts, clock = [], [], {}, 0.0
    for i, (lang, text, members) in enumerate(chunks(ep["segments"])):
        raw, wav = site / f"{i}.raw.wav", site / f"{i}.wav"
        raw.write_bytes(voiced(lang, text))
        level = ",loudnorm=I=-16:TP=-1.5"
        ffmpeg("-i", raw, "-af", CFG["mic_filters"][CFG["mic_distance"]] + level + ",apad=pad_dur=0.6", "-ar", 44100, "-ac", 1, wav)
        if CFG.get("mic_test") and lang not in tested:
            tested.append(lang)
            for d, f in CFG["mic_filters"].items():
                ffmpeg("-i", raw, "-t", 14, "-af", f + level, "-ar", 44100, "-ac", 1, "-b:a", "128k", site / f"mic-{lang}-{d}.mp3")
        raw.unlink(); parts.append(wav)
        # Where each segment starts, estimated from its share of the words in this stretch of audio.
        length, sizes = seconds(wav), [len(ep["segments"][m]["text"]) for m in members]
        for k, m in enumerate(members): starts[m] = clock + (length - 0.6) * sum(sizes[:k]) / sum(sizes)
        clock += length
    lst = site / "list.txt"; lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
    ffmpeg("-f", "concat", "-i", lst, "-b:a", "128k", site / "latest.mp3")
    for p in parts + [lst]: p.unlink()
    save_episode(ep, starts, site)

KEEP = "data/archive"
THEMES = ('<div class="themes" role="group" aria-label="Theme"><button value="terminal"><i style="background:#f7a52b;border-color:#000"></i>Terminal</button><button value="midnight"><i style="background:#f0929d;border-color:#14171c"></i>Midnight</button><button value="light"><i style="background:#0b57d0;border-color:#e4e2da"></i>Light</button></div>')

def save_episode(ep, starts, site):
    """Record today's episode, then build the front page, one light page per day, and the searchable archive."""
    f, old = f"{KEEP}/{ep['date']}.json", load(f"{KEEP}/{ep['date']}.json")
    same = old and old["episode"]["written_at"] == ep["written_at"]  # a redesign must not change that day's numbers
    save(f, {"episode": ep, "numbers": old["numbers"] if same else load("data/numbers.json", {"quotes": []}), "starts": [round(starts[i], 1) for i in sorted(starts)]})
    days = sorted((load(f"{KEEP}/{p.name}") for p in (ROOT / KEEP).glob("*.json")), key=lambda d: d["episode"]["date"], reverse=True)
    today = dt.date.fromisoformat(ep["date"])
    store = ROOT / "cache" / "audio"; store.mkdir(parents=True, exist_ok=True)
    shutil.copy(site / "latest.mp3", store / f"{ep['date']}.mp3")
    for w in (ROOT / "cache").glob("*.wav"):
        if time.time() - w.stat().st_mtime > 3 * 86400: w.unlink()
    for m in store.glob("*.mp3"):
        if (today - dt.date.fromisoformat(m.stem)).days >= CFG["audio_days"]: m.unlink()
    (site / "index.html").write_text(render(days[0] if days[0]["episode"]["date"] == ep["date"] else load(f), "front"))
    for d in days:
        date = d["episode"]["date"]; out = site / "archive" / date; out.mkdir(parents=True, exist_ok=True); m = store / f"{date}.mp3"
        recent = 0 <= (today - dt.date.fromisoformat(date)).days < CFG["audio_days"]
        if recent and not m.exists():
            try: m.write_bytes(http(f"{CFG['site_url']}/archive/{date}/audio.mp3", tries=1))
            except RuntimeError: pass
        if recent and m.exists(): shutil.copy(m, out / "audio.mp3")
        (out / "index.html").write_text(render(d, "audio" if (out / "audio.mp3").exists() else "transcript"))
    archive(days, site)
    for p in (ROOT / "assets").glob("*"): shutil.copy(p, site / p.name)
    (site / "date.txt").write_text(ep["date"])

def nice(date, year=True):
    d = dt.date.fromisoformat(date); return f"{d:%A} {d.day} {d:%B}" + (f" {d.year}" if year else "")

def archive(days, site):
    x, tree, index = html.escape, {}, []
    for d in days:
        e = d["episode"]; day = dt.date.fromisoformat(e["date"]); monday = day - dt.timedelta(days=day.weekday())
        tree.setdefault(day.year, {}).setdefault(f"{day:%B}", {}).setdefault(f"Week of {monday.day} {monday:%B}", []).append(e)
        words = [n["heading"] + ". " + " ".join(n["points"]) for n in e["notes"]] + [s["text"] for s in e["segments"]]
        words += [f"{r['title']} ({r.get('source', '')}). {r.get('why', '')}" for r in e.get("reads", [])] + [f"{c['move']}: {c['why']}" for c in e.get("causes", [])] + [e.get("question", "")]
        index.append([e["date"], " ".join(words)])
    def day(e): return f'<li data-d="{e["date"]}"><a href="{e["date"]}/">{nice(e["date"], False)}</a><p>{x(", ".join(n["heading"] for n in e["notes"][:5]))}</p></li>'
    b = ['<header><h1>Archive</h1><p><a href="../">Today\'s briefing</a></p></header>' + THEMES + '<input id="q" type="search" placeholder="Search every briefing" aria-label="Search every briefing"><p id="n" class="m" role="status"></p><ul id="r" class="arc" hidden></ul><div id="all" class="arc">']
    for i, (year, months) in enumerate(tree.items()):
        b.append(f'<details{" open" if not i else ""}><summary>{year}</summary>')
        for j, (month, weeks) in enumerate(months.items()):
            b.append(f'<details{" open" if not i and not j else ""}><summary>{month}</summary>')
            for k, (week, eps) in enumerate(weeks.items()):
                b.append(f'<details{" open" if not i and not j and not k else ""}><summary>{week}</summary><ul>{"".join(map(day, eps))}</ul></details>')
            b.append("</details>")
        b.append("</details>")
    (site / "archive" / "index.html").write_text(page("Briefing archive", "".join(b) + f"</div><script>{JS}</script><script>{FIND}</script>"))
    (site / "archive" / "search.json").write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")))

FIND = """(function(){var q=document.getElementById('q'),r=document.getElementById('r'),all=document.getElementById('all'),n=document.getElementById('n'),data;
function plain(s){return s.normalize('NFD').replace(/[\\u0300-\\u036f]/g,'').toLowerCase()}
function go(){var w=plain(q.value).split(/\\s+/).filter(Boolean);r.textContent='';r.hidden=!w.length;all.hidden=!!w.length;n.textContent='';if(!w.length)return;if(!data){n.textContent='Loading';return}
var hits=data.filter(function(d){return w.every(function(k){return d[2].indexOf(k)>=0})});n.textContent=hits.length===1?'1 briefing':hits.length+' briefings';
hits.slice(0,100).forEach(function(d){var li=document.createElement('li'),a=document.createElement('a'),p=document.createElement('p'),m=document.createElement('mark'),at=d[2].indexOf(w[0]),from=Math.max(0,at-60);a.href=d[0]+'/';a.textContent=new Date(d[0]+'T12:00').toLocaleDateString('en-GB',{weekday:'long',day:'numeric',month:'long',year:'numeric'});m.textContent=d[1].substr(at,w[0].length);p.append((from?'\u2026':'')+d[1].slice(from,at),m,d[1].substr(at+w[0].length,90)+'\u2026');li.append(a,p);r.append(li)})}
q.oninput=go;fetch('search.json').then(function(x){return x.json()}).then(function(j){data=j.map(function(d){var t=d[1].normalize('NFC'),f=Array.from(t).map(function(c){var k=plain(c);return k.length===1?k:c}).join('');return[d[0],t,f]});go()}).catch(function(){n.textContent='Search is unavailable. Please reload the page.'})})();"""

def render(record, kind):
    """kind: front (today), audio (archived, still playable) or transcript (archived, audio removed)"""
    ep, n, starts, front = record["episode"], json.loads(json.dumps(record["numbers"])), record["starts"], kind == "front"
    x = html.escape
    n["quotes"] = [q for q in n["quotes"] if q["name"] not in ep.get("hide", [])]
    by = {q["name"]: q for q in n["quotes"]}
    def figure(r):
        g, last = r["group"], r["last"]
        return f"{last:.2f}%" if g == "Yields" else f"{last:,.4f}" if g == "Currencies" and last < 10 else f"{last:,.2f}" if last < 1000 else f"{last:,.0f}"
    def change(r):
        bp = "change_bp" in r; c = r["change_bp"] if bp else r["change_pct"]
        if c is None: return '<span class="m">no change data</span>'
        arrow, cls = ("\u25b2", "u") if c > 0 else ("\u25bc", "d") if c < 0 else ("", "")
        return f'<span class="{cls}">{arrow} {abs(c):.{1 if bp else 2}f}{" bp" if bp else "%"}</span>'
    def go(note):
        out = [f'<a href="{x(l["url"], True)}">{x(l["label"])}</a>' for l in note.get("links", [])] + [ft(note.get("ft_search"))]
        return f'<div class="go">{"".join(out)}</div>' if any(out) else ""
    def ft(q): return f'<a href="https://www.ft.com/search?{urllib.parse.urlencode({"q": q, "sort": "date"})}">Find this in the FT</a>' if q else ""
    b = [f'<header><h1>Morning briefing</h1><p class="m">{nice(ep["date"])}</p></header><div class="top">{THEMES}' + ('<a href="archive/">Archive</a>' if front else '<a href="../">Archive</a>') + "</div>"]
    if kind != "transcript": b.append(f'<div class="player"><audio id="a" controls preload="metadata" src="{"latest" if front else "audio"}.mp3?{ep["date"]}-{now():%H%M}"></audio></div>')
    b.append('<div class="cols"><section class="read">')
    for note in ep["notes"]:
        first = note["from"]; fr = ep["segments"][first]["voice"] == "fr"; t = starts[first]
        chips = "".join(f'<li><b>{x(q)}</b> {figure(by[q])} {change(by[q])}</li>' for q in note.get("figures", []) if q in by)
        b.append(f'<article class="note" data-t="{t:.1f}"{" lang=fr" if fr else ""}><h2>' + (f'<span class="still">{x(note["heading"])}</span>' if kind == "transcript" else f'<button class="jump" title="Play from here">{x(note["heading"])}<span>{int(t // 60)}:{int(t % 60):02d}</span></button>') + "</h2>"
                 + (f'<ul class="chips">{chips}</ul>' if chips else "") + "<ul>" + "".join(f"<li>{x(p)}</li>" for p in note["points"]) + f'</ul>{go(note)}</article>')
    if kind == "transcript":
        b.append('<section class="say"><h2 class="big" style="margin-top:34px">Transcript</h2>' + "".join(f'<p{" lang=fr" if g["voice"] == "fr" else ""}>{x(g["text"])}</p>' for g in ep["segments"]) + "</section>")
    b.append('</section><div class="side">')
    reads, pod = list(ep.get("reads", [])), ep.get("podcast")
    b.append('<section><h2 class="big">Reading list</h2>')
    for r in reads: b.append(f'<article><a href="{x(r["url"], True)}">{x(r["title"])}</a><p>{x(r.get("why",""))}</p><small>{x(r.get("source",""))}</small></article>')
    if pod: b.append(f'<article><a href="{x(pod["url"], True)}">{x(pod["title"])}</a><p>{x(pod.get("summary",""))}</p><small>The Rest Is Politics</small></article>')
    b.append(('<article><a href="https://www.ft.com/the-big-read">The FT Big Read</a><p>Opens the latest ones.</p><small>FT</small></article>' if front else "") + "</section>")
    if n["quotes"]:
        b.append('<section><h2 class="big">The numbers</h2><div class="nums">')
        for g in dict.fromkeys(q["group"] for q in n["quotes"]):
            b.append(f"<div><h3>{g}</h3><table>" + "".join(f'<tr><td>{x(q["name"])}</td><td>{figure(q)}</td><td>{change(q)}</td></tr>' for q in n["quotes"] if q["group"] == g) + "</table></div>")
        t = dt.datetime.fromisoformat(n["snapshot_utc"])
        b.append(f'</div><p class="m">All from CNBC, taken together at {t:%H:%M} UTC on {t.day} {t:%B}. Changes are against the previous close.' + (' The moving banner is separate: it shows <a href="https://www.tradingview.com/" rel="noopener">live prices from TradingView</a>.' if front else "") + "</p></section>")
    if ep.get("causes"):
        b.append('<section><h2 class="big">What moved, and why</h2>' + "".join(f'<article><b>{x(c["move"])}</b><p>{x(c["why"])}</p><small>{x(c["confidence"].capitalize())}{": " + x(", ".join(c.get("sources", []))) if c.get("sources") else ""}</small></article>' for c in ep["causes"]) + "</section>")
    if ep.get("question"):
        ans = "".join(f"<p>{x(p)}</p>" for p in ep.get("answer", []))
        b.append(f'<section><h2 class="big">Today\'s question</h2><p>{x(ep["question"])}</p>' + (f"<details><summary>Show the answer</summary>{ans}</details>" if ans else "") + "</section>")
    if not front: return page(f"Briefing, {nice(ep['date'])}", "".join(b) + f"</div></div><script>{JS}</script>")
    b.append('</div></div><nav class="links">' + "".join(f'<section><h2>{x(g["title"])}</h2>' + "".join(f'<a href="{x(u, True)}" target="_blank" rel="noopener">{x(t)}</a>' for t, u in g["links"]) + "</section>" for g in load("links.json", [])) + "</nav>")
    tape = f'<div class="tape" aria-label="Live prices"><div data-symbols="{x(json.dumps(CFG["banner"]), True)}"></div></div>'
    b.append('<button id="jump">\u2193 Links</button>')
    return page("Morning briefing", "".join(b) + f"<script>{JS}</script>", tape)

if __name__ == "__main__":
    {"numbers": cmd_numbers, "audition": cmd_audition, "build": cmd_build}[sys.argv[1]]()
