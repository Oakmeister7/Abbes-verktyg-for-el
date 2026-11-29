#!/usr/bin/env bash
# Låser veckoanalysen inför publicering. Används av den schemalagda veckoanalysen (KORNING.md steg 9).
#
#   bash skript/las_veckoanalys.sh /sökväg/till/det/privata/förrådet
#
# Läser de LÄSBARA arbetsfilerna veckoanalys.js och veckoanalys-arkiv.js i det privata förrådet, granskar dem med
# vakt.js och skriver sedan LÅSTA kopior hit, i det publika förrådets rot. Ingen hemlighet behövs: filerna låses mot
# två publika nycklar (sidans och körningarnas), så att sidan och vakten i GitHub kan läsa dem – men ingen annan.
# Skriptet committar och pushar ingenting. Sista raden är "KLART" när allt gått rätt; annars avslutar det med fel.
set -eu
H="$(cd "$(dirname "$0")" && pwd)"; ROT="$(cd "$H/.." && pwd)"
PRIVAT="${1:-}"
if [ -z "$PRIVAT" ] || [ ! -f "$PRIVAT/veckoanalys.js" ] || [ ! -f "$PRIVAT/veckoanalys-arkiv.js" ]; then
  echo "FEL: ange mappen med det privata förrådet (där veckoanalys.js och veckoanalys-arkiv.js ligger läsbara)."; exit 1
fi
PRIVAT="$(cd "$PRIVAT" && pwd)"
if [ "$PRIVAT" = "$ROT" ]; then echo "FEL: det här är det publika förrådet. Arbetsfilerna ska ligga i det privata."; exit 1; fi
for f in veckoanalys.js veckoanalys-arkiv.js; do
  if grep -q "LÅST DATAFIL" "$PRIVAT/$f"; then echo "FEL: $PRIVAT/$f är låst. Arbetsfilen i det privata förrådet ska vara läsbar."; exit 1; fi
done
echo "1/3 Granskar arbetsfilerna med vakt.js …"
node "$H/vakt.js" "$PRIVAT"
if [ ! -f "$H/korningsnyckel-publik.pem" ]; then
  echo "VARNING: skript/korningsnyckel-publik.pem saknas – vakten i GitHub kommer inte att kunna granska filerna (den rör dem då inte)."
fi
echo "2/3 Låser …"
for f in veckoanalys.js veckoanalys-arkiv.js; do
  STATNYCKEL= node "$H/las.js" las-fil "$PRIVAT/$f" "$ROT/$f" "$f"
done
echo "3/3 Kontrollerar att det som ligger här är låst …"
STATNYCKEL= node "$H/las.js" kontroll veckoanalys.js veckoanalys-arkiv.js
for f in veckoanalys.js veckoanalys-arkiv.js; do
  if grep -q "window\.VECKOANALYS" "$ROT/$f"; then echo "FEL: $f i det publika förrådet är inte låst."; exit 1; fi
done
echo "KLART"
