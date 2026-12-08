"""Sonda dei risultati del sollevamento pesi (sessione 1 del progetto LA28) - versione 0.1

COSA FA (solo lettura: NON scrive nulla su Notion)
 1. Prova a leggere la pagina dei risultati del sito IWF con UNA sola richiesta normale e annota la risposta
    (il sito e' protetto da Cloudflare: se risponde 403 la sonda lo scrive e va avanti, senza aggirare il blocco).
 2. Legge i risultati IWF dal progetto open source OpenWeightlifting (dati di pubblico dominio, su GitHub):
    un file CSV per gara, nella cartella event_data/IWF; il nome del file e' l'event_id del sito IWF.
 3. Tiene le gare dal DATA_INIZIO (1/1/2025), solo SENIOR e JUNIOR (le gare youth sono scartate).
 4. Riconosce il livello della gara dal nome (Mondiali, continentali, Giochi multisport...),
    sistema i nomi delle categorie e calcola la posizione in classifica di ogni atleta.
 5. Scrive tre file per il controllo (nella cartella "rapporto/", scaricabile da GitHub Artifacts):
      - rapporto_weightlifting.txt  conteggi per gara, per livello, per categoria e anomalie;
      - prova_weightlifting.csv     una riga per atleta e per gara (punto e virgola, per Excel);
      - gare_weightlifting.csv      elenco delle gare trovate, tenute e scartate.

VARIABILI (si impostano dal workflow; tutte facoltative)
  DATA_INIZIO       prima data da leggere, formato AAAA-MM-GG (predefinito 2025-01-01)
  ID_MINIMO         event_id IWF da cui iniziare a leggere i file (predefinito 600: le gare del 2025 hanno
                    id da 617 in su; si legge qualche file in piu' e poi si filtra per data)
  CARTELLA_LOCALE   cartella con i CSV gia' scaricati (il workflow la prepara con git; se e' vuota
                    lo script scarica i file uno per uno da GitHub)
  RAMO_FONTE        ramo del repository OpenWeightlifting (predefinito "development")
  GITHUB_TOKEN      se c'e' (su GitHub Actions c'e' sempre) evita il limite di 60 chiamate all'ora dell'API
  PROVA_SITO_IWF    "true" (predefinito) = una richiesta al sito IWF per annotare se risponde; "false" = no
"""
import collections
import csv
import io
import os
import re
import sys
import time

import requests

VERSIONE = "0.1"

# ------------------------------------------------------------------ configurazione
DATA_INIZIO = (os.getenv("DATA_INIZIO") or "2025-01-01").strip()
ID_MINIMO = int((os.getenv("ID_MINIMO") or "600").strip())
CARTELLA_LOCALE = (os.getenv("CARTELLA_LOCALE") or "").strip()
GITHUB_TOKEN = (os.getenv("GITHUB_TOKEN") or "").strip()

# indirizzi della fonte OpenWeightlifting (repository pubblico euanwm/OpenWeightlifting)
# ATTENZIONE: il ramo principale del repository si chiama "development" (non "main"), verificato l'8/12/2026
RAMO = (os.getenv("RAMO_FONTE") or "development").strip()
API_ELENCO = f"https://api.github.com/repos/euanwm/OpenWeightlifting/contents/event_data/IWF?ref={RAMO}"
RAW_FILE = "https://raw.githubusercontent.com/euanwm/OpenWeightlifting/" + RAMO + "/event_data/IWF/{id}.csv"
# pagina del sito IWF indicata da Gualtiero (si prova una sola volta) e pagina della singola gara
IWF_ELENCO = "https://iwf.sport/results/results-by-events/?event_type=all&event_age=all&event_nation=all"
IWF_GARA = "https://iwf.sport/results/results-by-events/?event_id={id}"

CARTELLA_OUT = "rapporto"
PAUSA = 0.3          # secondi tra un download e l'altro (cortesia verso GitHub)

