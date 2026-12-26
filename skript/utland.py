#!/usr/bin/env python3
"""Hämtar dagens och morgondagens spotpris i grannländerna och skriver utland.js.

Källa: Energy-Charts.info (Fraunhofer ISE), /price – ingen nyckel. Körs av GitHub Actions
(.github/workflows/uppdatera.yml) efter prishämtningen, i ett eget steg som aldrig kan fälla körningen.
Facit: test/utland-6dec/FACIT.md i det privata förrådet.
Skriver window.UTLAND = { hamtat, kalla, ofria, zoner: { "DE-LU": { licens, dagar: { "ÅÅÅÅ-MM-DD": { eur_mwh, n } } }, … } }

Regler:
  * Bara zoner vars license_info börjar med "CC BY 4.0" och anger en rättighetshavare (text efter "from ") sparas.
    Allt annat kastas direkt och skrivs aldrig till någon fil (Abbe 6 dec: "Ta bara de som är 100% legalt att visa",
    facit V3-3). Licensen kontrolleras vid varje hämtning – blir en zon ofri försvinner den.
  * Pris = dygnsmedel av dygnets kvartar i svensk tid (00:00–24:00), EUR/MWh. Alla dygnets kvartar måste finnas
    (96, eller 92/100 vid omställning), annars ingen dag (V3-2). −0,00 skrivs som 0.0 (V3-6).
  * Bara i dag och i morgon sparas. Äldre dagar rensas.
  * Hämtar bara zoner som saknar ett dygn. För ofria zoner sparas bara zonkoden för nästa licenskontroll.
    Högst ett varv per körning, zonerna i fast ordning, minst 31 s mellan anropen (källans gräns: 2 per minut).
    Ligger källan nere (tre zoner i rad utan kontakt och ingen som svarat) avbryts varvet direkt.
    Vid 429 väntas max(Retry-After, pausen), högst tre försök per zon; tredje 429 eller Retry-After över 120 s avbryter varvet.
    Tidsgränsen för hela varvet (TIDSGRANS_S, 330 s) går före: skulle nästa anrop eller väntan passera den avbryts varvet,
    också före ett tredje 429-försök (timkörningen får aldrig tappa annan data). Saknas Retry-After eller är den inte
    ett heltal räknas den som 60 s (V3-4).
  * Svarar ingen zon (eller görs inga anrop) rörs filen inte alls. Annars skrivs den, med tomt "zoner" om alla var ofria.
  * En zon som inte gick att hämta behåller det den hade. Inga priser skrivs i loggen (den är publik).

Miljövariabler (för prov): UTLAND_BAS (bas-URL), UTLAND_NU (ISO-tid i stället för klockan),
UTLAND_PAUS (sekunder mellan anropen, förval 31). Läser och skriver utland.js i arbetsmappen.
Till status.py (V3-5): finns GITHUB_OUTPUT skrivs raden varv=ja när ett varv börjar och varv=nej när inget behövs.
"""
import http.client, json, math, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, time as klockslag, timedelta, timezone
from zoneinfo import ZoneInfo

UT = "utland.js"
KALLA = "Energy-Charts.info (Fraunhofer ISE)"
# Ordningen är tabellens ordning (facit U1): kabel till SE4, sedan kabel till SE3.
ZONER = ["DE-LU", "PL", "DK2", "LT", "DK1", "NO1", "FI"]
FRI = "CC BY 4.0"
KVART_S = 900
SE = ZoneInfo("Europe/Stockholm")
GRANS_MORGON = klockslag(12, 45)
# Rimlighetsgränser per kvart, samma som pris.py: −600 till +6 000 EUR/MWh. Fångar fel enhet hos källan (Abbe 20 dec).
EUR_MWH_MIN, EUR_MWH_MAX = -600.0, 6000.0
TIMEOUT_S = 30
MAX_VANTA_429 = 120     # längre Retry-After än så: varvet avbryts, nästa körning försöker igen
TIDSGRANS_S = 330       # hela varvet får ta högst så här lång tid – timkörningens övriga data får aldrig vänta för länge
MAX_RAKA_FEL = 3        # så många zoner i rad utan kontakt, och ingen som svarat: källan ligger nere och varvet avbryts
UA = "abbes-verktyg-for-el (GitHub Actions, grannlandspriser, hogst 1 varv/timme)"


class ForMangaAnrop(Exception):
    pass


