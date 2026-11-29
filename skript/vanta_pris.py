#!/usr/bin/env python3
"""Väntar in morgondagens spotpriser efter körningen kl. 13:05.

Varför: källan lägger ut morgondagens priser strax efter 13:00, ett elområde i taget. Timkörningen läser
ungefär 13:06:45 och hinner då bara med alla fyra elområden vissa dagar – annars dröjer det till 14:05.
(Avläst 2026-11-29 på källans egna tidsstämplar för 160 dagar: klart före 13:06:45 på 61 dagar,
före 13:11:35 på 135 dagar, före 13:45 på 151 dagar.)

Vad skriptet gör: på fasta klockslag mellan 13:09 och 13:45 körs pris.py igen. Skriver pris.py en ny fil
kontrolleras den med samma regler som status.py använder, och godkänd fil publiceras. Så fort morgondagen
finns i filen är skriptet klart.

Låsningen: pris.js ligger krypterad på main (skript/las.js). Skriptet låser upp sin arbetskopia för att kunna
läsa filen, och låser den igen före varje publicering. En olåst pris.js publiceras aldrig – las.js kontroll
stoppar det. Saknas hemligheten STATNYCKEL går filen inte att läsa; då gör skriptet ingenting.

Vad skriptet INTE gör:
  * Det ändrar aldrig någon annan fil än pris.js.
  * Det publicerar aldrig något som pris.py eller kontrollen underkänt (inga halva dygn, inga orimliga tal).
  * Det får aldrig en körning att bli röd. Allt som går fel här loggas, pris.js återställs och nästa
    timkörning tar över precis som förut. Sämsta utfall = som innan skriptet fanns.

Anrop:
  python3 skript/vanta_pris.py --behovs   skriver "vanta=ja" eller "vanta=nej" (för GITHUB_OUTPUT)
  python3 skript/vanta_pris.py            väntar in priserna
"""
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ROT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
FIL = os.path.join(ROT, "pris.js")
sys.dont_write_bytecode = True
SE = ZoneInfo("Europe/Stockholm")
OMRADEN = ["SE1", "SE2", "SE3", "SE4"]

# Svensk tid. Tätt i början, där priserna nästan alltid kommer, glesare sedan.
FORSOK = ["13:09:00", "13:11:30", "13:14:00", "13:17:00", "13:20:00", "13:25:00", "13:30:00", "13:35:00", "13:40:00", "13:45:00"]
FONSTER_START = "13:00:00"      # före det har källan aldrig publicerat – då finns inget att vänta in
MARGINAL = 5                    # sekunder: ett klockslag som är närmare än så hoppas över
MAX_SEKUNDER = 50 * 60          # hård gräns för hela skriptet, oavsett vad klockan säger
PRIS_KOMMANDO = [sys.executable, os.path.join(ROT, "skript", "pris.py")]
LAS_KOMMANDO = ["node", os.path.join(ROT, "skript", "las.js")]
if os.environ.get("VANTA_TESTKOMMANDO"):      # bara i test: en ställföreträdare som kör riktiga pris.py mot en låtsaskälla
    PRIS_KOMMANDO = [sys.executable] + os.environ["VANTA_TESTKOMMANDO"].split("|")
PROV = os.environ.get("VANTA_PROV", "").strip().lower() == "ja"


# ───── klocka (går att byta ut i test) ─────
class Klocka:
    """Riktig klocka. I test sätts VANTA_TESTKLOCKA till en svensk tid; då går tiden bara när skriptet 'sover'."""

    def __init__(self):
        t = os.environ.get("VANTA_TESTKLOCKA")
        self.test = datetime.fromisoformat(t).replace(tzinfo=SE) if t else None
        self.steg = float(os.environ.get("VANTA_TESTSTEG", "4"))   # så länge låtsas varje yttre kommando ta
        self.start = self.nu()

    def nu(self):
        return self.test if self.test else datetime.now(SE)

    def sov(self, sek):
        if sek <= 0:
            return
        if self.test:
            self.test += timedelta(seconds=sek)
        else:
            time.sleep(sek)

    def tick(self):
        if self.test:
            self.test += timedelta(seconds=self.steg)

    def gatt(self):
        return (self.nu() - self.start).total_seconds()


def logg(*a):
    print(*a, flush=True)