# ------------------------------------------------------------------ livello della gara (dal nome)
# Ogni regola: (parole da cercare nel nome, livello). Vale la PRIMA regola che corrisponde.
# Le gare youth si scartano prima (vedi fascia_eta).
REGOLE_LIVELLO = [
    (["olympic games"], "Giochi Olimpici"),
    (["qualifier"], "Qualificazione olimpica"),
    (["world cup"], "Coppa del Mondo"),
    (["world junior championships"], "Campionati del Mondo"),      # la fascia (Junior) distingue i due Mondiali
    (["world championships"], "Campionati del Mondo"),
    (["grand prix"], "Grand Prix"),
    (["commonwealth games", "asian games", "mediterranean games", "pan american games", "pan-american games",
      "african games", "pacific games", "mini games", "solidarity games", "sea games", "southeast asian games",
      "central american", "south american games", "bolivarian games", "european games"], "Giochi multisport"),
    (["european", "asian", "african", "pan-american", "pan american", "oceania", "south american"],
     "Campionati continentali"),
    (["commonwealth"], "Campionati del Commonwealth"),
]
LIVELLO_ALTRO = "Altra gara IWF"


def fascia_eta(nome):
    """'Senior', 'Junior' oppure 'Youth' dal nome della gara (in OpenWeightlifting non c'e' un campo apposito)."""
    n = nome.lower()
    if "youth" in n:            # comprende "Youth Games" e "Youth Olympic Games"
        return "Youth"
    if "junior" in n:
        return "Junior"
    return "Senior"


def livello(nome):
    n = nome.lower()
    for parole, liv in REGOLE_LIVELLO:
        if any(p in n for p in parole):
            return liv
    return LIVELLO_ALTRO


# ------------------------------------------------------------------ categorie di peso
# Tre sistemi di categorie si susseguono nel periodo (verificato l'8/12/2026 sui dati):
#   A) 2018-2025 (fino ad aprile-maggio 2025): uomini 55..109,+109 · donne 45..87,+87
#   B) IWF da giugno 2025: uomini 60,65,71,79,88,94,110,+110 · donne 48,53,58,63,69,77,86,+86
#   C) dai Mondiali di Ningbo 2026: uomini 60,65,70,75,85,95,110,+110 · donne 49,53,57,61,69,77,86,+86
SISTEMA_C_UOMINI = {"60", "65", "70", "75", "85", "95", "110", "+110"}
SISTEMA_C_DONNE = {"49", "53", "57", "61", "69", "77", "86", "+86"}
SISTEMA_B_UOMINI = {"60", "65", "71", "79", "88", "94", "110", "+110"}
SISTEMA_B_DONNE = {"48", "53", "58", "63", "69", "77", "86", "+86"}


def pulisci_categoria(testo):
    """'102\\t kg Men' -> ('Men', '102', 'Men 102kg'). Restituisce None se il testo non si capisce."""
    t = re.sub(r"\s+", " ", testo or "").strip()           # toglie tabulazioni e spazi doppi
    m = re.match(r"^(\+?\d+)\s*kg\s+(Men|Women)$", t, re.IGNORECASE)
    if not m:
        return None
    genere = "Men" if m.group(2).lower() == "men" else "Women"
    return genere, m.group(1), f"{genere} {m.group(1)}kg"


def sistema_categorie(genere, pesi):
    """Riconosce il sistema di categorie usato in una gara (A, B, C oppure '?')."""
    c = SISTEMA_C_UOMINI if genere == "Men" else SISTEMA_C_DONNE
    b = SISTEMA_B_UOMINI if genere == "Men" else SISTEMA_B_DONNE
    if pesi <= c and pesi - b:
        return "C (LA28)"
    if pesi <= b:
        return "B (IWF 2025)"
    if any(p in pesi for p in ("61", "67", "73", "81", "89", "96", "102", "109", "45", "55", "59", "64", "71", "76",
                                "87")) and not pesi & {"79", "88", "94", "58", "63"}:
        return "A (2018-2025)"
    return "?"


# ------------------------------------------------------------------ lettura della fonte
def intestazioni():
    h = {"User-Agent": "agente-weightlifting-risultati (progetto LA28, sola lettura)"}
    if GITHUB_TOKEN:
        h["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return h


def scarica(url, tentativi=4):
    """Scarica un indirizzo con nuovi tentativi in caso di errore temporaneo."""
    ultimo = None
    for i in range(tentativi):
        try:
            r = requests.get(url, headers=intestazioni(), timeout=60)
            if r.status_code in (429, 500, 502, 503, 504):
                ultimo = f"risposta {r.status_code}"
                time.sleep(3 * (i + 1))
                continue
            return r
        except requests.RequestException as e:
            ultimo = str(e)
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url}: impossibile scaricare ({ultimo})")


