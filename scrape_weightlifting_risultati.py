"""Agente Weightlifting risultati (progetto LA28) - versione 0.1

COSA FA, OGNI VOLTA CHE PARTE
 1. Legge i risultati IWF dal progetto open source OpenWeightlifting (dati di pubblico dominio):
    un file CSV per gara (cartella event_data/IWF; il nome del file e' l'event_id del sito IWF).
    Il workflow scarica la cartella con git e la passa allo script (CARTELLA_LOCALE).
 2. Tiene le gare dal DATA_INIZIO (1/1/2025), solo SENIOR e JUNIOR (le youth sono scartate).
    Livelli tenuti: Olimpiadi, Qualificazioni olimpiche, Coppa del Mondo, Mondiali, Grand Prix, Giochi
    multisport, Campionati continentali, Campionati e Giochi del Commonwealth.
    Escluse per decisione di Gualtiero (8/12/2026): Universal Weightlifting Cup, Pacific Mini Games e ogni
    gara di livello non riconosciuto (elencate nel rapporto, cosi' si puo' decidere se aggiungerle).
 3. Per ogni atleta: categoria sistemata, posizione calcolata dal Totale (a pari Totale passa chi ha lo
    slancio piu' leggero, cioe' chi ha raggiunto il Totale per primo), tentativi, NOC.
    Il NOC si prende da Athletes (Sport = Weightlifting) confrontando le parole del nome; se l'atleta non
    c'e' (o il nome e' ambiguo) il NOC resta VUOTO (decisione di Gualtiero).
 4. Data = ULTIMO giorno della gara, dal file date_gare.txt (decisione di Gualtiero).
 5. Scrive nel database Notion "🏋️ Agente Weightlifting" SOLO le righe nuove (controllo con "ID univoco").
    Nessuna modifica e nessuna cancellazione di righe gia' presenti (regola 10 del README).
 6. Scrive il rapporto e un file CSV di controllo nella cartella "rapporto/".

VARIABILI (le imposta il workflow)
  NOTION_TOKEN        token della connessione "Agente Squash"
  NOTION_DATABASE_ID  id del database "🏋️ Agente Weightlifting" (va bene anche il link intero)
  DRY_RUN             "true" (predefinito) = prova: legge e calcola, NON scrive; "false" = scrive
  DATA_INIZIO         prima data da tenere (AAAA-MM-GG, predefinito 2025-01-01)
  SOLO_GARA           facoltativo: event_id (es. 700) oppure un pezzo del nome (es. World Championships)
  CARTELLA_LOCALE     cartella con i CSV di OpenWeightlifting (preparata dal workflow)
"""
import collections
import csv
import io
import os
import re
import sys
import time
import unicodedata
from datetime import date

import requests

VERSIONE = "0.1"

# ------------------------------------------------------------------ configurazione
NOTION_TOKEN = (os.getenv("NOTION_TOKEN") or "").strip()
_raw = (os.getenv("NOTION_DATABASE_ID") or "").strip().replace("-", "")
_trovato = re.search(r"[0-9a-fA-F]{32}", _raw)
DATABASE_ID = _trovato.group(0) if _trovato else _raw          # accetta anche il link intero
DRY_RUN = (os.getenv("DRY_RUN") or "true").strip().lower() != "false"
DATA_INIZIO = (os.getenv("DATA_INIZIO") or "2025-01-01").strip()
CARTELLA_LOCALE = (os.getenv("CARTELLA_LOCALE") or "fonte/event_data/IWF").strip()


def pulisci_filtro(testo):
    """Toglie da SOLO_GARA il nome del campo scritto per errore ('solo_gara = 700' -> '700'),
    come per il taekwondo (scheda 61 §3.6)."""
    t = (testo or "").strip().strip('"\'')
    t = re.sub(r"^\s*solo_gara\s*[:=]\s*", "", t, flags=re.IGNORECASE)
    return t.strip().strip('"\'')


SOLO_GARA = pulisci_filtro(os.getenv("SOLO_GARA"))
ID_MINIMO = 600                     # le gare dal 2025 hanno event_id da 617 in su: si legge qualche file in piu'

