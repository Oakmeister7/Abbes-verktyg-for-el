#!/usr/bin/env python3
"""Hämtar dagens och morgondagens spotpris (SE1–SE4) och skriver pris.js.

Källa: elprisetjustnu.se (data från ENTSO-E, priser utan moms, skatter och påslag).
Körs av GitHub Actions (.github/workflows/uppdatera.yml). Morgondagens priser kommer
tidigast kl. 13 – saknas de hoppas de över utan fel.
Skriver window.PRIS = { hamtat, kalla, dagar: { "ÅÅÅÅ-MM-DD": { exr, SE1: {eur_mwh, ore_kwh, min_ore, max_ore, n, kvart}, … } } }

Regler (allt eller inget – hellre ingen siffra än en fel):
  * Ett dygn sparas bara om ALLA fyra elområden har ett komplett och rimligt svar.
  * Komplett = exakt så många kvartar som dygnet har i svensk tid (96, eller 92/100 vid
    sommartid/vintertid), första kvarten börjar vid svensk midnatt, sedan 15 minuter mellan varje.
  * Idag och imorgon hämtas om vid varje körning. Har källan ändrat ett pris skrivs det nya.
  * Går dagens hämtning inte igenom ligger ett tidigare sparat, giltigt dygn kvar och körningen
    markeras som misslyckad (syns i status.js och på sidan).
"""
import copy, json, math, os, sys, time, urllib.error, urllib.request
from datetime import datetime, time as klockslag, timedelta, timezone
from zoneinfo import ZoneInfo

UT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pris.js")
OMRADEN = ["SE1", "SE2", "SE3", "SE4"]
BEHALL_DAGAR = 8
URL = "https://www.elprisetjustnu.se/api/v1/prices/{y}/{md}_{o}.json"
SE = ZoneInfo("Europe/Stockholm")
KVART = timedelta(minutes=15)
# Rimlighetsgränser: −600 till +6 000 EUR/MWh per kvart. De är satta med god marginal åt båda håll och
# finns för att fånga fel enhet hos källan (t.ex. en faktor 10 eller 1 000), inte för att bedöma marknaden.
EUR_KWH_MIN, EUR_KWH_MAX = -0.6, 6.0
EXR_MIN, EXR_MAX = 5.0, 20.0


def hamta(dag, omrade):
    """Returnerar svaret från källan, eller None om filen inte finns än (404)."""
    if os.environ.get("SIMULERA_FEL") == "pris":
        raise RuntimeError("simulerat fel")
    # Källans mellanlager sparar svaren i sju dygn. Tillägget ger alltid ett färskt svar, så att rättade priser kommer med.
    url = URL.format(y=dag.strftime("%Y"), md=dag.strftime("%m-%d"), o=omrade) + "?t=%d" % time.time()
    req = urllib.request.Request(url, headers={"User-Agent": "abbes-verktyg-for-el (GitHub Actions, varje timme + omforsok kl 13)"})
    for forsok in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if forsok == 2:
                raise
        except Exception:
            if forsok == 2:
                raise
        time.sleep(3)