def elenco_id():
    """Elenco degli event_id disponibili (numeri), letto dalla cartella locale o da GitHub."""
    if CARTELLA_LOCALE:
        nomi = os.listdir(CARTELLA_LOCALE)
    else:
        r = scarica(API_ELENCO)
        if r.status_code != 200:
            raise RuntimeError(f"elenco dei file di OpenWeightlifting non leggibile: risposta {r.status_code}")
        nomi = [x["name"] for x in r.json()]
    return sorted(int(n[:-4]) for n in nomi if re.fullmatch(r"\d+\.csv", n))


def leggi_gara(event_id):
    """Testo CSV di una gara."""
    if CARTELLA_LOCALE:
        with open(os.path.join(CARTELLA_LOCALE, f"{event_id}.csv"), encoding="utf-8") as f:
            return f.read()
    r = scarica(RAW_FILE.format(id=event_id))
    if r.status_code != 200:
        raise RuntimeError(f"gara {event_id}: risposta {r.status_code}")
    time.sleep(PAUSA)
    return r.content.decode("utf-8-sig")


def prova_sito_iwf():
    """UNA richiesta normale al sito IWF, solo per annotare se risponde (nessun tentativo di superare la verifica)."""
    try:
        r = requests.get(IWF_ELENCO, timeout=30, headers={"User-Agent": "Mozilla/5.0 (agente LA28, sola lettura)"})
        cloudflare = "cf-ray" in {k.lower() for k in r.headers} or "cloudflare" in r.headers.get("server", "").lower()
        verifica = r.status_code == 403 or "challenge" in r.text[:5000].lower()
        return f"risposta {r.status_code}, {len(r.text)} caratteri" + \
               (", Cloudflare" if cloudflare else "") + (", pagina di verifica anti-robot" if verifica else "")
    except requests.RequestException as e:
        return f"non raggiungibile ({e.__class__.__name__})"


# ------------------------------------------------------------------ elaborazione di una gara
def numero(testo):
    """'125' -> 125 · '-130' (alzata nulla) -> -130 · '' -> None. Le alzate nulle restano negative."""
    t = (testo or "").strip()
    if not t:
        return None
    try:
        v = float(t)
        return int(v) if v == int(v) else v
    except ValueError:
        return None


def elabora(event_id, testo, anomalie):
    """Righe di una gara, con la posizione calcolata in ogni categoria."""
    righe, anomalie_viste = [], set()
    for r in csv.DictReader(io.StringIO(testo)):
        cat = pulisci_categoria(r.get("category", ""))
        if not cat:
            anomalie.append(f"gara {event_id}: categoria non riconosciuta '{r.get('category')}' "
                            f"({r.get('lifter_name')}): riga scartata")
            continue
        if "\t" in (r.get("category") or "") and f"tab|{cat[2]}" not in anomalie_viste:
            anomalie_viste.add(f"tab|{cat[2]}")     # un solo avviso per categoria
            anomalie.append(f"gara {event_id}: categoria scritta con una tabulazione {r['category']!r} -> {cat[2]} "
                            f"(sistemata)")
        totale = numero(r.get("total")) or 0
        righe.append({
            "event_id": event_id, "gara": (r.get("event") or "").strip(), "data": (r.get("date") or "").strip(),
            "genere": cat[0], "peso_cat": cat[1], "categoria": cat[2],
            "atleta": re.sub(r"\s+", " ", r.get("lifter_name") or "").strip(),
            "peso_corporeo": numero(r.get("bodyweight")),
            "s1": numero(r.get("snatch_1")), "s2": numero(r.get("snatch_2")), "s3": numero(r.get("snatch_3")),
            "c1": numero(r.get("cj_1")), "c2": numero(r.get("cj_2")), "c3": numero(r.get("cj_3")),
            "strappo": numero(r.get("best_snatch")) or 0, "slancio": numero(r.get("best_cj")) or 0,
            "totale": totale,
        })
    # le categorie scritte in due modi diversi ("102 kg" e "102\t kg") vanno unite: posizione calcolata dopo
    per_cat = collections.defaultdict(list)
    for r in righe:
        per_cat[r["categoria"]].append(r)
    for cat, lista in per_cat.items():
        # In classifica solo chi ha un Totale. Regola IWF a pari Totale: passa chi ha raggiunto il Totale PER PRIMO.
        # Il peso sul bilanciere sale sempre, quindi chi ha lo slancio piu' leggero lo ha alzato prima:
        # a pari Totale si ordina per slancio crescente. Se anche lo slancio e' uguale la fonte non basta
        # (servirebbe l'ordine di chiamata): stessa posizione (ex aequo) e avviso [DA VERIFICARE].
        validi = sorted((r for r in lista if r["totale"] > 0), key=lambda r: (-r["totale"], r["slancio"]))
        pos = 0
        for i, r in enumerate(validi):
            prec = validi[i - 1] if i else None
            if prec and (r["totale"], r["slancio"]) == (prec["totale"], prec["slancio"]):
                anomalie.append(f"gara {event_id} {cat}: pari Totale {r['totale']} kg e pari slancio tra "
                                f"{prec['atleta']} e {r['atleta']}: stessa posizione {pos} [DA VERIFICARE]")
            else:
                if prec and r["totale"] == prec["totale"]:
                    anomalie.append(f"gara {event_id} {cat}: pari Totale {r['totale']} kg, {prec['atleta']} davanti a "
                                    f"{r['atleta']} per lo slancio piu' leggero ({prec['slancio']} contro {r['slancio']})")
                pos = i + 1
            r["posizione"] = pos
        for r in lista:
            r.setdefault("posizione", None)       # senza Totale: nessuna posizione (in Notion "NT")
        # controllo: il migliore strappo + il migliore slancio deve fare il Totale
        for r in validi:
            if r["strappo"] + r["slancio"] != r["totale"]:
                anomalie.append(f"gara {event_id} {cat} {r['atleta']}: strappo {r['strappo']} + slancio "
                                f"{r['slancio']} diverso dal Totale {r['totale']}")
    # stesso atleta due volte nella stessa categoria
    doppi = collections.Counter((r["categoria"], r["atleta"].lower()) for r in righe)
    for (cat, nome), n in doppi.items():
        if n > 1:
            anomalie.append(f"gara {event_id} {cat}: {nome} compare {n} volte")
    return righe


