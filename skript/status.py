#!/usr/bin/env python3
"""Sista steget i "Uppdatera data": kontrollerar datafilerna och skriver status.js.

1. Varje datafil (umm.js, ei.js, pris.js, nyheter.js) kontrolleras. Är den trasig eller orimlig återställs den
   till senast publicerade version – en misslyckad körning får aldrig publicera halvfärdig data.
2. Hämtar faktisk kärnkraftsproduktion i Sverige (Energy-Charts.info, data från ENTSO-E, CC BY 4.0).
   Fliken använder den för att stämma av Nord Pools avbrottsmeddelanden mot en oberoende källa.
3. Skriver window.DATASTATUS = { korning, kallor: { id: { namn, ok, senast_ok, fel } }, karnkraft_faktisk }.
   Fältet larm är körningens minne: när fel med tålamod började, när Ei senast gick att nå och vilken dag larmet gick.
4. Fel med tålamod: ligger Energy-Charts nere eller går Ei inte att nå blir körningen röd (mejl) först efter tre dygn,
   och högst en gång per dag. Sidan visar felet direkt. Alla andra fel larmar genast (facit hamtning-26dec F6).
5. Priser i grannländerna (utland.js) är en sidokälla: kontrolleras och återställs som övriga, men larmar
   bara enligt punkt 4, när ingen zon har svarat på tre dygn. Sidan larmar inte överst (facit utland-6dec U7, U8).

Stegens utfall kommer via miljövariablerna UTFALL_UMM, UTFALL_EI, UTFALL_PRIS, UTFALL_NYHETER, UTFALL_UTLAND ("success"/"failure").
"""
import http.client, json, math, os, re, socket, ssl, subprocess, sys, threading, time, urllib.error, urllib.request
from datetime import date, datetime, time as klockslag, timedelta, timezone
from zoneinfo import ZoneInfo

ROT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
UT = os.path.join(ROT, "status.js")
NAMN = {"umm": "Nord Pool – driftmeddelanden", "ei": "Ei – Läget på elmarknaden",
        "pris": "Spotpris – elprisetjustnu.se", "produktion": "Faktisk kärnkraftsproduktion – Energy-Charts",
        "nyheter": "Nyhetsrubriker", "utland": "Priser i grannländerna"}
OMR = ["SE1", "SE2", "SE3", "SE4"]
SE = ZoneInfo("Europe/Stockholm")
UMM_MIN_TOTAL = 1000          # Nord Pools arkiv har tiotusentals meddelanden – nästan tomt svar = fel hos källan
UMM_MIN_ANDEL_AV_FORRA = 0.5
MW_MAX = 20000                # större än någon anläggning eller förbindelse i Norden
# öre/kWh per kvart. Samma ytterkanter som pris.py godkänner: −600 till +6 000 EUR/MWh gånger högsta växelkurs 20 kr/EUR.
# Snävare gräns här än där skulle underkänna en fil som hämtskriptet nyss godkänt.
ORE_MIN, ORE_MAX = -1200, 12000
UMM_MAX_UTAN_EFFEKT = 3       # samma regel som i umm.py
UMM_MAX_ANDEL_UTAN_EFFEKT = 0.2
TALAMOD = timedelta(hours=72)  # så länge får Energy-Charts eller Ei vara borta innan körningen blir röd
PRODUKTION_MAX_S = 90         # hela hämtningen av produktionen, med alla försök


def las_js(fil):
    with open(os.path.join(ROT, fil), encoding="utf-8") as f:
        t = f.read()
    if fil == "nyheter.js":
        m = re.fullmatch(r"\s*(?:/\*.*?\*/\s*)?window\.NYHETER\s*=\s*(\{.*\})\s*;?\s*", t, re.S)
        if not m:
            raise ValueError("fel form på nyheter.js")
        return json.loads(m.group(1))
    return json.loads(t[t.index("{", t.index("window.")):t.rindex("}") + 1])


def tal(x, lo, hi):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and lo <= x <= hi


def tid(s):
    """ISO-tid → UTC-tid, eller None om texten inte går att tolka. Utan tidszon = UTC (så skriver Nord Pool)."""
    if not isinstance(s, str):
        return None
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?$", s.strip())
    if not m:
        return None
    try:
        d = datetime.fromisoformat(m.group(1))
        zon = m.group(2)
        if not zon or zon == "Z":
            return d.replace(tzinfo=timezone.utc)
        tecken = 1 if zon[0] == "+" else -1
        siffror = zon[1:].replace(":", "")
        return (d - tecken * timedelta(hours=int(siffror[:2]), minutes=int(siffror[2:]))).replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError):
        return None