ATHLETES_DB = "2c5f48c9aad9801089f8f7fbcddf5988"        # Athletes (OlympicHUB): solo lettura
NOTION_HEADERS = {"Authorization": f"Bearer {NOTION_TOKEN}", "Notion-Version": "2022-06-28",
                  "Content-Type": "application/json"}
IWF_GARA = "https://iwf.sport/results/results-by-events/?event_id={id}"
CARTELLA_OUT = "rapporto"
LIMITE_MINUTI = 330                 # il workflow ha 350 minuti: ci si ferma prima e si riprende al lancio dopo
PAUSA_SCRITTURA = 0.35              # secondi tra una scrittura e l'altra (limite dell'API Notion)

# Nomi ESATTI delle colonne del database (scheda 73 §7): lo script controlla che ci siano tutte.
COLONNE = {"Atleta": "title", "NOC": "rich_text", "Gender": "select", "Fascia": "select", "Categoria": "select",
           "Posizione": "number", "Peso corporeo": "number", "Strappo": "number", "Slancio": "number",
           "Totale": "number", "Tentativi": "rich_text", "Torneo": "select", "Livello": "select", "Data": "date",
           "Fonte": "url", "ID univoco": "rich_text"}

# ------------------------------------------------------------------ livello della gara (dal nome)
# Vale la PRIMA regola che corrisponde. Le youth si scartano prima.
REGOLE_LIVELLO = [
    (["olympic games"], "Giochi Olimpici"),
    (["qualifier"], "Qualificazione olimpica"),
    (["world cup"], "Coppa del Mondo"),
    (["world junior championships", "world championships"], "Campionati del Mondo"),
    (["grand prix"], "Grand Prix"),
    (["commonwealth games", "asian games", "mediterranean games", "pan american games", "pan-american games",
      "african games", "pacific games", "solidarity games", "sea games", "southeast asian games",
      "central american", "south american games", "bolivarian games", "european games"], "Giochi multisport"),
    (["commonwealth"], "Campionati del Commonwealth"),
    (["european", "asian", "african", "pan-american", "pan american", "oceania", "south american"],
     "Campionati continentali"),
]
LIVELLO_ALTRO = "Altra gara IWF"            # livello non riconosciuto: la gara NON si scrive (decisione 8/12/2026)
# Gare escluse per nome (decisione di Gualtiero, 8/12/2026). Si controllano prima del livello.
ESCLUSE_PER_NOME = ["universal weightlifting cup", "mini games"]


def fascia_eta(nome):
    n = nome.lower()
    if "youth" in n:
        return "Youth"
    if "junior" in n:
        return "Junior"
    return "Senior"


def livello(nome):
    n = nome.lower()
    for parole_chiave, liv in REGOLE_LIVELLO:
        if any(p in n for p in parole_chiave):
            return liv
    return LIVELLO_ALTRO


# ------------------------------------------------------------------ piccoli aiuti
def parole(nome):
    """'MASSIDDA Sergio' e 'Sergio MASSIDDA' -> {'massidda', 'sergio'} (minuscolo, senza accenti e segni)."""
    s = unicodedata.normalize("NFKD", nome or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return frozenset(t for t in re.split(r"[^a-z0-9]+", s) if t)


def numero(testo):
    """'125' -> 125 · '-130' (nulla) -> -130 · '0' (non tentata) -> 0 · '' -> None."""
    t = (testo or "").strip()
    if not t:
        return None
    try:
        v = float(t)
        return int(v) if v == int(v) else v
    except ValueError:
        return None


def pulisci_categoria(testo):
    """'102\\t kg Men' -> ('Men', '102', 'Men 102kg'); None se il testo non si capisce."""
    t = re.sub(r"\s+", " ", testo or "").strip()
    m = re.match(r"^(\+?\d+)\s*kg\s+(Men|Women)$", t, re.IGNORECASE)
    if not m:
        return None
    genere = "Men" if m.group(2).lower() == "men" else "Women"
    return genere, m.group(1), f"{genere} {m.group(1)}kg"


def tentativi(r):
    """Testo dei tentativi: 'S 125 · ✗130 · 130 – C 165 · ✗174 · 174' (✗ = nulla, — = non tentata)."""
    def uno(v):
        if v is None or v == 0:
            return "—"
        return f"✗{abs(v)}" if v < 0 else str(v)
    return f"S {uno(r['s1'])} · {uno(r['s2'])} · {uno(r['s3'])} – C {uno(r['c1'])} · {uno(r['c2'])} · {uno(r['c3'])}"


def leggi_date_gare():
    """date_gare.txt -> {event_id: 'AAAA-MM-GG'} (ultimo giorno di ogni gara)."""
    date_fine = {}
    if not os.path.exists("date_gare.txt"):
        return date_fine
    with open("date_gare.txt", encoding="utf-8") as f:
        for riga in f:
            riga = riga.strip()
            if not riga or riga.startswith("#"):
                continue
            parti = [p.strip() for p in riga.split(";")]
            if len(parti) >= 2 and parti[0].isdigit() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parti[1]):
                date_fine[int(parti[0])] = parti[1]
    return date_fine