def klockslag(dag_nu, hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return dag_nu.replace(hour=h, minute=m, second=s, microsecond=0)


# ───── prisfilen ─────
def las_fil():
    """Hela innehållet i pris.js som dict, eller None om filen saknas eller inte går att läsa."""
    try:
        t = open(FIL, encoding="utf-8").read()
        d = json.loads(t[t.index("{"):t.rindex("}") + 1])
        return d if isinstance(d, dict) and isinstance(d.get("dagar"), dict) else None
    except Exception:  # noqa: BLE001
        return None


def dag_klar(d, dag):
    """Finns dygnet i filen med alla fyra elområden?"""
    x = (d or {}).get("dagar", {}).get(dag.isoformat())
    return isinstance(x, dict) and all(isinstance(x.get(o), dict) for o in OMRADEN)


def onskad_dag(nu):
    # I provläge väntar vi på ett dygn som inte kan finnas, så att alla försök verkligen körs.
    return nu.date() + timedelta(days=2 if PROV else 1)


def kommande(nu):
    """Försökstider som återstår i dag."""
    if PROV:
        return [nu + timedelta(seconds=s) for s in (20, 50, 80)]
    return [t for t in (klockslag(nu, f) for f in FORSOK) if (t - nu).total_seconds() >= MARGINAL]


def behov(nu):
    """(ja/nej, skäl) – ska morgondagens priser väntas in just nu?"""
    if PROV:
        return True, "provläge"
    if nu < klockslag(nu, FONSTER_START):
        return False, "före kl. 13 – källan har inte publicerat än"
    if not kommande(nu):
        return False, "efter sista försökstiden – nästa timkörning tar över"
    d = las_fil()
    if d is None:
        return False, "pris.js saknas eller går inte att läsa – det hanterar timkörningen"
    if dag_klar(d, onskad_dag(nu)):
        return False, "morgondagens priser finns redan"
    return True, "morgondagens priser saknas"


# ───── git ─────
def git(*a, kontroll=True, tyst=True):
    r = subprocess.run(["git", "-C", ROT] + list(a), capture_output=True, text=True, timeout=120)
    if kontroll and r.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(a[:2]), (r.stderr or r.stdout).strip()[:200]))
    return r


def andrade_filer():
    """Alla filer som skiljer sig från senaste commit (även nya)."""
    ut = git("status", "--porcelain").stdout.splitlines()
    return sorted({rad[3:].strip().strip('"') for rad in ut if rad.strip()})


def las(kommando):
    """Kör skript/las.js för pris.js: "upp" låser upp arbetskopian, "las" låser den, "kontroll" stoppar olåst fil."""
    r = subprocess.run(LAS_KOMMANDO + [kommando, "pris.js"], capture_output=True, text=True, timeout=120, cwd=ROT)
    if r.returncode != 0:
        raise RuntimeError("las.js %s: %s" % (kommando, (r.stderr or r.stdout).strip()[-200:]))


def har_minne():
    """Finns hemligheten som behövs för att läsa den låsta filen?"""
    r = subprocess.run(LAS_KOMMANDO + ["har-nyckel"], capture_output=True, text=True, timeout=60, cwd=ROT)
    return r.returncode == 0 and r.stdout.strip() == "ja"


def till_senaste_main(las_upp=True):
    """Kasta allt lokalt och ställ arbetskopian på senaste publicerade main. pris.js låses upp för läsning
    om inte las_upp=False (då lämnas kopian exakt som main, det vill säga låst och ren)."""
    git("fetch", "-q", "origin", "main")
    git("reset", "-q", "--hard", "origin/main")
    if las_upp:
        las("upp")