def datum(s):
    try:
        return datetime.strptime(str(s), "%Y-%m-%d").date()
    except ValueError:
        return None


def kvartar_i_dygn(dag):
    """96 vanliga dagar, 92 natten till sommartid, 100 natten till vintertid (svensk tid)."""
    a = datetime.combine(dag, klockslag.min, SE).astimezone(timezone.utc)
    b = datetime.combine(dag + timedelta(days=1), klockslag.min, SE).astimezone(timezone.utc)
    return int((b - a) / timedelta(minutes=15))


def kontroll_umm(d, forra=None):
    for k in ("produktion", "overforing", "ovrigt"):
        if not isinstance(d.get(k), list):
            return f"{k} saknas"
    if not isinstance(d.get("hamtat"), str) or not re.match(r"^\d{4}-\d\d-\d\dT", d["hamtat"]):
        return "hamtat saknas"
    if tid(d["hamtat"]) is None:
        return "hamtat går inte att tolka"
    if tid(d["hamtat"]) > datetime.now(timezone.utc) + timedelta(hours=1):
        return "hamtat ligger i framtiden"
    total = d.get("total")
    hamtade = d.get("hamtade")
    # Samma villkor som umm.py: minst hela arkivet. (Arkivet kan växa eller krympa med något meddelande medan sidorna hämtas.)
    if not isinstance(total, int) or isinstance(total, bool) or not isinstance(hamtade, int) or isinstance(hamtade, bool) or hamtade < total:
        return "ofullständig hämtning"
    if total < UMM_MIN_TOTAL:
        return f"bara {total} meddelanden hos källan"
    if isinstance(forra, int) and total < forra * UMM_MIN_ANDEL_AV_FORRA:
        return f"antalet meddelanden har rasat från {forra} till {total}"
    for m in d["produktion"] + d["overforing"]:
        if not isinstance(m, dict) or not isinstance(m.get("perioder"), list) or not m["perioder"]:
            return "meddelande utan perioder"
        for p in m["perioder"]:
            if not isinstance(p, dict):
                return "period med fel form"
            a, b = tid(p.get("start")), tid(p.get("stopp"))
            if a is None or b is None or b <= a:
                return "period med tid som inte går att tolka"
            # Sidan räknar med de här talen (MW borta). Saknas de eller är de orimliga visas hellre förra filen.
            if not tal(p.get("ej_tillg"), 0, MW_MAX):
                return f"orimlig eller saknad effekt ({p.get('ej_tillg')} MW)"
    for m in d["ovrigt"]:
        if not isinstance(m, dict) or tid(m.get("start")) is None or tid(m.get("stopp")) is None:
            return "övrigt meddelande med tid som inte går att tolka"
    # Avbrott som källan anmält utan MW-tal: enstaka godtas (de visas inte), många betyder formatbyte.
    ue = d.get("utan_effekt", [])
    if not isinstance(ue, list) or not all(isinstance(x, dict) for x in ue):
        return "utan_effekt har fel form"
    perioder = sum(len(m["perioder"]) for m in d["produktion"] + d["overforing"]) + len(ue)
    if len(ue) > max(UMM_MAX_UTAN_EFFEKT, perioder * UMM_MAX_ANDEL_UTAN_EFFEKT):
        return f"{len(ue)} av {perioder} avbrottsperioder saknar MW-tal"
    return None