def nome_torneo(nome, data_fine):
    """Nome della gara per il select 'Torneo': senza virgole e con l'anno ('European Championships 2025')."""
    t = re.sub(r"\s+", " ", nome.replace(",", " ")).strip()
    if not re.search(r"\b(19|20)\d{2}\b", t):
        t = f"{t} {data_fine[:4]}"
    return t[:100]


# ------------------------------------------------------------------ lettura di una gara
def elabora(event_id, testo, anomalie):
    """Righe di una gara con categoria sistemata e posizione calcolata."""
    righe = []
    for r in csv.DictReader(io.StringIO(testo)):
        cat = pulisci_categoria(r.get("category", ""))
        if not cat:
            anomalie.append(f"gara {event_id}: categoria non riconosciuta {r.get('category')!r} "
                            f"({r.get('lifter_name')}): riga scartata")
            continue
        righe.append({
            "event_id": event_id, "gara": (r.get("event") or "").strip(), "data_fonte": (r.get("date") or "").strip(),
            "genere": cat[0], "categoria": cat[2],
            "atleta": re.sub(r"\s+", " ", r.get("lifter_name") or "").strip(),
            "peso_corporeo": numero(r.get("bodyweight")),
            "s1": numero(r.get("snatch_1")), "s2": numero(r.get("snatch_2")), "s3": numero(r.get("snatch_3")),
            "c1": numero(r.get("cj_1")), "c2": numero(r.get("cj_2")), "c3": numero(r.get("cj_3")),
            "strappo": numero(r.get("best_snatch")) or 0, "slancio": numero(r.get("best_cj")) or 0,
            "totale": numero(r.get("total")) or 0,
        })
    per_cat = collections.defaultdict(list)
    for r in righe:
        per_cat[r["categoria"]].append(r)
    for cat, lista in per_cat.items():
        # Regola IWF a pari Totale: passa chi lo ha raggiunto per primo = chi ha lo slancio piu' leggero
        # (il peso sul bilanciere sale sempre). Con slancio uguale: stessa posizione (ex aequo).
        validi = sorted((r for r in lista if r["totale"] > 0), key=lambda r: (-r["totale"], r["slancio"]))
        pos = 0
        for i, r in enumerate(validi):
            prec = validi[i - 1] if i else None
            if prec and (r["totale"], r["slancio"]) == (prec["totale"], prec["slancio"]):
                anomalie.append(f"gara {event_id} {cat}: ex aequo al {pos}º posto tra {prec['atleta']} e "
                                f"{r['atleta']} (stesso Totale e stesso slancio)")
            else:
                pos = i + 1
            r["posizione"] = pos
        for r in lista:
            r.setdefault("posizione", None)
        for r in validi:
            if r["strappo"] + r["slancio"] != r["totale"]:
                anomalie.append(f"gara {event_id} {cat} {r['atleta']}: strappo + slancio diverso dal Totale")
    return righe