def natfel(e):
    """Källan gick inte att nå eller svarade med serverfel (5xx). Ett svar med fel innehåll räknas inte."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    return isinstance(e, (OSError, http.client.HTTPException))


def ar_tal(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def svensk_midnatt(dag):
    return datetime.combine(dag, klockslag.min, SE)


def kvartar_i_dygn(dag):
    """96 vanliga dygn, 92 natten till sommartid, 100 natten till vintertid (svensk tid)."""
    # Via UTC: subtraktion i samma tidszon räknar väggklocka och skulle ge 96 också vid omställning.
    return int((svensk_midnatt(dag + timedelta(days=1)).astimezone(timezone.utc) - svensk_midnatt(dag).astimezone(timezone.utc)).total_seconds()) // KVART_S


def fri(licens):
    """CC BY 4.0 och en rättighetshavare efter "from " (V3-3)."""
    return isinstance(licens, str) and licens.startswith(FRI) and "from " in licens and licens.split("from ", 1)[1].strip() != ""


def giltig_dag(post, k):
    try:
        dag = datetime.strptime(k, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    return isinstance(post, dict) and ar_tal(post.get("eur_mwh")) and EUR_MWH_MIN <= post["eur_mwh"] <= EUR_MWH_MAX \
        and isinstance(post.get("n"), int) \
        and not isinstance(post.get("n"), bool) and post["n"] == kvartar_i_dygn(dag)


def las_gammal(dagar_kvar):
    """Förra körningens fil (okrypterad). Bara giltiga, fria zoner och dagar som ska vara kvar tas med."""
    if not os.path.exists(UT):
        return None, {}, set()
    try:
        with open(UT, encoding="utf-8") as f:
            t = f.read()
        d = json.loads(t[t.index("{", t.index("window.UTLAND")):t.rindex("}") + 1])
    except Exception as e:  # noqa: BLE001
        print(f"VARNING: {UT} går inte att läsa ({type(e).__name__}) – börjar från tomt.", file=sys.stderr)
        return None, {}, set()
    if not isinstance(d, dict):
        return None, {}, set()
    zoner = {}
    zd = d.get("zoner") if isinstance(d.get("zoner"), dict) else {}
    for z in ZONER:
        x = zd.get(z)
        if not isinstance(x, dict) or not fri(x.get("licens")):
            continue
        dagar = {k: {"eur_mwh": v["eur_mwh"], "n": v["n"]} for k, v in (x.get("dagar") or {}).items()
                 if k in dagar_kvar and giltig_dag(v, k)} if isinstance(x.get("dagar"), dict) else {}
        zoner[z] = {"licens": x["licens"], "dagar": dagar}
    hamtat = d.get("hamtat") if isinstance(d.get("hamtat"), str) else None
    ofria = d.get("ofria")
    # Den gamla filen från vår källa saknar licenslistan. Frånvaro av en zon
    # säger då inget om nätfel. Vänta på nästa ordinarie varv (B1–B3).
    if isinstance(ofria, list):
        return hamtat, zoner, {z for z in ZONER if z not in zoner and z in ofria}
    if not zoner or d.get("kalla") == KALLA:
        return hamtat, zoner, None
    # En ofullständig fil utan källangivelse ger inget underlag för att hoppa över saknade zoner.
    return hamtat, zoner, set()


def behover(zoner, hamtat, nu_se, ofria):
    """En saknad zon kan ha fallit på nätfel. Försök igen även när övriga zoner är klara."""
    idag = nu_se.date()
    efter = nu_se.time() >= GRANS_MORGON
    krav = {idag.isoformat()}
    if efter:
        krav.add((idag + timedelta(days=1)).isoformat())
    saknar = {z for z, x in zoner.items() if krav.difference(x["dagar"])}
    # Ofria zoner provas bara när det gamla villkoret B1–B3 skulle ha startat ett varv,
    # högst en gång per tidsfönster (från midnatt respektive 12:45).
    grans = datetime.combine(idag, GRANS_MORGON, SE) if efter else svensk_midnatt(idag)
    try:
        h = datetime.fromisoformat(hamtat.replace("Z", "+00:00"))
        nytt_fonster = h.tzinfo is None or h < grans
    except (AttributeError, ValueError):
        nytt_fonster = True
    ordinarie_varv = bool(saknar) or (not zoner and nytt_fonster)
    if ofria is None and not ordinarie_varv:
        return []
    prova_licens = nytt_fonster and ordinarie_varv
    ofria = ofria or set()
    return [z for z in ZONER if z in saknar or (z not in zoner and (z not in ofria or prova_licens))]


def hamta(bas, zon, start, slut):
    url = "%s/price?bzn=%s&start=%s&end=%s" % (bas.rstrip("/"), urllib.parse.quote(zon),
                                               urllib.parse.quote(start.isoformat(timespec="minutes"), safe=""),
                                               urllib.parse.quote(slut.isoformat(timespec="minutes"), safe=""))
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            ra = (e.headers.get("Retry-After") or "").strip() if e.headers else ""
            raise ForMangaAnrop(int(ra) if ra.isdigit() else 60)
        raise


def tolka(svar, dagar):
    """Returnerar (licens, {dag: {eur_mwh, n}}) med bara hela dygn. Kastar ValueError vid fel form. Ofri licens: (licens, None)."""
    if not isinstance(svar, dict):
        raise ValueError("svaret är inte ett objekt")
    licens = svar.get("license_info")
    licens = licens if isinstance(licens, str) else ""
    if not licens and not (isinstance(svar.get("price"), list) and svar["price"]):
        raise ValueError("svaret saknar både licens och priser")      # t.ex. {}: källan har inte svarat på frågan
    if not fri(licens):
        return licens, None
    if str(svar.get("unit", "")).replace(" ", "").lower() != "eur/mwh":
        raise ValueError("oväntad enhet")
    tider, priser = svar.get("unix_seconds"), svar.get("price")
    if not isinstance(tider, list) or not isinstance(priser, list) or len(tider) != len(priser):
        raise ValueError("unix_seconds och price saknas eller är olika långa")
    ut = {}
    for dag in dagar:
        a = int(svensk_midnatt(dag).timestamp())
        b = int(svensk_midnatt(dag + timedelta(days=1)).timestamp())
        kvart = {}
        for ts, p in zip(tider, priser):
            if not ar_tal(ts) or not ar_tal(p) or int(ts) != ts:
                continue
            ts = int(ts)
            if a <= ts < b and (ts - a) % KVART_S == 0:
                # Allt eller inget: en orimlig kvart i dygnet underkänner zonen, som då behåller det den hade (V2-4).
                # Kontrolleras före kvart[ts] = p, så att en dubblett av samma kvart inte kan dölja ett orimligt värde.
                # Priset skrivs inte i meddelandet – loggen är publik.
                if not (EUR_MWH_MIN <= p <= EUR_MWH_MAX):
                    raise ValueError(f"orimligt pris {dag.isoformat()} (utanför {EUR_MWH_MIN:g} till {EUR_MWH_MAX:g} EUR/MWh)")
                kvart[ts] = p
        if len(kvart) == kvartar_i_dygn(dag):
            # + 0.0 gör −0.0 till 0.0 (V3-6)
            ut[dag.isoformat()] = {"eur_mwh": round(sum(kvart.values()) / len(kvart), 2) + 0.0, "n": len(kvart)}
    return licens, ut


def main():
    bas = os.environ.get("UTLAND_BAS") or "https://api.energy-charts.info"
    paus = float(os.environ.get("UTLAND_PAUS") or 31)
    nu_txt = os.environ.get("UTLAND_NU")
    nu = datetime.fromisoformat(nu_txt.replace("Z", "+00:00")) if nu_txt else datetime.now(timezone.utc)
    if nu.tzinfo is None:
        nu = nu.replace(tzinfo=timezone.utc)
    nu_se = nu.astimezone(SE)
    idag = nu_se.date()
    imorgon = idag + timedelta(days=1)
    kvar = {idag.isoformat(), imorgon.isoformat()}

    gammal_hamtat, gamla, ofria = las_gammal(kvar)
    zoner = {z: {"licens": v["licens"], "dagar": dict(v["dagar"])} for z, v in gamla.items()}
    behov = behover(zoner, gammal_hamtat, nu_se, ofria)
    if ofria is None:
        ofria = set()

    hamtat, fel, svarade = gammal_hamtat, [], 0
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("varv=%s\n" % ("ja" if behov else "nej"))
    if not behov:
        print("Dagens%s priser finns redan – ingen hämtning." % (" och morgondagens" if nu_se.time() >= GRANS_MORGON else ""))
    else:
        start, slut = svensk_midnatt(idag), svensk_midnatt(idag + timedelta(days=2))
        t0, senast = time.monotonic(), None
        avbrutet, raka_fel = False, 0
        for z in behov:
            if avbrutet:
                fel.append(z)
                continue
            vanta, forsok, svar = paus, 0, None
            while True:
                if senast is not None:
                    kvarvarande = vanta - (time.monotonic() - senast)
                    if time.monotonic() - t0 + max(0, kvarvarande) > TIDSGRANS_S:
                        print(f"VARNING: tidsgränsen ({TIDSGRANS_S} s) nådd – resten av zonerna hämtas nästa körning.", file=sys.stderr)
                        avbrutet = True
                        break
                    if kvarvarande > 0:
                        time.sleep(kvarvarande)
                try:
                    svar = hamta(bas, z, start, slut)
                    senast, raka_fel = time.monotonic(), 0
                    break
                except ForMangaAnrop as e:
                    senast = time.monotonic()
                    forsok += 1
                    if forsok >= 3 or e.args[0] > MAX_VANTA_429:
                        print(f"VARNING: {z}: för många anrop (429, Retry-After {e.args[0]} s) – varvet avbryts.", file=sys.stderr)
                        avbrutet = True
                        break
                    print(f"{z}: för många anrop (429) – väntar {max(e.args[0], paus):g} s enligt Retry-After.")
                    vanta = max(e.args[0], paus)
                except Exception as e:  # noqa: BLE001
                    senast = time.monotonic()
                    print(f"VARNING: {z} gick inte att hämta ({type(e).__name__}: {str(e)[:80]})", file=sys.stderr)
                    raka_fel = raka_fel + 1 if natfel(e) else 0
                    if raka_fel >= MAX_RAKA_FEL and not svarade:
                        print(f"VARNING: {raka_fel} zoner i rad utan kontakt – källan verkar ligga nere, resten provas nästa körning.", file=sys.stderr)
                        avbrutet = True
                    break
            if svar is None:
                fel.append(z)
                continue
            try:
                licens, dagar = tolka(svar, (idag, imorgon))
            except ValueError as e:
                print(f"VARNING: {z} underkänt: {e}", file=sys.stderr)
                fel.append(z)
                continue
            svarade += 1
            if dagar is None:
                zoner.pop(z, None)
                ofria.add(z)
                print(f"{z}: licensen är inte CC BY 4.0 med angiven rättighetshavare – zonen sparas inte och visas inte.")
                continue
            ofria.discard(z)
            gamla_dagar = zoner.get(z, {}).get("dagar", {})
            ny = {k: dagar.get(k) or gamla_dagar.get(k) for k in sorted(kvar) if dagar.get(k) or gamla_dagar.get(k)}
            if ny:
                zoner[z] = {"licens": licens, "dagar": ny}
            else:
                zoner.pop(z, None)
            print(f"{z}: fri licens · i dag {dagar[idag.isoformat()]['n'] if idag.isoformat() in dagar else 'saknas'}"
                  f" · i morgon {dagar[imorgon.isoformat()]['n'] if imorgon.isoformat() in dagar else 'saknas'} kvartar")
        if svarade:
            hamtat = nu.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    ordnade = {z: zoner[z] for z in ZONER if z in zoner and zoner[z]["dagar"]}
    if not svarade:
        # V2-2: utan svar (inga anrop, eller alla föll) rörs filen inte alls – ingen rensning, ingen omskrivning.
        print("Ingen zon har svarat – filen lämnas orörd.")
    else:
        # Även [] skiljer ett nytt varv med t.ex. nätfel från det gamla filformatet.
        data = {"hamtat": hamtat, "kalla": KALLA, "zoner": ordnade, "ofria": sorted(ofria)}
        text = ("/* Skrivs automatiskt av skript/utland.py – ändra inte för hand. */\nwindow.UTLAND = "
                + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n")
        try:
            fore = open(UT, encoding="utf-8").read()
        except OSError:
            fore = None
        if text == fore:
            print("Oförändrat – skriver inte.")
        else:
            with open(UT, "w", encoding="utf-8") as f:
                f.write(text)
            print("Skrev utland.js:", ", ".join(f"{z} ({len(v['dagar'])} d)" for z, v in ordnade.items()) or "inga fria zoner")
    if fel:
        print("FEL: hämtningen misslyckades för " + ", ".join(fel) + " – det som fanns ligger kvar.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