def kontroll_ei(d):
    if not re.match(r"^\d{4}-W\d\d$", str(d.get("vecka", ""))):
        return "vecka saknas"
    if not re.match(r"^\d{4}-\d\d-\d\d$", str(d.get("publicerad", ""))):
        return "publicerad saknas"
    pub = datum(d["publicerad"])
    if pub is None or pub > datetime.now(timezone.utc).date() + timedelta(days=1) or pub.year < 2020:
        return "publiceringsdatum orimligt"
    if d["vecka"] != "%s-W%02d" % (d.get("ar"), d.get("veckonr") if isinstance(d.get("veckonr"), int) else -1):
        return "vecka stämmer inte med veckonummer och år"
    spot = d.get("spot") or {}
    for o in OMR:
        # Samma gränser som ei.py. Procenten har inget rimligt tak: från ett veckomedel nära noll blir den hur stor som helst.
        if not isinstance(spot.get(o), dict) or not tal(spot[o].get("medel"), -500, 4000) or not tal(spot[o].get("andring_proc"), -1e6, 1e6):
            return f"spotpris {o} saknas eller orimligt"
    m = d.get("magasin")
    if m is not None:
        if not isinstance(m, dict) or not (tal(m.get("sverige"), 0, 100) and tal(m.get("normal"), 0, 100) and tal(m.get("andring"), -25, 25)):
            return "magasinvärden orimliga"
        v = m.get("vecka")
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 53 or ((d["veckonr"] - v) % 52 not in (0, 1, 2) and (d["veckonr"] - v) % 53 not in (0, 1, 2)):
            return "magasinvecka stämmer inte med rapportveckan"
    return None


def kontroll_pris(d):
    dagar = d.get("dagar")
    if not isinstance(dagar, dict) or not dagar:
        return "dagar saknas"
    if tid(d.get("hamtat")) is None:
        return "hamtat går inte att tolka"
    if tid(d["hamtat"]) > datetime.now(timezone.utc) + timedelta(hours=1):
        return "hamtat ligger i framtiden"
    idag = datetime.now(timezone.utc).astimezone(SE).date()
    # "Spotpris ok" ska betyda att dagens priser finns – inte bara att filen går att läsa.
    if idag.isoformat() not in dagar:
        return f"dagens priser ({idag.isoformat()}) saknas"
    for k, dag in dagar.items():
        dt = datum(k) if re.match(r"^\d{4}-\d\d-\d\d$", str(k)) else None
        if dt is None:
            return "ogiltigt datum"
        if not isinstance(dag, dict):
            return f"dygnet {k} har fel form"
        if dt > idag + timedelta(days=1):
            return f"dygnet {k} ligger längre fram än imorgon"
        vantat = kvartar_i_dygn(dt)
        # Idag och imorgon används av fliken Spotpriser kvart för kvart – där krävs hela kurvan.
        kraver_kurva = dt >= idag
        har_kurva = any(isinstance(dag.get(o), dict) and "kvart" in dag[o] for o in OMR)
        for o in OMR:
            x = dag.get(o)
            if not isinstance(x, dict):
                return f"elområde {o} saknas {k}"
            if not (tal(x.get("eur_mwh"), -600, 6000) and tal(x.get("ore_kwh"), ORE_MIN, ORE_MAX)
                    and tal(x.get("min_ore"), ORE_MIN, ORE_MAX) and tal(x.get("max_ore"), ORE_MIN, ORE_MAX) and tal(x.get("n"), 20, 100)):
                return f"orimligt pris {k} {o}"
            if not (x["min_ore"] <= x["ore_kwh"] <= x["max_ore"]):
                return f"dygnsmedel utanför lägst–högst {k} {o}"
            if not (kraver_kurva or har_kurva):
                continue
            kv = x.get("kvart")
            if not isinstance(kv, list) or len(kv) != vantat or x["n"] != vantat:
                return f"ofullständigt dygn {k} {o} ({len(kv) if isinstance(kv, list) else 'ingen'} kvartar, väntat {vantat})"
            if not all(tal(v, ORE_MIN, ORE_MAX) for v in kv):
                return f"orimlig kvart {k} {o}"
            if abs(sum(kv) / len(kv) - x["ore_kwh"]) > 0.02 or abs(min(kv) - x["min_ore"]) > 0.011 or abs(max(kv) - x["max_ore"]) > 0.011:
                return f"dygnsvärden stämmer inte med kvartarna {k} {o}"
        if (kraver_kurva or har_kurva) and not tal(dag.get("exr"), 5, 20):
            return f"växelkurs saknas eller orimlig {k}"
    return None


