#!/usr/bin/env python3
"""Hämtar Nord Pool UMM för SE1–SE4 + SE3A och skriver umm.js.

Körs av GitHub Actions (.github/workflows/uppdatera.yml). Bara standardbibliotek.
Talen kopieras rakt ur Nord Pools fält. Inga egna beräkningar här,
utom filtrering på tidsfönster och borttag av dubbletter.
"""
import json, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

API = "https://ummapi.nordpoolgroup.com"
OMRADEN = {
    "10Y1001A1001A44P": "SE1",
    "10Y1001A1001A45N": "SE2",
    "10Y1001A1001A46L": "SE3",
    "10Y1001A1001A47J": "SE4",
    "46Y000000000007M": "SE3A",
    "10Y1001C--00148Q": "SE3LS",  # OSÄKERT namn: finns i Nord Pools egen filterlänk, ej i ENTSO-E:s lista
}
FONSTER_DAGAR = 14
SIDA = 1000
UT = sys.argv[1] if len(sys.argv) > 1 else "umm.js"
# Måste vara lägre än sidans GAMMAL_TIMMAR (3 h), annars visas "gammal data" fast körningen gick.
NY_SKRIVNING_TIMMAR = 2
MAX_SKIP = 200000
# Nord Pools arkiv för de svenska elområdena har tiotusentals meddelanden (28 235 st 2026-11-28).
# Ett svar med nästan inga meddelanden är ett fel hos källan, inte ett lugnt elsystem.
MIN_TOTAL = 1000
MIN_ANDEL_AV_FORRA = 0.5
# Tillåt äldre format, men om mer än hälften av alla mottagna poster är okända misstänker vi ett formatbyte.
MIN_ANDEL_IGENKANDA = 0.5
# Enstaka avbrott kan sakna MW-tal hos källan. De tas inte med (går inte att räkna på) men stoppar inte resten.
# Saknar många perioder MW-tal har Nord Pool troligen bytt format – då skrivs ingenting.
MAX_UTAN_EFFEKT = 3
MAX_ANDEL_UTAN_EFFEKT = 0.2
MAX_LANGD_DAGAR_TYP5 = 365
# eventStatus hos Nord Pool: 1 = gäller, 3 = inställt (manualen 2024-11-19 känner bara "Active" och "Cancelled").
STATUS_GALLER, STATUS_INSTALLT = 1, 3
# Så många meddelanden får fattas jämfört med källans "total" (arkivet kan ändras medan sidorna hämtas).
MAX_FATTAS = 10
# Kanariefågel: hela arkivet ska innehålla reaktorerna och snitten söderut. Saknas någon har källan bytt namn, kod eller form,
# och sidan skulle säga att allt går. Lägst 2026-12-26: 118 per reaktor och 396 per snitt.
KANARIE_REAKTORER, KANARIE_REAKTOR_MIN = ("F1", "F2", "F3", "R3", "R4", "O3"), 30
KANARIE_SNITT, KANARIE_SNITT_MIN = (("SE1", "SE2"), ("SE2", "SE3"), ("SE3", "SE4")), 100


def hamta(path, params=None, forsok=3):
    if os.environ.get("SIMULERA_FEL") == "umm":
        raise RuntimeError("simulerat fel")
    url = API + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    for i in range(forsok):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "abbes-verktyg-umm/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            if i == forsok - 1:
                raise
            print(f"Försök {i+1} misslyckades ({e}), väntar…", file=sys.stderr)
            time.sleep(5 * (i + 1))


def uppslag(path):
    try:
        d = hamta(path)
        out = {}
        for x in d if isinstance(d, list) else d.get("items", []):
            k = x.get("value", x.get("id"))
            v = x.get("text", x.get("name"))
            if k is not None:
                out[str(k)] = v
        return out
    except Exception as e:  # noqa: BLE001
        print(f"Uppslag {path} misslyckades: {e}", file=sys.stderr)
        return {}


def enheter(v):
    if not v:
        return []
    if isinstance(v, str):
        return [v]
    return [u.get("name") if isinstance(u, dict) else str(u) for u in v if u]