# ------------------------------------------------------------------ Notion
def notion(metodo, percorso, **kwargs):
    """Chiamata all'API Notion con nuovi tentativi se Notion e' sovraccarico (429) o in errore (5xx)."""
    r = None
    for tentativo in range(6):
        try:
            r = requests.request(metodo, "https://api.notion.com/v1" + percorso, headers=NOTION_HEADERS,
                                 timeout=60, **kwargs)
        except requests.RequestException:
            time.sleep(3 + tentativo * 2)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(float(r.headers.get("Retry-After", 2)) + tentativo)
            continue
        break
    if r is None:
        raise RuntimeError(f"Notion non raggiungibile ({percorso})")
    if not r.ok:
        raise RuntimeError(f"Notion ha risposto {r.status_code}: {r.text[:300]}")
    return r.json()


def testo_prop(prop):
    t = prop.get("type")
    v = prop.get(t)
    if t in ("title", "rich_text"):
        return "".join(x.get("plain_text", "") for x in v or [])
    if t == "select":
        return v["name"] if v else ""
    if t == "multi_select":
        return "|".join(x["name"] for x in v or [])
    return ""


def interroga_tutto(db_id, filtro=None, proprieta=None):
    """Tutte le righe di una ricerca (a blocchi di 100). Si ferma se arriva al limite delle 10.000 righe."""
    righe, cursore = [], None
    while True:
        corpo = {"page_size": 100}
        if filtro:
            corpo["filter"] = filtro
        if cursore:
            corpo["start_cursor"] = cursore
        q = "".join(f"&filter_properties={p}" for p in (proprieta or []))
        res = notion("POST", f"/databases/{db_id}/query" + ("?" + q[1:] if q else ""), json=corpo)
        righe.extend(res["results"])
        if len(righe) >= 9900:
            raise RuntimeError("una ricerca in Notion e' arrivata al limite di 10.000 righe: dividere la lettura "
                               "(regola 11 del README)")
        if not res.get("has_more"):
            return righe
        cursore = res["next_cursor"]


def controlla_colonne():
    """Controlla che il database abbia tutte le colonne con il nome e il tipo giusti."""
    props = notion("GET", f"/databases/{DATABASE_ID}")["properties"]
    mancano = [f"{n} ({t})" for n, t in COLONNE.items() if n not in props or props[n]["type"] != t]
    if mancano:
        raise RuntimeError("nel database mancano (o hanno un tipo diverso) queste colonne: " + ", ".join(mancano))


def leggi_id_gia_scritti():
    """ID univoco gia' presenti, letti a pezzi (Fascia x Gender + righe senza Fascia) per il limite delle 10.000."""
    ids = set()
    blocchi = [{"and": [{"property": "Fascia", "select": {"equals": f}},
                        {"property": "Gender", "select": {"equals": g}}]}
               for f in ("Senior", "Junior") for g in ("Men", "Women")]
    blocchi.append({"property": "Fascia", "select": {"is_empty": True}})
    for filtro in blocchi:
        for p in interroga_tutto(DATABASE_ID, filtro):
            v = testo_prop(p["properties"].get("ID univoco", {}))
            if v:
                ids.add(v)
    return ids


def leggi_athletes(avvisi):
    """Pesisti di Athletes -> indice {(genere o None, parole del nome): set di NOC}. Solo lettura."""
    indice = collections.defaultdict(set)
    try:
        pagine = interroga_tutto(ATHLETES_DB, {"property": "Sport", "select": {"equals": "Weightlifting"}})
    except RuntimeError as e:
        avvisi.append(f"Athletes non leggibile ({e}): tutti i NOC restano vuoti")
        return indice, 0
    for p in pagine:
        pr = p["properties"]
        titolo = next((v for v in pr.values() if v.get("type") == "title"), None)
        nome = testo_prop(titolo) if titolo else ""
        nome = re.sub(r"[^\w\s'\-]", " ", nome)              # toglie emoji e apici (⁰¹², ⛔️, 🧪)
        noc = "".join(c for c in testo_prop(pr.get("NOC", {})) if c.isascii() and c.isalpha()).upper()
        disc = testo_prop(pr.get("Disciplina", {})).lower()
        genere = "Women" if "women" in disc else ("Men" if "men" in disc else None)
        if parole(nome) and noc:
            indice[(genere, parole(nome))].add(noc)
    return indice, len(pagine)