def kontroll_nyheter(d):
    hamtat = tid(d.get("hamtat"))
    if hamtat is None or hamtat > datetime.now(timezone.utc) + timedelta(hours=1):
        return "ogiltig hämtningstid"
    kallor = d.get("kallor")
    if not isinstance(kallor, list) or not kallor:
        return "källor saknas"
    for k in kallor:
        if not isinstance(k, dict) or not isinstance(k.get("id"), str) or not k["id"] or not isinstance(k.get("ok"), bool):
            return "källa med fel form"
    if not any(k["ok"] for k in kallor):
        return "ingen källa svarade"
    if not isinstance(d.get("poster"), list):
        return "poster saknas"
    for p in d["poster"]:
        if not isinstance(p, dict) or not all(isinstance(p.get(k), str) and p[k].strip() for k in ("id", "rubrik", "lank", "kalla", "kid")):
            return "ofullständig nyhet"
        # En ny rubrik från en listsida får sakna tid tills den har daterats.
        if not re.match(r"^https?://\S+", p["lank"]) or (p.get("tid") is not None and tid(p["tid"]) is None):
            return "ogiltig länk eller tid"
    return None


UTLAND_ZONER = ["DE-LU", "PL", "DK2", "LT", "DK1", "NO1", "FI"]


def kontroll_utland(d):
    """Samma regler som utland.py: bara fria zoner (CC BY 4.0), dygnets alla kvartar, rimligt pris, inga dagar längre fram än i morgon."""
    if tid(d.get("hamtat")) is None:
        return "hamtat går inte att tolka"
    if tid(d["hamtat"]) > datetime.now(timezone.utc) + timedelta(hours=1):
        return "hamtat ligger i framtiden"
    zoner = d.get("zoner")
    if not isinstance(zoner, dict):
        return "zoner saknas"
    imorgon = datetime.now(timezone.utc).astimezone(SE).date() + timedelta(days=1)
    for z, x in zoner.items():
        if z not in UTLAND_ZONER or not isinstance(x, dict):
            return "okänd zon eller fel form"
        if not isinstance(x.get("licens"), str) or not x["licens"].startswith("CC BY 4.0"):
            return f"zon {z} utan fri licens"
        if not isinstance(x.get("dagar"), dict):
            return f"dagar saknas för {z}"
        for k, v in x["dagar"].items():
            dt = datum(k) if re.match(r"^\d{4}-\d\d-\d\d$", str(k)) else None
            if dt is None or dt > imorgon:
                return f"ogiltigt datum {z}"
            # Samma gränser som utland.py och pris.py (−600 till +6 000 EUR/MWh), och n = dygnets alla kvartar (Abbe 20 dec).
            if not isinstance(v, dict) or not tal(v.get("eur_mwh"), -600, 6000) or not isinstance(v.get("n"), int) or isinstance(v.get("n"), bool) \
                    or v["n"] != kvartar_i_dygn(dt):
                return f"ogiltigt pris {z} {k}"
    return None


def aterstall(fil):
    """Tillbaka till senast publicerade version (eller bort, om filen aldrig publicerats)."""
    r = subprocess.run(["git", "-C", ROT, "checkout", "--", fil], capture_output=True)
    if r.returncode != 0 and os.path.exists(os.path.join(ROT, fil)):
        os.remove(os.path.join(ROT, fil))


def tillfalligt(e):
    # HTTPError är också en URLError. T.ex. 404 ska inte döljas av ett tidigare värde.
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (429, 500, 502, 503, 504, 520, 521, 522, 523, 524)
    return isinstance(e, (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError,
                          http.client.HTTPException, ssl.SSLError))


def med_tidsgrans(f, sekunder):
    """Kör f men väntar högst så här länge. En källa som skickar några få byte i taget utlöser aldrig anslutningens egen tidsgräns."""
    svar = {}

    def kor():
        try:
            svar["varde"] = f()
        except Exception as e:  # noqa: BLE001
            svar["fel"] = e
    t = threading.Thread(target=kor, daemon=True)
    t.start()
    t.join(sekunder)
    if "fel" in svar:
        raise svar["fel"]
    if "varde" not in svar:
        raise TimeoutError(f"inget helt svar inom {sekunder} s")
    return svar["varde"]


