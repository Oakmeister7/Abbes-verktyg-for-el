#!/usr/bin/env node
/* Låser och låser upp datafilerna i Abbes verktyg för el.

   Varför: det som hämtas från andra (priser, driftmeddelanden, nyhetsrubriker m.m.) ska inte ligga
   läsbart för vem som helst. Filerna publiceras därför krypterade. Bara två kan läsa dem:
     1. Sidan, efter att rätt lösenord har angetts (nyckeln ligger inne i den lösenordslåsta sidan).
     2. Körningarna i GitHub Actions, med hemligheten STATNYCKEL – de behöver läsa sin egen fil från
        förra körningen (t.ex. nyhetsarkivet och tidigare dygn i prisfilen).

   Hur: varje fil krypteras med en egen slumpad nyckel (AES-256-GCM). Den nyckeln läggs i filen i två
   låsta kopior: en för sidan (RSA-OAEP, publik nyckel i skript/datanyckel-publik.pem) och en för
   körningarna (AES-256-GCM med nyckel härledd ur STATNYCKEL). Filnamnet är bundet till innehållet.

   Kommandon (filnamn är valfria; utan dem gäller timkörningens sex filer):
     node skript/las.js upp [fil …]       lås upp i arbetskopian inför en körning
     node skript/las.js las [fil …]       lås igen efter körningen (oförändrad fil lämnas orörd)
     node skript/las.js kontroll [fil …]  spärr: avslutar med fel om någon fil inte är låst och hel
     node skript/las.js har-nyckel        skriver ja eller nej (finns STATNYCKEL?)
     node skript/las.js las-fil IN UT NAMN   lås en enskild fil (bara publik nyckel behövs)
     node skript/las.js visa FIL          skriv ut innehållet (kräver STATNYCKEL eller LAS_PRIVATFIL)

     node skript/las.js korningsnyckel    (i GitHub) skriv körningarnas publika nyckel till skript/korningsnyckel-publik.pem

   Den som inte har STATNYCKEL (t.ex. veckoanalysens schemalagda körning) kan ändå låsa en fil så att körningarna
   i GitHub kan läsa den: nyckelkopian låses då mot körningarnas PUBLIKA nyckel (X25519, härledd ur STATNYCKEL och
   utlagd av timkörningen). Så kan vakten granska veckoanalysen utan att någon hemlighet lämnar GitHub.

   Saknas STATNYCKEL fungerar allt ändå, men utan minne: varje körning börjar från tomt.
   Ingenting här skriver ut filernas innehåll i loggen. */
'use strict';
const crypto = require('crypto'), fs = require('fs'), os = require('os'), path = require('path'), cp = require('child_process');

const ROT = path.resolve(process.env.LAS_ROT || path.join(__dirname, '..'));
const FILER = ['umm.js', 'ei.js', 'pris.js', 'status.js', 'nyheter.js', 'nyheter-arkiv.js'];
const HUVUD = '/* LÅST DATAFIL – Abbes verktyg för el. Innehållet är krypterat och kan bara läsas med verktygets lösenord. */';
const SALT = 'abbes-verktyg-for-el/statnyckel/v1';
const SALT_KORNING = 'abbes-verktyg-for-el/korningsnyckel/v1';
const KORNINGSFIL = process.env.LAS_KORNINGSFIL || path.join(__dirname, 'korningsnyckel-publik.pem');
const X_PKCS8 = Buffer.from('302e020100300506032b656e04220420', 'hex'), X_SPKI = Buffer.from('302a300506032b656e032100', 'hex');
class IngenNyckel extends Error {}
const PUBLIK_PEM = fs.readFileSync(process.env.LAS_PUBLIKFIL || path.join(__dirname, 'datanyckel-publik.pem'));
const PUBLIK = crypto.createPublicKey(PUBLIK_PEM);
const NID = crypto.createHash('sha256').update(PUBLIK.export({ type: 'spki', format: 'der' })).digest('hex').slice(0, 16);
const MINNE = process.env.LAS_MINNE || path.join(os.tmpdir(), 'abbe-las-' + crypto.createHash('sha1').update(ROT).digest('hex').slice(0, 12) + '.json');

function logg(s) { process.stderr.write(s + '\n'); }
function sha(buf) { return crypto.createHash('sha256').update(buf).digest('hex'); }
function b64(buf) { return Buffer.from(buf).toString('base64'); }
function ub64(s) { if (typeof s !== 'string' || !/^[A-Za-z0-9+/]*={0,2}$/.test(s)) throw new Error('ogiltig text'); return Buffer.from(s, 'base64'); }
function aadData(namn) { return Buffer.from('abbe-data-v1:' + namn, 'utf8'); }
function aadNyckel(namn) { return Buffer.from('abbe-nyckel-v1:' + namn, 'utf8'); }