def ar_tal(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def dygnets_start(dag):
    """Svensk midnatt för datumet, som UTC-tid."""
    return datetime.combine(dag, klockslag.min, SE).astimezone(timezone.utc)


def kvartar_i_dygn(dag):
    """96 vanliga dagar, 92 natten till sommartid, 100 natten till vintertid."""
    return int((dygnets_start(dag + timedelta(days=1)) - dygnets_start(dag)) / KVART)


def tolka(poster, dag):
    """Kontrollerar källans svar för ett elområde och ett dygn. Returnerar (sammanfattning, växelkurs).
    Kastar ValueError med orsaken om något inte stämmer – då sparas ingenting för dygnet."""
    if not isinstance(poster, list):
        raise ValueError("svaret är inte en lista")
    vantat = kvartar_i_dygn(dag)
    if len(poster) != vantat:
        raise ValueError(f"{len(poster)} poster, väntat {vantat}")
    rader = []
    for p in poster:
        if not isinstance(p, dict):
            raise ValueError("en post är inte ett objekt")
        eur, sek, exr = p.get("EUR_per_kWh"), p.get("SEK_per_kWh"), p.get("EXR")
        if not (ar_tal(eur) and ar_tal(sek)):
            raise ValueError("pris saknas eller är inte ett tal")
        if not ar_tal(exr):
            raise ValueError("växelkurs saknas")
        try:
            t = datetime.fromisoformat(str(p.get("time_start")))
        except ValueError:
            raise ValueError("tidsstämpel saknas eller går inte att tolka")
        if t.tzinfo is None:
            raise ValueError("tidsstämpel utan tidszon")
        rader.append((t.astimezone(timezone.utc), eur, sek, exr))
    rader.sort(key=lambda r: r[0])
    start = dygnets_start(dag)
    for i, r in enumerate(rader):
        if r[0] != start + i * KVART:
            raise ValueError(f"kvart {i} börjar {r[0].isoformat()}, väntat {(start + i * KVART).isoformat()} (fel dag, lucka eller dubblett)")
    kurser = [r[3] for r in rader]
    if not (EXR_MIN <= min(kurser) and max(kurser) <= EXR_MAX) or max(kurser) - min(kurser) > 0.5:
        raise ValueError(f"orimlig växelkurs ({min(kurser)}–{max(kurser)})")
    for _, eur, sek, exr in rader:
        if not (EUR_KWH_MIN <= eur <= EUR_KWH_MAX):
            raise ValueError(f"orimligt pris {round(eur * 1000, 2)} EUR/MWh")
        # Kronpriset ska vara europriset gånger källans växelkurs (marginal för avrundning).
        if abs(sek - eur * exr) > 0.002 + 0.005 * abs(sek):
            raise ValueError(f"kronpriset {sek} stämmer inte med {eur} EUR × kurs {exr}")
    eur = [r[1] for r in rader]
    sek = [r[2] for r in rader]
    return {
        "eur_mwh": round(sum(eur) / len(eur) * 1000, 2),   # oviktat medel av dygnets kvartar
        "ore_kwh": round(sum(sek) / len(sek) * 100, 2),
        "min_ore": round(min(sek) * 100, 2),
        "max_ore": round(max(sek) * 100, 2),
        "n": len(sek),
        # Kvartspriserna i tidsordning från svensk midnatt, öre/kWh utan moms. Används av fliken Spotpriser.
        "kvart": [round(x * 100, 2) for x in sek],
    }, kurser[0]


def lagrad_giltig(post, dag):
    """Är ett redan sparat dygn (idag/imorgon) komplett? Annars kastas det och hämtas om."""
    if not isinstance(post, dict) or not ar_tal(post.get("exr")):
        return False
    vantat = kvartar_i_dygn(dag)
    for o in OMRADEN:
        x = post.get(o)
        if not isinstance(x, dict):
            return False
        k = x.get("kvart")
        if not isinstance(k, list) or len(k) != vantat or x.get("n") != vantat or not all(ar_tal(v) for v in k):
            return False
        if not all(ar_tal(x.get(f)) for f in ("eur_mwh", "ore_kwh", "min_ore", "max_ore")):
            return False
    return True


def main():
    nu = datetime.now(timezone.utc)
    idag = nu.astimezone(SE).date()
    gammal = {}
    if os.path.exists(UT):
        try:
            t = open(UT, encoding="utf-8").read()
            gammal = json.loads(t[t.index("{"):t.rindex("}") + 1]).get("dagar", {})
            if not isinstance(gammal, dict):
                gammal = {}
        except Exception:  # noqa: BLE001
            gammal = {}
    grans = (idag - timedelta(days=BEHALL_DAGAR)).isoformat()
    # Djup kopia: ändringar nedan (t.ex. att gamla kvartskurvor tas bort) får inte ändra "gammal", som vi jämför mot sist.
    dagar = copy.deepcopy({k: v for k, v in gammal.items() if isinstance(k, str) and k >= grans and isinstance(v, dict)})
    fel = 0
    for dag in (idag, idag + timedelta(days=1)):
        nyckel = dag.isoformat()
        # Ett sparat dygn som inte är komplett får inte ligga kvar och se färskt ut.
        if nyckel in dagar and not lagrad_giltig(dagar[nyckel], dag):
            print(f"VARNING: sparat dygn {nyckel} är ofullständigt – tas bort och hämtas om.", file=sys.stderr)
            del dagar[nyckel]
        nytt, saknas, trasigt = {}, [], []
        for o in OMRADEN:
            try:
                svar = hamta(dag, o)
            except Exception as e:  # noqa: BLE001
                print(f"VARNING: {nyckel} {o} gick inte att hämta ({e})", file=sys.stderr)
                trasigt.append(o)
                continue
            if svar is None:
                print(f"{nyckel} {o}: inte publicerat än.")
                saknas.append(o)
                continue
            try:
                nytt[o] = tolka(svar, dag)
            except ValueError as e:
                print(f"VARNING: {nyckel} {o} underkänt: {e}", file=sys.stderr)
                trasigt.append(o)
        if len(nytt) == len(OMRADEN):
            kurser = [nytt[o][1] for o in OMRADEN]
            if max(kurser) - min(kurser) > 0.01:
                print(f"VARNING: {nyckel}: elområdena har olika växelkurs ({kurser}) – sparar inte.", file=sys.stderr)
                fel += 1
                continue
            post = {"exr": kurser[0], **{o: nytt[o][0] for o in OMRADEN}}
            if nyckel in dagar and dagar[nyckel] != post:
                storst = max((abs(a - b) for o in OMRADEN for a, b in zip(post[o]["kvart"], dagar[nyckel][o]["kvart"])), default=0)
                print(f"ÄNDRAT hos källan: {nyckel} (största skillnad {storst:.2f} öre/kWh) – skriver de nya priserna.")
            dagar[nyckel] = post
        elif trasigt:
            # Något elområde gick inte att hämta eller underkändes: spara inget nytt för dygnet.
            print(f"VARNING: {nyckel}: {', '.join(trasigt)} saknas eller underkändes – dygnet uppdateras inte.", file=sys.stderr)
            fel += 1
        elif nytt:
            # Källan har bara publicerat en del av elområdena (publicering pågår). Vänta tills alla finns.
            print(f"{nyckel}: bara {', '.join(sorted(nytt))} publicerat – väntar tills alla fyra finns.")
    # Kurvan sparas bara för igår, idag och imorgon – äldre dagar behåller sina dygnsvärden.
    kvar = (idag - timedelta(days=1)).isoformat()
    for k, v in dagar.items():
        if k < kvar:
            for o in OMRADEN:
                if isinstance(v.get(o), dict):
                    v[o].pop("kvart", None)
    if dagar == gammal:
        print("Oförändrat – skriver inte.")
    else:
        data = {"hamtat": nu.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "kalla": "elprisetjustnu.se (data från ENTSO-E). Priser utan moms, skatter och påslag.",
                "dagar": dict(sorted(dagar.items()))}
        with open(UT, "w", encoding="utf-8") as f:
            f.write("/* Skrivs automatiskt av skript/pris.py – ändra inte för hand. */\nwindow.PRIS = "
                    + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n")
        print("Skrev pris.js:", ", ".join(f"{k} ({len([o for o in OMRADEN if o in v])}/4)" for k, v in sorted(dagar.items())))
    if idag.isoformat() not in dagar or fel:
        print("FEL: dagens priser saknas eller hämtning misslyckades.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