def larm_med_talamod(gammalt, nere, kallor, ei_kontakt, nu):
    """Vilka av källorna i nere som ska göra körningen röd nu, och minnet till nästa körning (facit hamtning-26dec F6)."""
    def las(x):
        t = tid(x)
        return t if t is not None and t <= nu else None

    def skriv(t):
        return t.strftime("%Y-%m-%dT%H:%M:%SZ")
    gammalt = gammalt if isinstance(gammalt, dict) else {}
    forr = gammalt.get("sedan") if isinstance(gammalt.get("sedan"), dict) else {}
    kontakt = nu if ei_kontakt == "ja" else las(gammalt.get("ei_kontakt"))
    sedan = {}
    for k in nere:
        # Ei:s senast_ok flyttas fram även när bara den sparade rapporten godtogs. Därför gäller senaste kontakten före den.
        svarade = (kontakt or las(forr.get(k)) or las(kallor[k].get("senast_ok"))) if k == "ei" else las(kallor[k].get("senast_ok"))
        sedan[k] = max([t for t in (svarade, las(forr.get(k))) if t], default=nu)
    idag = nu.astimezone(SE).date()
    mejl = datum(gammalt.get("mejl"))
    if mejl and mejl > idag:
        mejl = None
    larma = [k for k in nere if nu - sedan[k] >= TALAMOD] if mejl != idag else []
    minne = {"sedan": {k: skriv(t) for k, t in sedan.items()}}
    if kontakt:
        minne["ei_kontakt"] = skriv(kontakt)
    if larma or mejl:
        minne["mejl"] = (idag if larma else mejl).isoformat()
    return larma, minne