let _stat;
function statNyckel() {
  if (_stat !== undefined) return _stat;
  const h = (process.env.STATNYCKEL || '').trim();
  _stat = h ? crypto.scryptSync(Buffer.from(h, 'utf8'), SALT, 32, { N: 32768, r: 8, p: 1, maxmem: 128 * 1024 * 1024 }) : null;
  return _stat;
}
/* Körningarnas eget nyckelpar (X25519), härlett ur STATNYCKEL. Den privata delen finns bara där hemligheten finns. */
let _kp;
function korningsPrivat() {
  if (_kp !== undefined) return _kp;
  const h = (process.env.STATNYCKEL || '').trim();
  _kp = h ? crypto.createPrivateKey({ key: Buffer.concat([X_PKCS8, crypto.scryptSync(Buffer.from(h, 'utf8'), SALT_KORNING, 32, { N: 32768, r: 8, p: 1, maxmem: 128 * 1024 * 1024 })]), format: 'der', type: 'pkcs8' }) : null;
  return _kp;
}
function ra(publik) { return publik.export({ type: 'spki', format: 'der' }).subarray(12); }
function korningsPublik() {
  try { const k = crypto.createPublicKey(fs.readFileSync(KORNINGSFIL)); return k.asymmetricKeyType === 'x25519' ? k : null; } catch (e) { return null; }
}
function delad(privat, publik, ephRa, mottRa, namn) {
  const hem = crypto.diffieHellman({ privateKey: privat, publicKey: publik });
  return Buffer.from(crypto.hkdfSync('sha256', hem, Buffer.concat([ephRa, mottRa]), Buffer.from('abbe-korning-v1:' + namn, 'utf8'), 32));
}
function privatNyckel() {
  const f = process.env.LAS_PRIVATFIL;
  if (!f) return null;
  const j = JSON.parse(fs.readFileSync(f, 'utf8'));
  return crypto.createPrivateKey({ key: Buffer.from(j.privat_pkcs8_b64, 'base64'), format: 'der', type: 'pkcs8' });
}