def trova_noc(indice, genere, atleta):
    """NOC di un atleta: (noc, metodo). metodo = 'esatto', 'parziale', 'ambiguo' o '' (non trovato)."""
    chiave = parole(atleta)
    # 1) stesse parole del nome, stesso genere (o genere non indicato in Athletes)
    trovati = indice.get((genere, chiave), set()) | indice.get((None, chiave), set())
    if len(trovati) == 1:
        return next(iter(trovati)), "esatto"
    if len(trovati) > 1:
        return "", "ambiguo"
    # 2) un nome contenuto nell'altro (es. secondo nome in piu'), con almeno 2 parole in comune: solo se unico
    candidati = set()
    for (g, parole_a), nocs in indice.items():
        if g not in (genere, None):
            continue
        piccolo, grande = sorted((chiave, parole_a), key=len)
        if len(piccolo) >= 2 and piccolo < grande:
            candidati |= {(noc, parole_a) for noc in nocs}
    if len({c[0] for c in candidati}) == 1 and len({c[1] for c in candidati}) == 1:
        return next(iter(candidati))[0], "parziale"
    if candidati:
        return "", "ambiguo"
    return "", ""


def proprieta_notion(r):
    """Riga -> proprieta' Notion (nomi ESATTI della scheda 73)."""
    def testo(v):
        return {"rich_text": [{"text": {"content": v[:2000]}}] if v else []}

    def num(v):
        return {"number": v if v not in (None, 0) else None}
    return {
        "Atleta": {"title": [{"text": {"content": r["atleta"][:2000]}}]},
        "NOC": testo(r["noc"]),
        "Gender": {"select": {"name": r["genere"]}},
        "Fascia": {"select": {"name": r["fascia"]}},
        "Categoria": {"select": {"name": r["categoria"]}},
        "Posizione": {"number": r["posizione"]},
        "Peso corporeo": num(r["peso_corporeo"]),
        "Strappo": num(r["strappo"]),
        "Slancio": num(r["slancio"]),
        "Totale": num(r["totale"]),
        "Tentativi": testo(r["tentativi"]),
        "Torneo": {"select": {"name": r["torneo"]}},
        "Livello": {"select": {"name": r["livello"]}},
        "Data": {"date": {"start": r["data"]}},
        "Fonte": {"url": IWF_GARA.format(id=r["event_id"])},
        "ID univoco": testo(r["id_univoco"]),
    }