def karnkraft():
    if os.environ.get("SIMULERA_FEL") == "produktion":
        raise RuntimeError("simulerat fel")
    # Utan datum svarar källan bara för innevarande dygn – och med 404 tills dygnets första värde finns
    # (ca 3 timmar efter midnatt). Därför frågar vi alltid efter i går + i dag (svensk tid).
    idag = datetime.now(SE).date()
    req = urllib.request.Request("https://api.energy-charts.info/public_power?country=se&start=%s&end=%s" % (idag - timedelta(days=1), idag),
                                 headers={"User-Agent": "abbes-verktyg-for-el (GitHub Actions, 1 gang/timme)"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                d = json.loads(r.read().decode("utf-8"))
            break
        except Exception as e:  # noqa: BLE001
            # Svaret kan ha klippts av. Kvarstående avkodningsfel räknas som formatfel.
            if i == 2 or not (tillfalligt(e) or isinstance(e, (json.JSONDecodeError, UnicodeDecodeError))):
                raise
            time.sleep(8 * (i + 1))
    serie = next((p.get("data") for p in d.get("production_types", []) if str(p.get("name", "")).strip().lower() == "nuclear"), None)
    tider = d.get("unix_seconds") or []
    if not isinstance(serie, list) or not serie or not isinstance(tider, list) or len(serie) != len(tider):
        raise RuntimeError("oväntat format")
    for v, ts in zip(reversed(serie), reversed(tider)):
        if v is not None:
            if not tal(v, 0, 8000):
                raise RuntimeError(f"orimligt värde {v}")
            alder = time.time() - ts
            if alder < -3600:
                raise RuntimeError("värdets tid ligger i framtiden")
            if alder > 6 * 3600:
                raise RuntimeError("värdet är äldre än 6 timmar")
            return {"mw": round(v), "tid": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "kalla": "Energy-Charts.info (data från ENTSO-E)"}
    raise RuntimeError("inget värde")


def main():
    nu_tid = datetime.now(timezone.utc)
    nu = nu_tid.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        gammal = las_js("status.js")
    except Exception:  # noqa: BLE001
        gammal = {}
    gk = gammal.get("kallor")
    gk = {k: v for k, v in gk.items() if isinstance(v, dict)} if isinstance(gk, dict) else {}
    kallor, fel, nere = {}, [], []      # nere = fel med tålamod
    # Git innehåller låsta filer. Jämför med senaste godkända total i den upplåsta statusfilen.
    umm_total = gk.get("umm", {}).get("total")
    for kid, fil, kontroll in (("umm", "umm.js", kontroll_umm), ("ei", "ei.js", kontroll_ei), ("pris", "pris.js", kontroll_pris),
                               ("nyheter", "nyheter.js", kontroll_nyheter)):
        utfall = os.environ.get("UTFALL_" + kid.upper(), "success")
        orsak = "" if utfall == "success" else "hämtningen misslyckades"
        try:
            d = las_js(fil)
            brist = kontroll(d, umm_total) if kid == "umm" else kontroll(d)
        except FileNotFoundError:
            brist = "filen finns inte"
        except Exception as e:  # noqa: BLE001
            brist = f"går inte att läsa ({type(e).__name__})"
        if brist:
            print(f"VARNING: {fil} underkänd ({brist}) – återställer senast publicerade version.", file=sys.stderr)
            aterstall(fil)
            orsak = f"ny data underkändes ({brist})"
        ok = not orsak
        kallor[kid] = {"namn": NAMN[kid], "ok": ok, "senast_ok": nu if ok else gk.get(kid, {}).get("senast_ok"), "fel": orsak}
        if kid == "umm":
            kallor[kid]["total"] = d["total"] if ok else umm_total
        if not ok:
            # Ei gick inte att nå, och den sparade rapporten är för gammal men hel: tålamod. Allt annat larmar genast.
            (nere if kid == "ei" and not brist and os.environ.get("EI_KONTAKT") == "nej" else fel).append(kid)
    faktisk = gammal.get("karnkraft_faktisk")
    try:
        faktisk = med_tidsgrans(karnkraft, PRODUKTION_MAX_S)
        kallor["produktion"] = {"namn": NAMN["produktion"], "ok": True, "senast_ok": nu, "fel": ""}
    except Exception as e:  # noqa: BLE001
        print(f"VARNING: faktisk kärnkraftsproduktion: {e}", file=sys.stderr)
        kallor["produktion"] = {"namn": NAMN["produktion"], "ok": False, "senast_ok": gk.get("produktion", {}).get("senast_ok"), "fel": str(e)[:120]}
        nere.append("produktion")
    # Sidokälla: larmar bara när ingen zon har svarat på tre dygn.
    # V3-5: utland.py skriver varv=ja/nej till GITHUB_OUTPUT; yml skickar det hit som UTLAND_VARV. Inget varv = förra statusen står kvar.
    if os.environ.get("UTLAND_VARV") == "nej" and isinstance(gk.get("utland"), dict):
        kallor["utland"] = gk["utland"]
    else:
        orsak, hamtat_ut = "" if os.environ.get("UTFALL_UTLAND", "success") == "success" else "hämtningen misslyckades", None
        if os.path.exists(os.path.join(ROT, "utland.js")):
            try:
                du = las_js("utland.js")
                brist = kontroll_utland(du)
            except Exception as e:  # noqa: BLE001
                brist = f"går inte att läsa ({type(e).__name__})"
            if brist:
                print(f"VARNING: utland.js underkänd ({brist}) – återställer senast publicerade version.", file=sys.stderr)
                aterstall("utland.js")
                orsak = f"ny data underkändes ({brist})"
            else:
                hamtat_ut = du["hamtat"]
        elif not orsak:
            orsak = "filen finns inte"
        # senast_ok = tiden för senaste varv där minst en zon svarade (UTLAND.hamtat), inte körningens tid (V3-5).
        kallor["utland"] = {"namn": NAMN["utland"], "ok": not orsak, "senast_ok": hamtat_ut or gk.get("utland", {}).get("senast_ok"), "fel": orsak}
    if not kallor["utland"].get("ok"):
        nere.append("utland")
    if os.environ.get("SIMULERA_FEL") == "produktion":
        # Larmar genast, så att larmet går att prova för hand. Minnet ändras inte.
        larma, larm = ["produktion"], gammal.get("larm") or {}
    else:
        larma, larm = larm_med_talamod(gammal.get("larm"), nere, kallor, os.environ.get("EI_KONTAKT"), nu_tid)
        if nere:
            print("Fel med tålamod:", ", ".join(f"{k} (svarade senast {larm['sedan'][k]})" for k in nere), "– larmar nu." if larma else "– larmar inte den här gången.")
    fel += larma
    data = {"korning": nu, "kallor": kallor, "karnkraft_faktisk": faktisk, "larm": larm}
    with open(UT, "w", encoding="utf-8") as f:
        f.write("/* Skrivs automatiskt av skript/status.py vid varje körning – ändra inte för hand. */\nwindow.DATASTATUS = "
                + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n")
    print("Status:", ", ".join(f"{k}={'ok' if v['ok'] else 'FEL'}" for k, v in kallor.items()))
    ut = os.environ.get("GITHUB_OUTPUT")
    if ut:
        with open(ut, "a", encoding="utf-8") as f:
            f.write("fel=" + ",".join(fel) + "\n")


if __name__ == "__main__":
    main()
