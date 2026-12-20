#!/usr/bin/env python3
"""Kontrollkörning: hämtar varje källa på nytt och jämför med datafilerna i repot, värde för värde.

Skriver bara till körloggen och ändrar ingenting i repot (workflow:n committar inte).
Oberoende prisdata (Energy-Charts) skrivs aldrig ut – bara skillnaden mot våra värden.

Går automatiskt en gång per dygn (kontroll.yml). Sist skrivs raden KO DOMSLUT:
  KONTROLL_LAGE=provdrift (standard)  körningen blir aldrig röd av en avvikelse, domslutet loggas bara
  KONTROLL_LAGE=skarpt                en avvikelse av klassen "hard" gör körningen röd (GitHub mejlar då)
"""
import copy, json, os, subprocess, sys, traceback, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
SE = ZoneInfo("Europe/Stockholm")
OMR = ["SE1", "SE2", "SE3", "SE4"]


# Loggen i GitHub är publik. Därför skrivs bara domslut, antal, tider och avvikelser – aldrig själva uppgifterna
# (rubriker, meddelanden, MW-tal, priser). KONTROLL_VISA_ALLT=ja visar allt och får bara användas på egen dator.
VISA_ALLT = os.environ.get("KONTROLL_VISA_ALLT", "") == "ja"
TYSTA = {"UMM-RA-KARN", "UMM-RA-LEDNING", "UMM-FIL-OVRIGT", "NYHET", "STATUS-RA"}
RENSA = {"mw", "karnkraft_senaste_mw", "rubrik", "lank", "anm", "spot", "magasin", "url", "stdout", "stderr", "enhet", "typer",
         "medel_eur_mwh", "medel_ore", "min_ore", "max_ore", "lagrat_varden"}
ANTAL = {"ra", "fil", "nya_eller_andrade", "borta", "nya", "andrade"}
_tysta = {}

# ───────────────────────── DOMSLUT ─────────────────────────
# Varje kontroll antecknar det som inte stämmer. Tre klasser:
#   hard    = datafilen i repot stämmer inte med källan, den godkänns inte av den skarpa kontrollen, eller en del har kraschat.
#             Det enda som gör körningen röd i skarpt läge.
#   glapp   = skillnad som kan ha en ofarlig förklaring: källan har uppdaterats mellan timkörningen och kontrollen, eller
#             två källor avrundar olika. Bedöms under provdriften innan något av det får larma.
#   kallfel = en källa svarade inte när kontrollen frågade. Säger ingenting om våra filer.
# En anteckning har bara klass, kod och plats (dag, elområde, fältnamn, antal) – aldrig själva uppgifterna.
LAGE = "skarpt" if os.environ.get("KONTROLL_LAGE", "provdrift") == "skarpt" else "provdrift"
LARMA = {"hard"}
_anm = []


def anteckna(klass, kod, plats=""):
    _anm.append({"klass": klass, "kod": kod, "plats": str(plats)[:90]})


def domslut(anm, lage):
    """Anteckningarna in, domslut och avslutskod ut. Ren funktion: provas i helkontrollen (sim_kontroll.py)."""
    antal = {"hard": 0, "glapp": 0, "kallfel": 0}
    for a in anm:
        antal[a["klass"]] = antal.get(a["klass"], 0) + 1
    larm = [a for a in anm if a["klass"] in LARMA]
    utfall = "AVVIKELSE" if larm else ("LIKA MED ANMÄRKNING" if anm else "LIKA")
    kod = 1 if (larm and lage == "skarpt") else 0
    return {"lage": lage, "utfall": utfall, "antal": antal, "korningen_blir_rod": kod == 1, "anteckningar": anm[:80], "fler_anteckningar": max(0, len(anm) - 80)}, kod


def rensa(x):
    if isinstance(x, dict):
        return {k: (len(v) if k in ANTAL and isinstance(v, list) else rensa(v)) for k, v in x.items() if k not in RENSA}
    if isinstance(x, list):
        return [rensa(v) for v in x]
    return x


def ut(tagg, d):
    if not VISA_ALLT:
        if tagg in TYSTA:
            _tysta[tagg] = _tysta.get(tagg, 0) + 1
            return
        d = rensa(d)
        if tagg == "SLUT":
            d = dict(d, rader_som_inte_visas=_tysta)
    print("KO %s %s" % (tagg, json.dumps(d, ensure_ascii=False, default=str)), flush=True)