# ------------------------------------------------------------------ programma principale
def main():
    inizio = time.time()
    os.makedirs(CARTELLA_OUT, exist_ok=True)
    log = []

    def scrivi(t=""):
        print(t, flush=True)
        log.append(t)

    scrivi(f"Agente Weightlifting risultati {VERSIONE} · {'PROVA (dry_run): nessuna scrittura' if DRY_RUN else 'LANCIO VERO'}"
           f" · gare dal {DATA_INIZIO}" + (f" · solo la gara: {SOLO_GARA!r}" if SOLO_GARA else ""))
    if not os.path.isdir(CARTELLA_LOCALE):
        raise RuntimeError(f"cartella della fonte non trovata: {CARTELLA_LOCALE}")
    if not NOTION_TOKEN or len(DATABASE_ID) != 32:
        if DRY_RUN:
            scrivi("ATTENZIONE: NOTION_TOKEN o NOTION_DATABASE_ID mancanti: prova senza Notion (NOC vuoti).")
        else:
            raise RuntimeError("mancano NOTION_TOKEN o NOTION_DATABASE_ID (Secrets del repository)")
    usa_notion = bool(NOTION_TOKEN and len(DATABASE_ID) == 32)

    date_fine = leggi_date_gare()
    avvisi, anomalie = [], []
    ids = sorted(int(n[:-4]) for n in os.listdir(CARTELLA_LOCALE) if re.fullmatch(r"\d+\.csv", n))
    ids = [i for i in ids if i >= ID_MINIMO]

    # ---------------- 1. gare e righe
    gare, tutte = [], []
    for event_id in ids:
        with open(os.path.join(CARTELLA_LOCALE, f"{event_id}.csv"), encoding="utf-8-sig") as f:
            testo = f.read()
        anomalie_gara = []
        righe = elabora(event_id, testo, anomalie_gara)
        if not righe:
            continue
        nome = righe[0]["gara"]
        data = date_fine.get(event_id) or righe[0]["data_fonte"]
        fascia, liv = fascia_eta(nome), livello(nome)
        if data < DATA_INIZIO:
            continue                                  # gara vecchia: non si elenca nemmeno
        if SOLO_GARA and SOLO_GARA != str(event_id) and SOLO_GARA.lower() not in nome.lower():
            continue
        if fascia == "Youth":
            esito = "scartata: youth"
        elif any(p in nome.lower() for p in ESCLUSE_PER_NOME):
            esito = "scartata: esclusa per decisione"
        elif liv == LIVELLO_ALTRO:
            esito = "scartata: livello non riconosciuto [DA DECIDERE]"
        else:
            esito = "tenuta"
        if esito == "tenuta" and event_id not in date_fine:
            avvisi.append(f"gara {event_id} ({nome}): ultimo giorno non in date_gare.txt, usata la data della fonte "
                          f"{data} [DA VERIFICARE]")
        torneo = nome_torneo(nome, data)
        gare.append({"event_id": event_id, "nome": torneo, "data": data, "fascia": fascia, "livello": liv,
                     "righe": len(righe), "esito": esito})
        if esito != "tenuta":
            continue
        anomalie.extend(anomalie_gara)
        for r in righe:
            r.update(fascia=fascia, livello=liv, torneo=torneo, data=data, tentativi=tentativi(r),
                     id_univoco=f"iwf-{event_id}|{r['categoria']}|{r['atleta']}")
        tutte.extend(righe)
    tenute = [g for g in gare if g["esito"] == "tenuta"]
    scrivi(f"Gare tenute: {len(tenute)} · righe: {len(tutte)}")

    # ---------------- 2. NOC da Athletes
    metodi = collections.Counter()
    ambigui = set()
    if usa_notion:
        indice, n_athletes = leggi_athletes(avvisi)
        scrivi(f"Athletes: {n_athletes} pesisti letti (Sport = Weightlifting)")
    else:
        indice = {}
    for r in tutte:
        r["noc"], metodo = trova_noc(indice, r["genere"], r["atleta"]) if indice else ("", "")
        metodi[metodo or "non trovato"] += 1
        if metodo == "ambiguo":
            ambigui.add(f"{r['atleta']} ({r['genere']})")

    # ---------------- 3. righe nuove e scrittura
    gia = set()
    if usa_notion:
        controlla_colonne()
        gia = leggi_id_gia_scritti()
        scrivi(f"Righe gia' in Notion: {len(gia)}")
    visti, nuove = set(), []
    for r in tutte:
        if r["id_univoco"] in gia:
            r["esito"] = "gia' in Notion"
        elif r["id_univoco"] in visti:
            r["esito"] = "ripetuta nel lancio"
        else:
            r["esito"] = "nuova"
            nuove.append(r)
        visti.add(r["id_univoco"])
    scritte = errori = 0
    fermato = False
    if not DRY_RUN:
        for r in nuove:
            if (time.time() - inizio) / 60 > LIMITE_MINUTI:
                fermato = True
                break
            try:
                notion("POST", "/pages", json={"parent": {"database_id": DATABASE_ID},
                                               "properties": proprieta_notion(r)})
                r["esito"] = "scritta"
                scritte += 1
                if scritte % 200 == 0:
                    print(f"  ... scritte {scritte} righe", flush=True)
            except RuntimeError as e:
                errori += 1
                r["esito"] = "errore"
                avvisi.append(f"errore Notion su {r['id_univoco']}: {e}")
            time.sleep(PAUSA_SCRITTURA)

    # ---------------- 4. rapporto
    scrivi()
    scrivi("GARE TENUTE (una riga per gara: righe · con Totale · righe nuove)")
    for g in sorted(tenute, key=lambda g: g["data"]):
        rg = [r for r in tutte if r["event_id"] == g["event_id"]]
        scrivi(f"  {g['data']} | id {g['event_id']} | {g['fascia']:<6} | {g['livello']:<27} | {g['nome'][:45]:<45} | "
               f"{len(rg):>3} righe · {sum(r['totale'] > 0 for r in rg):>3} con Totale · "
               f"{sum(r['esito'] in ('nuova', 'scritta') for r in rg):>3} nuove")
    scartate = [g for g in gare if g["esito"] != "tenuta"]
    scrivi(f"\nGare scartate: {len(scartate)}")
    for g in sorted(scartate, key=lambda g: g["data"]):
        scrivi(f"  {g['data']} | id {g['event_id']} | {g['nome']} ({g['righe']} righe) -> {g['esito']}")
    scrivi("\nRighe per livello e fascia:")
    for (liv, fa), n in sorted(collections.Counter((r["livello"], r["fascia"]) for r in tutte).items()):
        scrivi(f"  {liv:<27} {fa:<6} {n:>5}")
    scrivi(f"\nNOC da Athletes: esatto {metodi['esatto']} · parziale {metodi['parziale']} · ambiguo {metodi['ambiguo']}"
           f" · non trovato {metodi['non trovato']} (righe)")
    con_noc = {(r["genere"], r["atleta"]) for r in tutte if r["noc"]}
    scrivi(f"Atleti con NOC: {len(con_noc)} su {len({(r['genere'], r['atleta']) for r in tutte})}")
    if ambigui:
        scrivi("Nomi ambigui (NOC lasciato vuoto): " + ", ".join(sorted(ambigui)[:40]))
    ita = sorted((r for r in tutte if r["noc"] == "ITA" and r["posizione"]), key=lambda r: (r["posizione"], r["data"]))
    scrivi(f"Righe italiane: {sum(r['noc'] == 'ITA' for r in tutte)} · migliori piazzamenti:")
    for r in ita[:12]:
        scrivi(f"  {r['posizione']}º {r['atleta']} · {r['categoria']} · {r['torneo']} ({r['totale']} kg)")
    ripetuti = sum(n > 1 for n in collections.Counter(r["id_univoco"] for r in tutte).values())
    scrivi(f"\nID univoci ripetuti nel lancio: {ripetuti} (deve essere 0)")
    gia_n = sum(r["esito"] == "gia' in Notion" for r in tutte)
    scrivi(f"Righe: totale {len(tutte)} · gia' in Notion {gia_n} · nuove {len(nuove)} · scritte {scritte}"
           f" · errori Notion {errori}")
    if fermato:
        scrivi(f"ATTENZIONE: raggiunto il limite di {LIMITE_MINUTI} minuti: le righe mancanti si scrivono al lancio dopo.")
    scrivi(f"\nAVVISI ({len(avvisi)}):")
    for a in avvisi[:100]:
        scrivi("  " + a)
    scrivi(f"\nANOMALIE della fonte ({len(anomalie)}):")
    for a in anomalie[:100]:
        scrivi("  " + a)
    scrivi(f"\nDurata: {(time.time() - inizio) / 60:.1f} minuti. "
           + ("Prova: nulla e' stato scritto su Notion." if DRY_RUN else "Lancio vero concluso."))

    with open(os.path.join(CARTELLA_OUT, "rapporto_weightlifting.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(log) + "\n")
    campi = ["esito", "id_univoco", "data", "event_id", "torneo", "fascia", "livello", "genere", "categoria",
             "posizione", "atleta", "noc", "peso_corporeo", "strappo", "slancio", "totale", "tentativi"]
    with open(os.path.join(CARTELLA_OUT, "prova_weightlifting.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=campi, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(tutte, key=lambda r: (r["data"], r["event_id"], r["categoria"], r["posizione"] or 999)))
    if errori:
        sys.exit(1)                                   # lancio rosso su GitHub se Notion ha dato errori


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        print(f"ERRORE: {e}", flush=True)
        sys.exit(1)