def iso(s):
    """Tolkar ISO-tid. Utan tidszon = UTC (så skickar Nord Pool). Med +hh:mm/Z räknas om till UTC."""
    if not s:
        return None
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    zon = ""
    for i in range(len(s) - 1, 9, -1):
        if s[i] in "+-" and ":" in s[i:]:
            s, zon = s[:i], s[i:]
            break
    if "." in s:
        a, b = s.split(".", 1)
        s = a + "." + b[:6]
    d = datetime.fromisoformat(s + zon)
    return d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)


def kant_format(m):
    """Känn igen fälten som behövs för att hitta avbrott, även i gamla meddelanden."""
    if m.get("messageType") == 5:
        return isinstance(m.get("areas"), list) and bool(m["areas"]) and "eventStart" in m
    for k in ("generationUnits", "productionUnits", "transmissionUnits"):
        if not isinstance(m.get(k), list):
            continue
        for enhet in m[k]:
            if not isinstance(enhet, dict) or not any(enhet.get(f) for f in ("areaEic", "inAreaEic", "outAreaEic")):
                continue
            tider = enhet.get("timePeriods")
            if isinstance(tider, list) and any(isinstance(p, dict) and "eventStart" in p and "eventStop" in p for p in tider):
                return True
    return False


def installt(m):
    """Meddelandet gäller inte: ersatt eller inställt. Nord Pool fyller inte alltid i orsaken till att det ställts in."""
    return bool(m.get("isOutdated") or m.get("cancellationReason") or m.get("eventStatus") in (STATUS_INSTALLT, str(STATUS_INSTALLT)))


def reaktor(namn):
    r = re.search(r"(forsmark|ringhals|oskarshamn)\D*(\d)", "" if namn is None else str(namn), re.I)
    return r.group(1)[0].upper() + r.group(2) if r else None


def kanarie(meddelanden):
    """Vilka reaktorer och snitt som saknas (eller nästan saknas) i hela arkivet. Tom lista = allt finns."""
    def hel(enhet):
        return any(isinstance(p, dict) and p.get("eventStart") and p.get("eventStop")
                   and isinstance(p.get("unavailableCapacity"), (int, float)) and not isinstance(p["unavailableCapacity"], bool)
                   for p in enhet.get("timePeriods") or [])
    antal = {}
    for m in meddelanden:
        if installt(m):
            continue
        traff = set()
        for falt in ("generationUnits", "productionUnits"):
            for g in m.get(falt) or []:
                if str(g.get("fuelType")) == "14" and g.get("areaEic") in OMRADEN and hel(g):
                    traff.add(reaktor(g.get("productionUnitName")) or reaktor(g.get("name")))
        for g in m.get("transmissionUnits") or []:
            # Sidan läser namnen. De räknas bara om de stämmer med områdeskoderna, så att en omkastad riktning upptäcks.
            namn = (g.get("inAreaName"), g.get("outAreaName"))
            if hel(g) and namn == (OMRADEN.get(g.get("inAreaEic")), OMRADEN.get(g.get("outAreaEic"))):
                traff.add(namn)
        for x in traff:
            antal[x] = antal.get(x, 0) + 1
    return ["%s (%d)" % (r, antal.get(r, 0)) for r in KANARIE_REAKTORER if antal.get(r, 0) < KANARIE_REAKTOR_MIN] \
        + ["%s→%s (%d)" % (*s, antal.get(s, 0)) for s in KANARIE_SNITT if antal.get(s, 0) < KANARIE_SNITT_MIN]