/* Tolkar en låst fil. Returnerar behållaren, eller null om texten inte är en låst fil för just det namnet. */
function tolka(text, namn) {
  if (typeof text !== 'string' || text.slice(0, 4096).indexOf('LÅST DATAFIL') < 0) return null;
  const m = /\(window\.__LAST = window\.__LAST \|\| \{\}\)\[("[^"\\]+")\] = (\{[^\n]*\});\s*$/.exec(text);
  if (!m) return null;
  let c;
  try { if (JSON.parse(m[1]) !== namn) return null; c = JSON.parse(m[2]); } catch (e) { return null; }
  if (!c || c.v !== 1 || typeof c.nid !== 'string' || typeof c.k !== 'string' || typeof c.iv !== 'string' || typeof c.d !== 'string' || !(c.s === null || typeof c.s === 'string')) return null;
  if (!(c.e === undefined || c.e === null || typeof c.e === 'string')) return null;
  return c;
}
/* Ser texten ut som en låst fil över huvud taget (även skadad eller med fel namn)? */
function serLastUt(text) { return typeof text === 'string' && (text.slice(0, 4096).indexOf('LÅST DATAFIL') >= 0 || text.indexOf('window.__LAST') >= 0); }
function skrivLast(namn, c) { return HUVUD + '\n(window.__LAST = window.__LAST || {})[' + JSON.stringify(namn) + '] = ' + JSON.stringify(c) + ';\n'; }

function las(namn, klartext) {
  const K = crypto.randomBytes(32), iv = crypto.randomBytes(12);
  const ch = crypto.createCipheriv('aes-256-gcm', K, iv); ch.setAAD(aadData(namn));
  const d = Buffer.concat([ch.update(klartext), ch.final(), ch.getAuthTag()]);
  const k = crypto.publicEncrypt({ key: PUBLIK, padding: crypto.constants.RSA_PKCS1_OAEP_PADDING, oaepHash: 'sha256' }, K);
  let s = null, e = null;
  const sk = statNyckel(), kp = sk ? null : korningsPublik();
  if (sk) {
    const iv2 = crypto.randomBytes(12), c2 = crypto.createCipheriv('aes-256-gcm', sk, iv2); c2.setAAD(aadNyckel(namn));
    s = b64(Buffer.concat([iv2, c2.update(K), c2.final(), c2.getAuthTag()]));
  } else if (kp) {
    // Ingen hemlighet här: lås nyckelkopian mot körningarnas publika nyckel (engångsnyckel + X25519 + HKDF + AES-256-GCM).
    const eph = crypto.generateKeyPairSync('x25519'), ephRa = ra(eph.publicKey), nk = delad(eph.privateKey, kp, ephRa, ra(kp), namn);
    const iv3 = crypto.randomBytes(12), c3 = crypto.createCipheriv('aes-256-gcm', nk, iv3); c3.setAAD(aadNyckel(namn));
    e = b64(Buffer.concat([ephRa, iv3, c3.update(K), c3.final(), c3.getAuthTag()]));
  }
  const c = { v: 1, nid: NID, k: b64(k), s: s, iv: b64(iv), d: b64(d) };
  if (e) c.e = e;
  return skrivLast(namn, c);
}

/* Låser upp en behållare. Kastar fel om nyckel saknas eller om något är ändrat. */
function oppna(namn, c) {
  let K = null;
  const sk = statNyckel(), pk = privatNyckel();
  if (sk && c.s) {
    const b = ub64(c.s); if (b.length !== 12 + 32 + 16) throw new Error('fel längd på nyckelkopian');
    const d2 = crypto.createDecipheriv('aes-256-gcm', sk, b.subarray(0, 12)); d2.setAAD(aadNyckel(namn)); d2.setAuthTag(b.subarray(44));
    K = Buffer.concat([d2.update(b.subarray(12, 44)), d2.final()]);
  } else if (sk && c.e) {
    const b = ub64(c.e); if (b.length !== 32 + 12 + 32 + 16) throw new Error('fel längd på nyckelkopian');
    const priv = korningsPrivat(), ephRa = b.subarray(0, 32), eph = crypto.createPublicKey({ key: Buffer.concat([X_SPKI, ephRa]), format: 'der', type: 'spki' });
    const nk = delad(priv, eph, ephRa, ra(crypto.createPublicKey(priv)), namn);
    const d3 = crypto.createDecipheriv('aes-256-gcm', nk, b.subarray(32, 44)); d3.setAAD(aadNyckel(namn)); d3.setAuthTag(b.subarray(76));
    K = Buffer.concat([d3.update(b.subarray(44, 76)), d3.final()]);
  } else if (pk) {
    K = crypto.privateDecrypt({ key: pk, padding: crypto.constants.RSA_PKCS1_OAEP_PADDING, oaepHash: 'sha256' }, ub64(c.k));
  } else {
    throw new IngenNyckel(sk ? 'filen saknar kopia för körningarna' : 'STATNYCKEL saknas');
  }
  const d = ub64(c.d), iv = ub64(c.iv);
  if (iv.length !== 12 || d.length < 16 || K.length !== 32) throw new Error('fel längd');
  const de = crypto.createDecipheriv('aes-256-gcm', K, iv); de.setAAD(aadData(namn)); de.setAuthTag(d.subarray(d.length - 16));
  return Buffer.concat([de.update(d.subarray(0, d.length - 16)), de.final()]);
}

function publicerad(namn) {
  const r = cp.spawnSync('git', ['-C', ROT, 'show', 'HEAD:' + namn], { maxBuffer: 64 * 1024 * 1024 });
  return r.status === 0 ? r.stdout : null;
}
function lasMinne() { try { return JSON.parse(fs.readFileSync(MINNE, 'utf8')); } catch (e) { return {}; } }

function kmdUpp(filer, alla) {
  const minne = alla ? {} : lasMinne();
  for (const f of filer) delete minne[f];
  if (!statNyckel()) logg('OBS: STATNYCKEL saknas – körningen har inget minne av förra körningen.');
  for (const f of filer) {
    const p = path.join(ROT, f);
    if (!fs.existsSync(p)) { logg(f + ': finns inte'); continue; }
    const buf = fs.readFileSync(p), text = buf.toString('utf8'), c = tolka(text, f);
    if (!c && !serLastUt(text)) { logg(f + ': olåst fil (äldre format) – används som den är och låses efter körningen'); continue; }
    try {
      if (!c) throw new Error('låst fil som inte hör till det här filnamnet eller är skadad');
      const klar = oppna(f, c);
      fs.writeFileSync(p, klar); minne[f] = sha(klar);
      logg(f + ': upplåst');
    } catch (e) {
      const orsak = String(e.message || e).slice(0, 80);
      // Ett saknat arkiv skulle få nyheter.py att börja om från tomt.
      if (f === 'nyheter-arkiv.js') {
        logg('VARNING: ' + f + ' går inte att låsa upp (' + orsak + ') – arkivet ligger kvar låst.');
        continue;
      }
      logg(f + ': går inte att låsa upp (' + orsak + ') – körs utan den');
      fs.unlinkSync(p);
    }
  }
  fs.writeFileSync(MINNE, JSON.stringify(minne));
}

function kmdLas(filer) {
  const minne = lasMinne();
  for (const f of filer) {
    const p = path.join(ROT, f), huvud = publicerad(f);
    if (!fs.existsSync(p)) {
      if (huvud) { fs.writeFileSync(p, huvud); logg(f + ': ingen ny fil – den publicerade ligger kvar'); }
      else logg(f + ': finns inte');
      continue;
    }
    const buf = fs.readFileSync(p);
    if (tolka(buf.toString('utf8'), f)) { logg(f + ': redan låst'); continue; }
    if (serLastUt(buf.toString('utf8'))) {
      if (huvud) { fs.writeFileSync(p, huvud); logg(f + ': skadad låst fil i arbetskopian – den publicerade ligger kvar'); }
      else { fs.unlinkSync(p); logg(f + ': skadad låst fil i arbetskopian – tas bort'); }
      continue;
    }
    const hc = huvud ? tolka(huvud.toString('utf8'), f) : null;
    if (hc && hc.nid === NID && minne[f] === sha(buf)) { fs.writeFileSync(p, huvud); logg(f + ': oförändrad'); continue; }
    fs.writeFileSync(p, las(f, buf));
    logg(f + ': låst (nytt innehåll)');
  }
}

function kmdKontroll(filer) {
  let fel = 0;
  for (const f of filer) {
    const p = path.join(ROT, f);
    if (!fs.existsSync(p)) continue;
    const buf = fs.readFileSync(p), c = tolka(buf.toString('utf8'), f);
    if (!c) { logg('SPÄRR: ' + f + ' är inte låst'); fel++; continue; }
    const huvud = publicerad(f);
    if (huvud && huvud.equals(buf)) continue;      // exakt den fil som redan är publicerad – inget nytt att granska
    if (c.nid !== NID) { logg('SPÄRR: ' + f + ' är låst med en annan nyckel än sidans'); fel++; continue; }
    if (statNyckel() && c.s) { try { oppna(f, c); } catch (e) { logg('SPÄRR: ' + f + ' går inte att låsa upp igen (' + String(e.message || e).slice(0, 60) + ')'); fel++; } }
  }
  if (fel) process.exit(1);
  logg('Spärr: alla datafiler är låsta.');
}

function main() {
  const [kmd, ...arg] = process.argv.slice(2);
  const filer = arg.length ? arg : FILER;
  if (kmd === 'upp') return kmdUpp(filer, !arg.length);
  if (kmd === 'las') return kmdLas(filer);
  if (kmd === 'kontroll') return kmdKontroll(filer);
  if (kmd === 'har-nyckel') return void process.stdout.write(statNyckel() ? 'ja\n' : 'nej\n');
  if (kmd === 'korningsnyckel') {
    const priv = korningsPrivat();
    if (!priv) return void logg('STATNYCKEL saknas – körningarnas publika nyckel lämnas som den är.');
    const pem = crypto.createPublicKey(priv).export({ type: 'spki', format: 'pem' });
    let gammal = null; try { gammal = fs.readFileSync(KORNINGSFIL, 'utf8'); } catch (e) {}
    if (gammal === pem) return void logg('Körningarnas publika nyckel är aktuell.');
    fs.writeFileSync(KORNINGSFIL, pem); return void logg('Körningarnas publika nyckel skriven (ny eller ändrad).');
  }
  if (kmd === 'las-fil' && arg.length === 3) return void fs.writeFileSync(arg[1], las(arg[2], fs.readFileSync(arg[0])));
  if (kmd === 'visa' && arg.length >= 1) {
    const namn = arg[1] || path.basename(arg[0]), t = fs.readFileSync(arg[0], 'utf8'), c = tolka(t, namn);
    return void process.stdout.write(c ? oppna(namn, c) : t);
  }
  if (kmd === 'ar-last' && arg.length >= 1) return void process.exit(tolka(fs.readFileSync(arg[0], 'utf8'), arg[1] || path.basename(arg[0])) ? 0 : 1);
  logg('Okänt kommando. Se kommentaren överst i skript/las.js.');
  process.exit(2);
}
try { main(); } catch (e) { logg('FEL: ' + String((e && e.message) || e).slice(0, 160)); process.exit(e instanceof IngenNyckel ? 3 : 1); }