def las_js(fil):
    t = open(os.path.join(ROT, fil), encoding="utf-8").read()
    i = t.index("window.")
    return json.loads(t[t.index("{", i):t.rindex("}") + 1])


def http_json(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": "abbes-verktyg-for-el kontroll (engång)", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def epok(s):
    return int(datetime.fromisoformat(s).timestamp())


# ───────────────────────── 0. STATUSKONTROLLEN MOT DE PUBLICERADE FILERNA ─────────────────────────
def kontroll_statusregler():
    """Godkänner den skärpta kontrollen i status.py de filer som ligger publicerade just nu?"""
    import status
    r = {}
    for fil, f in (("umm.js", status.kontroll_umm), ("ei.js", status.kontroll_ei), ("pris.js", status.kontroll_pris),
                   ("utland.js", status.kontroll_utland)):
        try:
            r[fil] = f(las_js(fil)) or "godkänd"
        except FileNotFoundError:
            r[fil] = "saknas"
        except Exception as e:  # noqa: BLE001
            r[fil] = "KRASCH %s: %s" % (type(e).__name__, e)
    for fil, svar in r.items():
        if svar != "godkänd":
            anteckna("hard", "STATUSREGEL", fil)
    ut("STATUSREGLER", r)


# ───────────────────────── 1. SPOTPRIS ─────────────────────────
def kontroll_pris():
    import pris
    lagrat = las_js("pris.js")
    ut("PRIS-FIL", {"hamtat": lagrat.get("hamtat"), "dagar": {k: sorted(o for o in OMR if o in v) for k, v in lagrat["dagar"].items()}})
    idag = datetime.now(timezone.utc).astimezone(SE).date()
    farska = {}
    for dag in (idag - timedelta(days=1), idag, idag + timedelta(days=1)):
        for o in OMR:
            rad = {"dag": dag.isoformat(), "omr": o}
            try:
                poster = pris.hamta(dag, o)
            except Exception as e:  # noqa: BLE001
                rad["fel"] = "%s: %s" % (type(e).__name__, e)
                anteckna("kallfel", "PRIS-KALLA", "%s %s" % (dag.isoformat(), o))
                ut("PRIS", rad)
                continue
            if poster is None:
                rad["svar"] = "ej publicerat (404)"
                ut("PRIS", rad)
                continue
            try:
                poster = sorted(poster, key=lambda p: epok(p["time_start"]))
                ts = [epok(p["time_start"]) for p in poster]
                te = [epok(p["time_end"]) for p in poster]
                lokal0 = datetime.fromtimestamp(ts[0], SE)
            except (KeyError, IndexError, TypeError, ValueError, OverflowError, OSError):
                rad["skarp_kontroll"] = "UNDERKÄND"
                rad["fel"] = "saknad eller ogiltig tid i prissvaret"
                anteckna("hard", "PRIS-SKARP-KONTROLL", "%s %s" % (dag.isoformat(), o))
                ut("PRIS", rad)
                continue
            farska[(dag.isoformat(), o)] = poster
            sek = [p["SEK_per_kWh"] for p in poster]
            eur = [p["EUR_per_kWh"] for p in poster]
            exr = sorted({p.get("EXR") for p in poster})
            rad.update({
                "n": len(poster), "falt": sorted(poster[0].keys()),
                "forsta": poster[0]["time_start"], "sista_slut": poster[-1]["time_end"],
                "borjar_00_svensk_tid": lokal0.strftime("%Y-%m-%d %H:%M") == dag.isoformat() + " 00:00",
                "steg_sek": sorted({b - a for a, b in zip(ts, ts[1:])}),
                "langd_sek": sorted({b - a for a, b in zip(ts, te)}),
                "exr": exr,
                "max_avv_SEK_mot_EURxEXR": round(max(abs(s - e * exr[0]) for s, e in zip(sek, eur)), 6) if len(exr) == 1 and exr[0] else None,
                "medel_eur_mwh": round(sum(eur) / len(eur) * 1000, 2), "medel_ore": round(sum(sek) / len(sek) * 100, 2),
                "min_ore": round(min(sek) * 100, 2), "max_ore": round(max(sek) * 100, 2),
            })
            # Den skarpa kontrollen i pris.py (allt eller inget) körd mot källans riktiga svar.
            try:
                pris.tolka(poster, dag)
                rad["skarp_kontroll"] = "godkänd"
            except ValueError as e:
                # Feltexten från pris.py kan innehålla själva priset.
                rad["skarp_kontroll"] = "UNDERKÄND: %s" % e if VISA_ALLT else "UNDERKÄND"
                anteckna("hard", "PRIS-SKARP-KONTROLL", "%s %s" % (dag.isoformat(), o))
            L = lagrat["dagar"].get(dag.isoformat(), {}).get(o)
            if not L:
                rad["lagrat"] = "saknas i pris.js"
                # Källan har dygnet men filen har det inte: oftast morgondagens priser som kommit efter senaste timkörningen.
                # Dygn som är äldre än filen sparar (gårdagen kan ha rensats) räknas inte.
                if dag.isoformat() >= min(lagrat["dagar"] or [dag.isoformat()]):
                    anteckna("glapp", "PRIS-SAKNAS-I-FILEN", "%s %s" % (dag.isoformat(), o))
            else:
                j = {"n": L.get("n") == len(poster),
                     "eur_mwh": abs(L["eur_mwh"] - rad["medel_eur_mwh"]) < 0.006,
                     "ore_kwh": abs(L["ore_kwh"] - rad["medel_ore"]) < 0.006,
                     "min": abs(L["min_ore"] - rad["min_ore"]) < 0.006, "max": abs(L["max_ore"] - rad["max_ore"]) < 0.006,
                     "exr": lagrat["dagar"][dag.isoformat()].get("exr") == exr[0]}
                if "kvart" in L:
                    k = L["kvart"]
                    j["kvart_antal"] = len(k) == len(sek)
                    avv = [abs(a - round(b * 100, 2)) for a, b in zip(k, sek)]
                    j["kvart_max_avv_ore"] = round(max(avv), 4) if avv else None
                    j["kvart_antal_avvikande"] = sum(1 for x in avv if x > 0.0051)
                else:
                    j["kvart"] = "sparas inte för den dagen"
                rad["lagrat_stammer"] = j
                olika = [k for k in ("n", "eur_mwh", "ore_kwh", "min", "max", "exr", "kvart_antal") if j.get(k) is False] + (["kvart"] if j.get("kvart_antal_avvikande") else [])
                if olika:
                    anteckna("hard", "PRIS-SKILJER", "%s %s: %s" % (dag.isoformat(), o, ",".join(olika)))
                rad["lagrat_varden"] = {x: L.get(x) for x in ("eur_mwh", "ore_kwh", "min_ore", "max_ore", "n")}
                rad["lagrat_antal"] = L.get("n")
            ut("PRIS", rad)

    # Oberoende källa: Energy-Charts (ENTSO-E via Fraunhofer ISE). Bara skillnaden skrivs ut.
    for o in OMR:
        rad = {"omr": o}
        try:
            a = datetime.combine(idag, datetime.min.time(), SE)
            b = a + timedelta(days=2)
            d = http_json("https://api.energy-charts.info/price?bzn=%s&start=%s&end=%s" % (
                o, a.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), b.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")))
            tid, pr = d.get("unix_seconds") or [], d.get("price") or []
            ec = {t: p for t, p in zip(tid, pr) if p is not None}
            rad["ec_antal"] = len(ec)
            rad["ec_steg_sek"] = sorted({y - x for x, y in zip(tid, tid[1:])})[:3]
            rad["ec_enhet"] = d.get("unit")
            rad["ec_licens"] = str(d.get("license_info"))[:120]
            for dag in (idag, idag + timedelta(days=1)):
                poster = farska.get((dag.isoformat(), o))
                if not poster:
                    rad[dag.isoformat()] = "vår källa saknar dagen"
                    continue
                avv, saknas = [], 0
                for p in poster:
                    t = epok(p["time_start"])
                    if t in ec:
                        avv.append(abs(ec[t] - p["EUR_per_kWh"] * 1000))
                    else:
                        saknas += 1
                rad[dag.isoformat()] = {"jamforda_kvartar": len(avv), "saknas_hos_ec": saknas,
                                        "max_avv_eur_mwh": round(max(avv), 4) if avv else None,
                                        "antal_over_0.011": sum(1 for x in avv if x > 0.011)}
                if rad[dag.isoformat()]["antal_over_0.011"]:
                    anteckna("glapp", "PRIS-OBEROENDE-KALLA", "%s %s: %d kvartar" % (dag.isoformat(), o, rad[dag.isoformat()]["antal_over_0.011"]))
        except Exception as e:  # noqa: BLE001
            rad["fel"] = "%s: %s" % (type(e).__name__, str(e)[:150])
            anteckna("kallfel", "ENERGY-CHARTS", o)
        ut("PRIS-OBEROENDE", rad)

    # Växelkurs: två oberoende källor för EUR/SEK.
    for namn, url in (("ECB via frankfurter.dev", "https://api.frankfurter.dev/v1/latest?base=EUR&symbols=SEK"),
                      ("ECB via frankfurter.app", "https://api.frankfurter.app/latest?from=EUR&to=SEK"),
                      ("Riksbanken SEKEURPMI", "https://api.riksbank.se/swea/v1/Observations/Latest/SEKEURPMI")):
        try:
            ut("KURS", {"kalla": namn, "svar": http_json(url, 25)})
        except Exception as e:  # noqa: BLE001
            ut("KURS", {"kalla": namn, "fel": "%s: %s" % (type(e).__name__, str(e)[:120])})


# ───────────────────────── 2. NORD POOL UMM ─────────────────────────
def kontroll_umm():
    import umm
    umm.UT = os.path.join(ROT, "umm.js")
    gammal = las_js("umm.js")
    ra = []
    orig = umm.hamta

    def fanga(path, params=None, forsok=3):
        d = orig(path, params, forsok)
        if path == "/messages" and isinstance(d, dict):
            ra.extend(copy.deepcopy(d.get("items", [])))
        return d
    umm.hamta = fanga
    try:
        umm.main()
    except SystemExit as e:
        ut("UMM", {"skriptet_avslutade_med": e.code})
        if e.code not in (0, None):
            anteckna("kallfel", "UMM-SKRIPT", "avslutskod %s" % e.code)
    ny = las_js("umm.js")
    nu = datetime.now(timezone.utc)

    def nyckel(d):
        return {(x["id"], x.get("version"), x.get("anlaggning") or x.get("ledning") or "", json.dumps(x.get("perioder") or [x.get("start"), x.get("stopp")], sort_keys=True))
                for grupp in ("produktion", "overforing", "ovrigt") for x in d.get(grupp, [])}
    a, b = nyckel(gammal), nyckel(ny)
    if a != b:
        anteckna("glapp", "UMM-ANDRAT-SEDAN-FILEN", "%d bara i filen, %d bara nu" % (len(a - b), len(b - a)))
    ut("UMM", {"fil_hamtat": gammal.get("hamtat"), "nu_hamtat": ny.get("hamtat"), "ra_meddelanden": len(ra), "total_enligt_api": ny.get("total"),
               "poster_i_fil": len(a), "poster_nu": len(b), "bara_i_fil": len(a - b), "bara_nu": len(b - a),
               "nya_eller_andrade": sorted(x[2] for x in (b - a))[:12], "borta": sorted(x[2] for x in (a - b))[:12]})

    # Oberoende tolkning av rådatan: senaste version per meddelande, kärnkraft (fuelType 14) som pågår just nu.
    senaste = {}
    for m in ra:
        mid = m.get("messageId")
        if mid and (mid not in senaste or (m.get("version") or 0) > (senaste[mid].get("version") or 0)):
            senaste[mid] = m
    rakarn = []
    for m in senaste.values():
        if m.get("isOutdated") or m.get("cancellationReason"):
            continue
        for falt in ("generationUnits", "productionUnits"):
            for g in m.get(falt) or []:
                if g.get("fuelType") != 14 or g.get("areaEic") not in umm.OMRADEN:
                    continue
                for p in g.get("timePeriods") or []:
                    s, e = umm.iso(p.get("eventStart")), umm.iso(p.get("eventStop"))
                    if s and e and s <= nu < e:
                        rakarn.append({"enhet": g.get("name"), "omr": umm.OMRADEN[g["areaEic"]], "ej_tillg": p.get("unavailableCapacity"), "tillg": p.get("availableCapacity"),
                                       "inst": g.get("installedCapacity"), "start": p.get("eventStart"), "stopp": p.get("eventStop"),
                                       "version": m.get("version"), "publ": m.get("publicationDate"), "typ": m.get("unavailabilityType")})
    for r in sorted(rakarn, key=lambda x: x["enhet"] or ""):
        ut("UMM-RA-KARN", r)
    filkarn = []
    for x in ny.get("produktion", []):
        if x.get("bransle") != 14:
            continue
        for p in x["perioder"]:
            s, e = umm.iso(p["start"]), umm.iso(p["stopp"])
            if s <= nu < e:
                filkarn.append({"enhet": x.get("enhet"), "ej_tillg": p.get("ej_tillg"), "start": p["start"], "stopp": p["stopp"], "version": x.get("version")})
    if sorted((r["enhet"], r["ej_tillg"], r["start"], r["stopp"]) for r in rakarn) != sorted((r["enhet"], r["ej_tillg"], r["start"], r["stopp"]) for r in filkarn):
        anteckna("hard", "UMM-KARNKRAFT-TOLKAS-OLIKA", "%d ur rådata, %d i filen" % (len(rakarn), len(filkarn)))
    ut("UMM-JAMFOR-KARN", {"ra": sorted((r["enhet"], r["ej_tillg"], r["start"], r["stopp"]) for r in rakarn),
                           "fil": sorted((r["enhet"], r["ej_tillg"], r["start"], r["stopp"]) for r in filkarn),
                           "lika": sorted((r["enhet"], r["ej_tillg"], r["start"], r["stopp"]) for r in rakarn) == sorted((r["enhet"], r["ej_tillg"], r["start"], r["stopp"]) for r in filkarn)})
    # Överföring mellan svenska elområden som pågår just nu, ur rådatan.
    for m in senaste.values():
        if m.get("isOutdated") or m.get("cancellationReason"):
            continue
        for t in m.get("transmissionUnits") or []:
            par = (t.get("inAreaName"), t.get("outAreaName"))
            if not (str(par[0]).startswith("SE") and str(par[1]).startswith("SE")):
                continue
            for p in t.get("timePeriods") or []:
                s, e = umm.iso(p.get("eventStart")), umm.iso(p.get("eventStop"))
                if s and e and s <= nu < e:
                    ut("UMM-RA-LEDNING", {"fran": par[0], "till": par[1], "inst": t.get("installedCapacity"), "ej_tillg": p.get("unavailableCapacity"),
                                          "tillg": p.get("availableCapacity"), "start": p.get("eventStart"), "stopp": p.get("eventStop"), "utgivare": m.get("publisherName")})
    for x in ny.get("ovrigt", []):
        ut("UMM-FIL-OVRIGT", {"utgivare": x.get("utgivare"), "omraden": x.get("omraden"), "start": x.get("start"), "stopp": x.get("stopp"), "anm": (x.get("anm") or "")[:160]})


# ───────────────────────── 3. EI, NYHETER, STATUS ─────────────────────────
def kor_och_jamfor(fil, skript, strunta=("hamtat",)):
    gammal = las_js(fil)
    r = subprocess.run([sys.executable, os.path.join("skript", skript), fil], capture_output=True, text=True, timeout=600, cwd=ROT)
    ny = las_js(fil)
    g2, n2 = {k: v for k, v in gammal.items() if k not in strunta}, {k: v for k, v in ny.items() if k not in strunta}
    return gammal, ny, g2 == n2, r


def kontroll_ei():
    g, n, lika, r = kor_och_jamfor("ei.js", "ei.py")
    if r.returncode != 0:
        anteckna("kallfel", "EI-SKRIPT", "avslutskod %s" % r.returncode)
    elif not lika:
        anteckna("glapp", "EI-ANDRAT-SEDAN-FILEN", "vecka i filen %s, nu %s" % (g.get("vecka"), n.get("vecka")))
    ut("EI", {"exit": r.returncode, "fil_lika_med_ny_hamtning": lika, "vecka": n.get("vecka"), "publicerad": n.get("publicerad"), "spot": n.get("spot"),
              "magasin": n.get("magasin"), "url": n.get("url"), "stdout": r.stdout.strip()[-300:], "stderr": r.stderr.strip()[-300:]})
    if not lika:
        ut("EI-SKILLNAD", {"fil": {k: g.get(k) for k in ("vecka", "spot", "magasin")}, "ny": {k: n.get(k) for k in ("vecka", "spot", "magasin")}})


def kontroll_nyheter():
    g = las_js("nyheter.js")
    r = subprocess.run([sys.executable, os.path.join("skript", "nyheter.py")], capture_output=True, text=True, timeout=600, cwd=ROT)
    n = las_js("nyheter.js")
    if r.returncode != 0:
        anteckna("kallfel", "NYHETER-SKRIPT", "avslutskod %s" % r.returncode)
    gi, ni = {p["id"]: p for p in g["poster"]}, {p["id"]: p for p in n["poster"]}
    andrade = [i for i in gi if i in ni and any(gi[i].get(k) != ni[i].get(k) for k in ("rubrik", "lank", "tid", "kat", "poang"))]
    ut("NYHETER", {"exit": r.returncode, "fil_hamtat": g.get("hamtat"), "poster_fil": len(gi), "poster_nu": len(ni), "nya": [ni[i]["rubrik"][:70] for i in ni if i not in gi],
                   "borta": [gi[i]["rubrik"][:70] for i in gi if i not in ni], "andrade": [(gi[i]["rubrik"][:50], {k: (gi[i].get(k), ni[i].get(k)) for k in ("tid", "kat", "poang") if gi[i].get(k) != ni[i].get(k)}) for i in andrade],
                   "kallor": [(k["id"], k["ok"], k["antal"], k["fel"]) for k in n["kallor"]], "stdout": r.stdout.strip()[-200:], "stderr": r.stderr.strip()[-200:]})
    for p in n["poster"]:
        ut("NYHET", {"tid": p.get("tid"), "tidtyp": p.get("tidtyp"), "kalla": p.get("kalla"), "kat": p.get("kat"), "poang": p.get("poang"), "rubrik": p.get("rubrik"), "lank": p.get("lank")})


def kontroll_status():
    g = las_js("status.js")
    r = subprocess.run([sys.executable, os.path.join("skript", "status.py")], capture_output=True, text=True, timeout=300, cwd=ROT)
    n = las_js("status.js")
    if r.returncode != 0:
        anteckna("kallfel", "STATUS-SKRIPT", "avslutskod %s" % r.returncode)
    ut("STATUS", {"exit": r.returncode, "fil": g.get("karnkraft_faktisk"), "nu": n.get("karnkraft_faktisk"), "kallor_nu": {k: (v["ok"], v["fel"]) for k, v in n["kallor"].items()},
                  "korning_fil": g.get("korning"), "korning_nu": n.get("korning"), "stdout": r.stdout.strip()[-300:], "stderr": r.stderr.strip()[-200:]})
    try:
        idag = datetime.now(SE).date()
        d = http_json("https://api.energy-charts.info/public_power?country=se&start=%s&end=%s" % (idag - timedelta(days=1), idag))
        typer = [t.get("name") for t in d.get("production_types", [])]
        k = next(t for t in d["production_types"] if "uclear" in str(t.get("name")))
        par = [(t, v) for t, v in zip(d["unix_seconds"], k["data"]) if v is not None]
        ut("STATUS-RA", {"typer": typer, "karnkraft_senaste_mw": par[-1][1], "tid": datetime.fromtimestamp(par[-1][0], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "steg_sek": sorted({b - a for a, b in zip(d["unix_seconds"], d["unix_seconds"][1:])})[:3]})
    except Exception as e:  # noqa: BLE001
        ut("STATUS-RA", {"fel": "%s: %s" % (type(e).__name__, str(e)[:150])})


if __name__ == "__main__":
    ut("START", {"utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "svensk_tid": datetime.now(SE).strftime("%Y-%m-%d %H:%M")})
    for f in (kontroll_statusregler, kontroll_pris, kontroll_umm, kontroll_ei, kontroll_nyheter, kontroll_status):
        try:
            f()
        except Exception:  # noqa: BLE001
            ut("FEL", {"del": f.__name__, "sparning": traceback.format_exc()[-700:]})
            anteckna("hard", "KRASCH", f.__name__)
    dom, kod = domslut(_anm, LAGE)
    ut("DOMSLUT", dom)
    ut("SLUT", {})
    sys.exit(kod)