def main():
    nu = datetime.now(timezone.utc)
    slut = nu + timedelta(days=FONSTER_DAGAR)

    gammal = None
    if os.path.exists(UT):
        try:
            txt = open(UT, encoding="utf-8").read()
            gammal = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
            if not isinstance(gammal, dict):
                gammal = None
        except Exception:  # noqa: BLE001
            gammal = None
    forra_total = gammal.get("total") if gammal else None

    alla, skip, total = {}, 0, None
    igenkanda = 0

    def lagg_till(items):
        """Senaste versionen av varje meddelande. Returnerar hur många poster som har känt format."""
        kanda = 0
        for m in items:
            mid = m.get("messageId") if isinstance(m, dict) else None
            if not ((isinstance(mid, str) and mid.strip()) or (type(mid) is int and mid > 0)):
                continue
            if kant_format(m):
                kanda += 1
            if mid not in alla or (m.get("version") or 0) > (alla[mid].get("version") or 0):
                alla[mid] = m
        return kanda
    while True:
        d = hamta("/messages", {"Areas": list(OMRADEN), "Limit": SIDA, "Skip": skip})
        if not isinstance(d, dict) or not isinstance(d.get("items"), list):
            print("FEL: oväntat svar från Nord Pool (inget fält 'items') – skriver inte.", file=sys.stderr)
            sys.exit(1)
        items = d["items"]
        total = d.get("total", total)
        igenkanda += lagg_till(items)
        skip += len(items)
        if not items or skip >= (total or 0) or skip > MAX_SKIP:
            break
    # Nyast ligger först. Ett meddelande som kommit eller uppdaterats under hämtningen hamnar på första sidan: läs den en gång till.
    # Den räknas inte i "hamtade". Går den inte att läsa är resten ändå komplett.
    try:
        lagg_till(hamta("/messages", {"Areas": list(OMRADEN), "Limit": SIDA, "Skip": 0}, forsok=1)["items"])
    except Exception as e:  # noqa: BLE001
        print(f"VARNING: första sidan gick inte att läsa en gång till ({type(e).__name__}).", file=sys.stderr)
    print(f"Hämtade {skip} av total {total}, unika meddelanden {len(alla)}")
    if not isinstance(total, int) or isinstance(total, bool) or skip < total:
        # Ofullständig hämtning: skriv inte över umm.js med halv data. Workflow markeras som misslyckad.
        print(f"FEL: bara {skip} av {total} hämtade – skriver inte.", file=sys.stderr)
        sys.exit(1)
    if total < MIN_TOTAL or (isinstance(forra_total, int) and total < forra_total * MIN_ANDEL_AV_FORRA):
        # Tomt eller kraftigt krympt svar: sidan skulle visa "lugnt i kraftsystemet" på felaktig grund.
        print(f"FEL: Nord Pool svarade med bara {total} meddelanden (förra gången {forra_total}) – skriver inte.", file=sys.stderr)
        sys.exit(1)

    # Kontrollera före tidsfiltret – det kan vara helt lugnt just de närmaste två veckorna.
    if igenkanda < skip * MIN_ANDEL_IGENKANDA:
        print(f"FEL: bara {igenkanda} av {skip} meddelanden har användbart messageId och känt format – skriver inte.", file=sys.stderr)
        sys.exit(1)

    # Samma sida skickad flera gånger räknas som hämtad men ger färre unika meddelanden. Poster utan användbart id räknas som fattade.
    fattas = total - len(alla)
    if fattas > MAX_FATTAS:
        print(f"FEL: {fattas} av {total} meddelanden fattas (upprepade eller utan id) – skriver inte.", file=sys.stderr)
        sys.exit(1)
    if fattas > 0:
        print(f"VARNING: {fattas} av {total} meddelanden fattas – arkivet kan ha ändrats under hämtningen.", file=sys.stderr)
    saknas = kanarie(alla.values())
    if saknas:
        print(f"FEL: för få meddelanden om {', '.join(saknas)} – Nord Pool kan ha bytt namn eller format. Skriver inte.", file=sys.stderr)
        sys.exit(1)
    okand_status = sum(1 for m in alla.values() if m.get("eventStatus") not in (None, STATUS_GALLER, STATUS_INSTALLT))
    if okand_status:
        print(f"VARNING: {okand_status} meddelanden har en okänd eventStatus – de räknas som gällande.", file=sys.stderr)

    utan_effekt, antal_perioder = [], [0]

    def i_fonster(perioder, namn, omrade):
        ut = []
        for p in perioder or []:
            a, b = iso(p.get("eventStart")), iso(p.get("eventStop"))
            # En period som slutar när den börjar (eller före) är inget avbrott – den tas inte med.
            if a and b and b > a and a < slut and b > nu:
                antal_perioder[0] += 1
                if p.get("unavailableCapacity") is None:
                    utan_effekt.append({"namn": namn, "omrade": omrade, "start": p.get("eventStart"), "stopp": p.get("eventStop")})
                    continue
                ut.append({"start": p.get("eventStart"), "stopp": p.get("eventStop"),
                           "installerat": p.get("installedCapacity"),
                           "ej_tillg": p.get("unavailableCapacity"),
                           "tillg": p.get("availableCapacity")})
        return ut

    produktion, overforing, ovrigt, slutade, typ5_alla, r13_fel = [], [], [], [], [], []
    for m in alla.values():
        if installt(m):
            continue
        bas = {
            "id": m.get("messageId"), "version": m.get("version"),
            "typ": m.get("messageType"), "status": m.get("eventStatus"),
            "otillg_typ": m.get("unavailabilityType"), "orsak_kod": m.get("reasonCode"),
            "orsak": m.get("unavailabilityReason"), "anm": m.get("remarks"),
            "publicerad": m.get("publicationDate"), "utgivare": m.get("publisherName"),
        }
        # Typ 5 = övrig marknadsinformation (t.ex. isläggning, begränsad tappning i älvar).
        # Tider ligger på meddelandenivå, områden i "areas".
        if m.get("messageType") == 5:
            koder = [(a.get("code") if isinstance(a, dict) else a) for a in (m.get("areas") or [])]
            omr = [OMRADEN[k] for k in koder if k in OMRADEN]
            a_, b_ = iso(m.get("eventStart")), iso(m.get("eventStop"))
            # Bara tidsbegränsade händelser: har slutdatum och varar kortare än ett år.
            # Tillsvidare-meddelanden (t.ex. från 2011, eller slut år 9999) tas inte med.
            # Ett långt pågående meddelande (t.ex. isläggning sedan 6 veckor) tas med.
            if (omr and a_ and b_ and a_ < slut and b_ > nu
                    and (b_ - a_) < timedelta(days=MAX_LANGD_DAGAR_TYP5)):
                ovrigt.append({**bas, "omraden": sorted(set(omr)), "start": m.get("eventStart"), "stopp": m.get("eventStop"),
                               "enheter": enheter(m.get("otherMarketUnits"))})
            if not r13_fel:
                try:    # Alla typ 5 (också utgångna): kedjan i R14 nedan. Fel här stoppar aldrig hämtningen.
                    if omr and a_ and b_:
                        typ5_alla.append({**bas, "omraden": sorted(set(omr)), "start": m.get("eventStart"), "stopp": m.get("eventStop"),
                                          "enheter": enheter(m.get("otherMarketUnits"))})
                except Exception as e:  # noqa: BLE001
                    r13_fel.append(e)
            continue
        # Två varianter i API:et: generationUnits (enhet i en anläggning) och productionUnits (hel anläggning).
        for falt in ("generationUnits", "productionUnits"):
            for g in m.get(falt) or []:
                omr = OMRADEN.get(g.get("areaEic"))
                if not omr:
                    continue
                per = i_fonster(g.get("timePeriods"), g.get("productionUnitName") or g.get("name"), omr)
                if per:
                    produktion.append({**bas, "omrade": omr, "kalla_falt": falt,
                                       "anlaggning": g.get("productionUnitName") or g.get("name"),
                                       "enhet": g.get("name"), "bransle": g.get("fuelType"),
                                       "installerat": g.get("installedCapacity"), "perioder": per})
                if str(g.get("fuelType")) == "14" and not r13_fel:
                    try:    # Påbörjade kärnkraftsperioder: kedjan och kandidater för "forlangda" nedan (R13/R14). Fel här stoppar aldrig hämtningen.
                        ga = [p for p in g.get("timePeriods") or [] if p.get("unavailableCapacity") is not None
                              and iso(p.get("eventStart")) and iso(p.get("eventStop")) and nu >= iso(p.get("eventStart")) < iso(p.get("eventStop"))]
                        if ga:
                            slutade.append(({**bas, "omrade": omr, "kalla_falt": falt,
                                             "anlaggning": g.get("productionUnitName") or g.get("name"),
                                             "enhet": g.get("name"), "bransle": g.get("fuelType"),
                                             "installerat": g.get("installedCapacity")}, ga))
                    except Exception as e:  # noqa: BLE001
                        r13_fel.append(e)
        for t in m.get("transmissionUnits") or []:
            # Nord Pool: kraften går FRÅN inArea TILL outArea (kontrollerat: SE3->SE4 = 6200 MW, SE3->SE3A = 2810 MW).
            fran, till = t.get("inAreaName"), t.get("outAreaName")
            if not (OMRADEN.get(t.get("outAreaEic")) or OMRADEN.get(t.get("inAreaEic"))):
                continue
            per = i_fonster(t.get("timePeriods"), "%s → %s" % (fran or "?", till or "?"), None)
            if per:
                overforing.append({**bas, "fran": fran, "till": till,
                                   "ledning": ", ".join(a.get("name", "") for a in (m.get("assets") or t.get("assets") or [])) or t.get("name"),
                                   "installerat": t.get("installedCapacity"), "perioder": per})

    if len(utan_effekt) > max(MAX_UTAN_EFFEKT, antal_perioder[0] * MAX_ANDEL_UTAN_EFFEKT):
        print(f"FEL: {len(utan_effekt)} av {antal_perioder[0]} avbrottsperioder saknar MW-tal – Nord Pool kan ha bytt format. Skriver inte.", file=sys.stderr)
        sys.exit(1)
    if utan_effekt:     # bara antalet – loggen är publik, själva uppgifterna står i den låsta filen (fältet utan_effekt)
        print(f"VARNING: {len(utan_effekt)} avbrott utan MW-tal tas inte med.", file=sys.stderr)
    produktion.sort(key=lambda x: (x["perioder"][0]["start"], x["anlaggning"] or ""))
    ovrigt.sort(key=lambda x: (x["start"] or "", x["utgivare"] or ""))
    overforing.sort(key=lambda x: (x["perioder"][0]["start"], x["fran"] or "", x["till"] or ""))

    data = {
        "kalla": "Nord Pool UMM (ummapi.nordpoolgroup.com)",
        "fonster_dagar": FONSTER_DAGAR,
        "hamtade": skip, "total": total,
        "bransletyper": uppslag("/infrastructure/fueltypes"),
        "otillg_typer": uppslag("/infrastructure/unavailabilitytypes"),
        "produktion": produktion, "overforing": overforing, "ovrigt": ovrigt,
        # Avbrott som källan anmält utan MW-tal. Sidan visar dem inte men säger att de finns.
        "utan_effekt": utan_effekt,
    }

    # Facit ringhals3-6dec v4, R13, R14 och R15 (Abbe 7 dec, svar 13, 18, 21–23) – samma regel som sidan (index.html, karnkraft):
    # kedjan räknas i publiceringsordning; varje typ 5 (reaktorn som enda enhet, utgivare, start ≤ nu, kortare än ett år) räknas från
    # det datum som gällde närmast före det: förra typ 5 i kedjan, eller – finns inget eller har det ersatts av ett nyare
    # avbrottsmeddelande med annan slutdag (R3 b) – avbrottet (publicerat före, störst bortfall) som typ 5 började inom.
    # Lever kedjan (något kopplat typ 5 har stopp > nu) behålls reaktorns avslutade perioder som pågick när första typ 5 i kedjan
    # började, och kopplade typ 5 som inte finns i ovrigt. Eget fält "forlangda" (bara när det finns något): sidan före ändringen
    # läser det inte, och kontroll.py jämför bara produktion, overforing och ovrigt. Fel här: umm.js skrivs utan forlangda.
    try:
        if r13_fel:
            raise r13_fel[0]
        from zoneinfo import ZoneInfo
        se = ZoneInfo("Europe/Stockholm")

        def dag(d):   # R12: 00:00 svensk tid räknas till föregående dag
            d = d.astimezone(se)
            return (d - timedelta(minutes=1)).date() if (d.hour, d.minute) == (0, 0) else d.date()
        kedjor = {}
        for x in typ5_alla:
            enh = x.get("enheter") or []
            k, a_, b_, pub = (reaktor(enh[0]) if len(enh) == 1 else None), iso(x.get("start")), iso(x.get("stopp")), iso(x.get("publicerad"))
            if (k and a_ and b_ and pub and str(x.get("utgivare") or "").strip() and a_ <= nu
                    and (b_ - a_) < timedelta(days=MAX_LANGD_DAGAR_TYP5)):
                kedjor.setdefault(k, []).append((pub, a_, b_, x))
        perioder = {}
        for m, ga in slutade:
            k, pub = reaktor(m["anlaggning"]) or reaktor(m["enhet"]), iso(m.get("publicerad"))
            for p in ga:
                ej = p.get("unavailableCapacity")
                if k and pub and isinstance(ej, (int, float)) and not isinstance(ej, bool) and ej > 0:
                    perioder.setdefault(k, []).append({"s": iso(p.get("eventStart")), "e": iso(p.get("eventStop")), "ej": ej, "pub": pub, "m": m, "p": p})

        def efter(P, a, b):
            c = None
            for p in P:
                if a < p["pub"] <= b and (c is None or p["pub"] > c["pub"] or (p["m"] is c["m"] and p["e"] > c["e"])):
                    c = p
            return c

        def kedja(P, L):
            sist, lankar = None, []
            for pub, a_, b_, x in sorted(L, key=lambda y: y[0]):
                E = S = None
                if sist:
                    c = efter(P, sist[0], pub)
                    if c and dag(c["e"]) not in {dag(p["e"]) for p in P if p["pub"] <= sist[0]}:
                        sist = None
                    else:
                        E, S = sist[2], sist[4]
                if not sist:
                    bas_ = None
                    for p in P:
                        if p["pub"] <= pub and p["s"] <= a_ <= p["e"] and (bas_ is None or p["ej"] > bas_["ej"] or (p["ej"] == bas_["ej"] and p["e"] > bas_["e"])):
                            bas_ = p
                    if bas_:
                        E, S = bas_["e"], bas_["s"]
                if E is not None and S <= a_ <= E and dag(b_) != dag(E):
                    sist = (pub, a_, b_, x, S)
                    lankar.append(sist)
            return lankar
        i_ovrigt = {x.get("id") for x in ovrigt}
        forlangda, sparade, behall = [], set(), {}
        for k, L in kedjor.items():
            P = perioder.get(k, [])
            lankar = kedja(P, L)
            if any(l[2] > nu for l in lankar):
                forst = min(l[1] for l in lankar)
                for p in P:
                    if p["e"] <= nu and p["e"] >= forst:
                        behall.setdefault(id(p["m"]), (p["m"], []))[1].append(p["p"])
                for l in lankar:
                    if l[3].get("id") not in i_ovrigt and l[3].get("id") not in sparade:
                        sparade.add(l[3].get("id"))
                        forlangda.append(l[3])
        for m, ga in behall.values():
            forlangda.append({**m, "perioder": [{"start": p.get("eventStart"), "stopp": p.get("eventStop"), "installerat": p.get("installedCapacity"),
                                                 "ej_tillg": p.get("unavailableCapacity"), "tillg": p.get("availableCapacity")} for p in ga]})
        if forlangda:
            forlangda.sort(key=lambda x: ((x.get("perioder") or [{}])[0].get("start") or x.get("start") or "", x.get("anlaggning") or x.get("utgivare") or ""))
            data["forlangda"] = forlangda
    except Exception as e:  # noqa: BLE001 – bara typen loggas (loggen är publik); hämtningen i övrigt påverkas inte
        print(f"VARNING: forlangda kunde inte räknas fram ({type(e).__name__}) – umm.js skrivs utan forlangda.", file=sys.stderr)

    if gammal:
        g_hamtat = gammal.pop("hamtat", None)
        lika = gammal == json.loads(json.dumps(data))
        alder = (nu - iso(g_hamtat)).total_seconds() / 3600 if g_hamtat else 999
        if lika and alder < NY_SKRIVNING_TIMMAR:
            print(f"Oförändrat ({alder:.1f} h sedan senaste skrivning) – skriver inte.")
            return
    data = {"hamtat": nu.strftime("%Y-%m-%dT%H:%M:%SZ"), **data}
    with open(UT, "w", encoding="utf-8") as f:
        f.write("// Skapad automatiskt av skript/umm.py (GitHub Actions). Ändra inte för hand.\n")
        f.write("window.UMM = " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n")
    print(f"Skrev {UT}: {len(produktion)} produktion, {len(overforing)} överföring, {len(ovrigt)} övrigt")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 – vad som än går fel: skriv ingenting, markera körningen som misslyckad
        print(f"FEL: {type(e).__name__}: {e} – umm.js lämnas orörd.", file=sys.stderr)
        sys.exit(1)
