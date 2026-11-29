#!/usr/bin/env bash
# Granskar veckoanalysen vid en viss git-version (standard: HEAD).
# Filerna ska ligga LÅSTA i förrådet. De låses upp till en tillfällig mapp – aldrig i arbetskopian – och granskas
# där av vakt.js. Innehållet skrivs aldrig ut.
# Slutkod: 0 = giltig
#          1 = ogiltig (olåst, ändrad/skadad eller underkänd av vakt.js)
#          3 = går inte att granska här (hemligheten STATNYCKEL eller nyckelkopian för körningarna saknas)
set -u
REF="${1:-HEAD}"
H="$(cd "$(dirname "$0")" && pwd)"
T="$(mktemp -d)"
trap 'rm -rf -- "$T"' EXIT
for f in veckoanalys.js veckoanalys-arkiv.js; do
  if ! git -C "$H/.." show "$REF:$f" > "$T/$f.last" 2>/dev/null; then echo "OGILTIG: $f finns inte i $REF"; exit 1; fi
  if ! node "$H/las.js" ar-last "$T/$f.last" "$f"; then echo "OGILTIG: $f är inte låst"; exit 1; fi
  node "$H/las.js" visa "$T/$f.last" "$f" > "$T/$f" 2> "$T/fel.txt"; kod=$?
  if [ "$kod" -eq 3 ]; then echo "KAN INTE GRANSKA: $f går inte att låsa upp här (hemligheten eller nyckelkopian för körningarna saknas)"; exit 3; fi
  if [ "$kod" -ne 0 ]; then echo "OGILTIG: $f går inte att låsa upp (ändrad, skadad eller låst för en annan nyckel)"; exit 1; fi
done
node "$H/vakt.js" "$T"