def godkand(klocka):
    """Samma kontroll som status.py gör av pris.js. Returnerar None om filen är godkänd, annars skälet."""
    d = las_fil()
    if d is None:
        return "filen går inte att läsa"
    # Ingen __pycache__-mapp får skapas: arbetskopian ska bara kunna innehålla en enda ändrad fil, pris.js.
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("status_regler", os.path.join(ROT, "skript", "status.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    if klocka.test:     # bara i test: kontrollen ska se samma låtsasklocka som resten
        nu = klocka.nu()

        class Testtid(datetime):
            @classmethod
            def now(cls, tz=None):
                return nu.astimezone(tz) if tz else nu.replace(tzinfo=None)
        m.datetime = Testtid
    return m.kontroll_pris(d)


def publicera(klocka, meddelande, tom=False):
    """Lägger den nya pris.js ovanpå senaste main och publicerar. True om det gick (eller om inget skilde)."""
    ny = None if tom else open(FIL, "rb").read()
    git("config", "user.name", "data-bot")
    git("config", "user.email", "data-bot@users.noreply.github.com")
    for forsok in range(1, 6):
        try:
            till_senaste_main()
            if tom:
                git("checkout", "-q", "--", "pris.js", kontroll=False)   # provet ska inte röra någon fil: låst kopia tillbaka
            else:
                open(FIL, "wb").write(ny)
                las("las")          # samma innehåll som på main → filen blir exakt den publicerade; annars ny låst fil
                las("kontroll")     # spärr: en olåst pris.js får aldrig publiceras
                annat = [f for f in andrade_filer() if f != "pris.js"]
                if annat:
                    raise RuntimeError("andra filer än pris.js är ändrade: %s" % ", ".join(annat))
                git("add", "pris.js")
                if git("diff", "--cached", "--quiet", kontroll=False).returncode == 0:
                    logg("  Samma innehåll finns redan publicerat.")
                    las("upp")
                    return True
            git(*(["commit", "-q", "-m", meddelande] + (["--allow-empty"] if tom else [])))
            if git("push", "-q", "origin", "HEAD:main", kontroll=False).returncode == 0:
                las("upp")          # arbetskopian ska gå att läsa igen för nästa varv
                return True
            logg("  Publiceringen gick inte igenom (försök %d av 5)." % forsok)
        except Exception as e:  # noqa: BLE001
            logg("  Publiceringen avbröts (försök %d av 5): %s" % (forsok, e))
        klocka.sov(10)
    try:
        till_senaste_main()
    except Exception:  # noqa: BLE001
        pass
    return False


def ett_forsok(klocka):
    """Kör pris.py en gång och publicerar om det kom något nytt och godkänt. Returnerar en kort beskrivning."""
    till_senaste_main()
    fore = open(FIL, "rb").read() if os.path.exists(FIL) else None
    miljo = dict(os.environ)
    miljo.pop("GITHUB_OUTPUT", None)
    if klocka.test:
        miljo["VANTA_TESTKLOCKA"] = klocka.nu().replace(tzinfo=None).isoformat()
    r = subprocess.run(PRIS_KOMMANDO, capture_output=True, text=True, timeout=240, env=miljo, cwd=ROT)
    klocka.tick()
    for rad in (r.stdout + r.stderr).strip().splitlines()[-6:]:
        logg("    pris.py: " + rad[:160])
    efter = open(FIL, "rb").read() if os.path.exists(FIL) else None
    if r.returncode != 0:
        till_senaste_main()
        return "källan svarade med fel (pris.py avslutade med %s) – inget publiceras" % r.returncode
    if efter == fore:
        return "inget nytt hos källan"
    annat = [f for f in andrade_filer() if f != "pris.js"]
    if annat:
        till_senaste_main()
        return "pris.py ändrade andra filer (%s) – inget publiceras" % ", ".join(annat)
    brist = godkand(klocka)
    if brist:
        till_senaste_main()
        return "ny fil underkänd av kontrollen (%s) – inget publiceras" % brist
    d = las_fil()
    dag = onskad_dag(klocka.nu())
    vad = "morgondagens priser" if dag_klar(d, dag) else "rättade priser"
    if publicera(klocka, "Data: %s %s" % (vad, klocka.nu().astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%MZ"))):
        return "PUBLICERAT: " + vad
    return "ny fil godkänd men publiceringen misslyckades – nästa timkörning tar över"


def vanta(klocka):
    nu = klocka.nu()
    ja, skal = behov(nu)
    logg("Klockan är %s svensk tid. Vänta in morgondagens priser: %s (%s)." % (nu.strftime("%H:%M:%S"), "ja" if ja else "nej", skal))
    if not ja:
        return
    dag = onskad_dag(nu)
    for mal in kommande(nu):
        if klocka.gatt() > MAX_SEKUNDER:
            logg("Tidsgränsen på %d minuter är nådd – avslutar." % (MAX_SEKUNDER // 60))
            break
        kvar = (mal - klocka.nu()).total_seconds()
        if kvar < -60:
            continue    # ett tidigare försök drog ut på tiden; hoppa till nästa klockslag
        klocka.sov(kvar)
        logg("%s Försök:" % klocka.nu().strftime("%H:%M:%S"))
        try:
            logg("  → " + ett_forsok(klocka))
        except Exception as e:  # noqa: BLE001
            logg("  → försöket avbröts: %s: %s" % (type(e).__name__, str(e)[:200]))
            try:
                till_senaste_main()
            except Exception:  # noqa: BLE001
                pass
        if dag_klar(las_fil(), dag):
            logg("Morgondagens priser (%s) finns nu i pris.js. Klart." % dag.isoformat())
            return
    if PROV:
        logg("Provläge: provar att publicera utan att ändra någon fil.")
        logg("  → " + ("PROVPUBLICERING GICK" if publicera(klocka, "Prov: väntjobbet kan publicera (ingen fil ändrad)", tom=True) else "PROVPUBLICERING MISSLYCKADES"))
        return
    logg("Morgondagens priser (%s) kom inte före sista försöket. Nästa timkörning tar över." % dag.isoformat())


def main():
    klocka = Klocka()
    if "--behovs" in sys.argv[1:]:
        try:
            ja, skal = behov(klocka.nu())
        except Exception as e:  # noqa: BLE001
            ja, skal = False, "kunde inte avgöras (%s)" % e
        print("Vänta in morgondagens priser: %s (%s)" % ("ja" if ja else "nej", skal), file=sys.stderr)
        print("vanta=" + ("ja" if ja else "nej"))
        return
    try:
        if not har_minne():
            logg("Hemligheten STATNYCKEL saknas – den låsta pris.js går inte att läsa. Väntjobbet gör ingenting; nästa timkörning tar över.")
            return
        las("upp")
        vanta(klocka)
    except BaseException as e:  # noqa: BLE001
        # Det här skriptet får aldrig fälla en körning. Sämsta utfall är att nästa timkörning hämtar priserna.
        logg("Väntan avbröts: %s: %s. Nästa timkörning tar över." % (type(e).__name__, str(e)[:200]))
    finally:
        # Lämna alltid arbetskopian exakt som main: låst och utan ändringar.
        try:
            till_senaste_main(las_upp=False)
        except BaseException:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
    sys.exit(0)