# ------------------------------------------------------------------ programma principale
def main():
    os.makedirs(CARTELLA_OUT, exist_ok=True)
    log = []

    def scrivi(testo=""):
        print(testo, flush=True)
        log.append(testo)

    scrivi(f"Sonda weightlifting {VERSIONE} · gare dal {DATA_INIZIO} · fonte OpenWeightlifting "
           f"({'cartella locale ' + CARTELLA_LOCALE if CARTELLA_LOCALE else 'GitHub'})")
    if os.getenv("PROVA_SITO_IWF", "true").strip().lower() == "true":
        scrivi(f"Sito IWF (una richiesta, sola verifica): {prova_sito_iwf()}")

    ids = [i for i in elenco_id() if i >= ID_MINIMO]
    scrivi(f"File di gare IWF da leggere (event_id >= {ID_MINIMO}): {len(ids)}")

    gare, tutte, anomalie = [], [], []
    for event_id in ids:
        testo = leggi_gara(event_id)
        anomalie_gara = []                       # le anomalie si riportano solo per le gare tenute
        righe = elabora(event_id, testo, anomalie_gara)
        if not righe:
            anomalie.append(f"gara {event_id}: file vuoto")
            continue
        nome, data = righe[0]["gara"], righe[0]["data"]
        fascia, liv = fascia_eta(nome), livello(nome)
        if data < DATA_INIZIO:
            esito = "prima della data di inizio"
        elif fascia == "Youth":
            esito = "scartata (youth)"
        else:
            esito = "tenuta"
        uomini = {r["peso_cat"] for r in righe if r["genere"] == "Men"}
        donne = {r["peso_cat"] for r in righe if r["genere"] == "Women"}
        sistema = f"U {sistema_categorie('Men', uomini)} · D {sistema_categorie('Women', donne)}"
        gare.append({"event_id": event_id, "gara": nome, "data": data, "fascia": fascia, "livello": liv,
                     "righe": len(righe), "con_totale": sum(r["totale"] > 0 for r in righe), "esito": esito,
                     "sistema": sistema, "fonte_iwf": IWF_GARA.format(id=event_id)})
        if esito == "tenuta":
            anomalie.extend(anomalie_gara)
            for r in righe:
                r.update(fascia=fascia, livello=liv)
                # chiave anti-doppioni proposta per Notion: gara + categoria + atleta
                r["id_univoco"] = f"iwf-{event_id}|{r['categoria']}|{r['atleta']}"
            tutte.extend(righe)

    tenute = [g for g in gare if g["esito"] == "tenuta"]
    tenute.sort(key=lambda g: g["data"])
    scrivi()
    scrivi(f"GARE TENUTE (senior e junior dal {DATA_INIZIO}): {len(tenute)} · righe {len(tutte)} · "
           f"con Totale {sum(r['totale'] > 0 for r in tutte)} · senza Totale {sum(r['totale'] == 0 for r in tutte)}")
    for g in tenute:
        scrivi(f"  {g['data']} | id {g['event_id']} | {g['fascia']:<6} | {g['livello']:<27} | {g['gara'][:48]:<48} | "
               f"{g['righe']:>3} righe ({g['con_totale']} con Totale) | categorie {g['sistema']}")
    scartate = [g for g in gare if g["esito"] != "tenuta"]
    scrivi(f"\nGare lette ma non tenute: {len(scartate)} "
           f"(youth {sum(g['esito'].startswith('scartata') for g in scartate)}, "
           f"prima del {DATA_INIZIO} {sum(g['esito'].startswith('prima') for g in scartate)})")
    for g in scartate:
        if g["esito"].startswith("scartata"):
            scrivi(f"  {g['data']} | id {g['event_id']} | {g['gara']} ({g['righe']} righe)")

    scrivi("\nRighe per livello e fascia:")
    for (liv, fa), n in sorted(collections.Counter((r["livello"], r["fascia"]) for r in tutte).items()):
        scrivi(f"  {liv:<27} {fa:<6} {n:>5}")
    scrivi("\nRighe per categoria (nome sistemato):")
    for cat, n in sorted(collections.Counter(r["categoria"] for r in tutte).items(),
                         key=lambda x: (x[0].split()[0], int(x[0].split()[1].strip("+kg")), "+" in x[0])):
        scrivi(f"  {cat:<14} {n:>4}")
    atleti = {(r["genere"], r["atleta"].lower()) for r in tutte}
    scrivi(f"\nAtleti diversi (per nome): {len(atleti)}")
    ids_dup = collections.Counter(r["id_univoco"] for r in tutte)
    scrivi(f"ID univoci ripetuti: {sum(n > 1 for n in ids_dup.values())}")
    ita = sorted({r["atleta"] for r in tutte if r["atleta"].upper().startswith(("MASSIDDA", "MAGISTRIS", "SCARANTINO",
                                                                                 "PIZZOLATO", "BORDIGNON"))})
    scrivi(f"Controllo a campione (italiani noti trovati per nome): {', '.join(ita) or 'nessuno'}")

    scrivi(f"\nANOMALIE ({len(anomalie)}):")
    for a in anomalie[:300]:
        scrivi("  " + a)
    if len(anomalie) > 300:
        scrivi(f"  ... e altre {len(anomalie) - 300}")

    scrivi("\nLIMITI DELLA FONTE (da decidere prima di scrivere in Notion):")
    scrivi("  - manca la NAZIONE (NOC) dell'atleta;")
    scrivi("  - manca la DATA DI NASCITA (gli omonimi non si distinguono);")
    scrivi("  - manca la posizione ufficiale: e' calcolata dal Totale (pari Totale = ex aequo);")
    scrivi("  - la data e' una sola per gara (quella d'inizio), non quella della categoria;")
    scrivi("  - alcune gare del calendario IWF potrebbero non esserci (da confrontare con il sito IWF).")

    # ---------------- file per il controllo
    with open(os.path.join(CARTELLA_OUT, "rapporto_weightlifting.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(log) + "\n")
    campi = ["id_univoco", "data", "event_id", "gara", "fascia", "livello", "genere", "categoria", "posizione",
             "atleta", "peso_corporeo", "s1", "s2", "s3", "strappo", "c1", "c2", "c3", "slancio", "totale"]
    with open(os.path.join(CARTELLA_OUT, "prova_weightlifting.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=campi, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(tutte, key=lambda r: (r["data"], r["event_id"], r["categoria"], r["posizione"] or 999)))
    with open(os.path.join(CARTELLA_OUT, "gare_weightlifting.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(gare[0].keys()) if gare else ["event_id"], delimiter=";")
        w.writeheader()
        w.writerows(sorted(gare, key=lambda g: g["data"]))
    scrivi(f"\nFile scritti nella cartella '{CARTELLA_OUT}/'. Nulla e' stato scritto su Notion.")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        print(f"ERRORE: {e}", flush=True)
        sys.exit(1)
