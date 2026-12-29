# LoL LLM Wiki

Knowledge base di League of Legends mantenuta da pipeline Python e interrogata da un agente LLM (Gemini).

```
raw/ (fonti immutabili) -> DuckDB + wiki/facts/ (catalogo) e wiki/knowledge/ (patch) -> ricerca + assistente web
```

Le regole per le LLM sono in [AGENTS.md](AGENTS.md).

## Setup

Prerequisito: [uv](https://docs.astral.sh/uv/) (installa da solo Python 3.13).
Esegui i comandi dalla radice del repository del backend.

```powershell
uv sync                      # crea .venv e installa le dipendenze
if (!(Test-Path .env)) { Copy-Item .env.example .env } # imposta GEMINI_API_KEY solo per Gemini
uv run lolwiki sync-catalog  # catalogo, versione live (realm), modalità League Classic, dati di gioco; nessuna chiave
uv run lolwiki sync-patches  # aggiorna gli indici e compila la patch corrente con Gemini
uv run lolwiki serve         # http://127.0.0.1:8000 ; Ctrl+C per fermare
uv run lolwiki --help
uv run pytest
```

### Come risponde la chat

La chat naviga la wiki invece di ricevere solo i primi risultati di una ricerca. A ogni passo
Gemini sceglie un'azione: `search` (BM25, usato solo per trovare pagine e sezioni), `open` (indice
delle sezioni e link di una pagina), `read` (testo completo delle sezioni scelte), `lookup` (fatti
strutturati del catalogo), `patch_history` (tutte le note di patch su un'entità) oppure `answer`.
Segue i link tra le pagine (es. cronologia del campione → note della patch) e può leggere il contesto
della stessa pagina, come una data in "Patch Highlights". Solo ciò che ha letto diventa citabile.
Le sezioni lunghe sono divise in parti da al massimo 6000 caratteri, ripetendo l'intestazione delle
tabelle: nessun testo viene troncato. Prima di rispondere un controllo verifica se le fonti bastano;
se manca un dato, la navigazione riprende con l'indicazione di cosa cercare. Se il modello prova a
rispondere senza aver letto nulla viene rimandato a leggere (`answer.rejected`, `nothing_read`); se
insiste, vengono lette le sezioni trovate dalle sue ricerche. Limiti: 10 passi, 2 nuovi
tentativi dopo una verifica negativa e circa 200.000 caratteri letti per domanda.

### Log della chat

Ogni domanda stampa eventi JSON nel terminale del backend (stderr), anche con
`uv run lolwiki ask "..."`. Dopo un aggiornamento del codice, riavvia il backend
per caricarlo. Con lo script di avvio, usa la finestra che esegue `lolwiki serve`.

Il campo `request_id` collega domanda e modello (`request.started`), ogni passo con
azione, argomenti e motivazione del modello (`navigation.step`), il risultato del passo
senza testo (`navigation.observation`: pagine trovate, indice, link, errori) e ogni sezione
o fatto letto, con il numero usato nelle citazioni (`retrieval.record`, testo completo).
Gli eventi `llm.started` / `llm.completed` distinguono navigazione (`Step`) e risposta (`Answer`).
`answer.evaluated` riporta l'esito della verifica e il dato mancante; `answer.accepted`
le citazioni usate; `answer.refused` distingue assenza di fonti, evidenze insufficienti dopo
i tentativi e citazioni non valide. `model_reason` è la motivazione dichiarata dal modello,
non una diagnosi verificata. `request.completed` / `request.failed` riportano la durata.

Non viene creato un file di log. Domande e record sono visibili per intero:
non condividere i log se contengono dati riservati. Chiavi API, cronologia completa
e dettagli grezzi delle eccezioni non vengono registrati da queste tracce.

## Roadmap della base

| Fase | Contenuto | Comando | Stato |
|---|---|---|---|
| 0 | Setup, config, CLI, AGENTS.md | `lolwiki info` | completata |
| 1 | Ultime 10 versioni Data Dragon, 10 note Riot e prima voce su Azir | `lolwiki refresh versions` / `lolwiki refresh notes` | completata |
| 2 | Catalogo Data Dragon versionato in DuckDB | `lolwiki sync-catalog`, `lolwiki stats` | pronta |
| 3 | Pagine `wiki/facts/` deterministiche (una per entità + cronologia), ricostruibili offline | `lolwiki build-facts` | pronta |
| 4 | Ricerca BM25 per sezione nella wiki locale | `lolwiki search "Azir soldiers"` | pronta |
| 5 | Assistente Gemini read-only con citazioni | `lolwiki ask "What is Azir's base attack range?"` | pronta |
| 6 | FastAPI + UI inglese, ricerca, lettore, chat | `lolwiki serve` | pronta |
| 7 | Lore di Runeterra, League e universi delle skin, con stato canon/retcon | `lolwiki sync-lore`, `lolwiki compile-lore` | pronta |

L'import conserva i quattro JSON ufficiali per versione e lingua, registrando hash e URL in `sources`,
e il file realm (`realms/euw.json`, regione configurabile con `DDRAGON_REALM`) che indica la versione
Data Dragon attiva sui server live: Riot avverte che l'ultima versione del feed non coincide sempre con
quella del client di una regione.
`catalog` identifica ciascun record con versione, lingua, tipo e ID e conserva tutto il contenuto utile
di Data Dragon (statistiche, abilità con tooltip, costi, gittate, skin, consigli, lore, ricette degli
oggetti…). Il comando importa l'ultima
versione del feed per default. Per il test storico esegui **in sequenza** `uv run lolwiki sync-catalog --limit 10` e `uv run lolwiki sync-patches --limit 10` (scrivono nello stesso DuckDB). Il primo segue il feed Data Dragon, il secondo l'archivio Riot; le due liste non sono abbinate per posizione.

### Struttura della wiki

Ogni entità ha **una sola pagina** con i dati live, invece di una copia per ogni versione importata:

```
wiki/index.md                                 punto di ingresso
wiki/facts/index.md                           modalità ed elenco di campioni, oggetti, rune, incantesimi
wiki/facts/modes/<modalità>/index.md          Landa, ARAM, Arena, League Classic → campioni/oggetti/rune/incantesimi
wiki/facts/champions/Udyr.md                  dati live (Panoramica)
wiki/facts/champions/Udyr/patch-history.md    differenze Data Dragon, valori abilità per patch, link alle patch
wiki/facts/classic/champions/Jade_Udyr.md     dati League Classic (file Data Dragon della modalità)
wiki/knowledge/patches/<patch>.md             note delle patch (sintesi Gemini)
wiki/facts/lore/index.md                      lore: campioni, regioni, razze, storie, universi delle skin, articoli wiki
wiki/facts/lore/champions/ahri.md             biografia Riot con stato canon, fonte e revisione
wiki/facts/lore/legacy/...                    versioni sostituite (retconned)
wiki/knowledge/lore/...                       riassunti Gemini degli stessi documenti
```

La pagina di un campione segue l'impaginazione della League of Legends Wiki (infobox, statistiche base,
abilità, skin, consigli, lore, cronologia, riferimenti), ma **tutti i testi e i numeri** vengono da
Data Dragon e dai dati di gioco: dal sito viene ripresa solo la struttura. Ogni pagina cita il file per campione
(`cdn/<versione>/data/en_US/champion/<Id>.json`), lo snapshot `championFull.json` con SHA-256 e il file realm.

**Valori delle abilità (CommunityDragon).** Data Dragon lascia vuota la maggior parte dei segnaposto dei
tooltip. `uv run lolwiki sync-game-data` (eseguito anche da `sync-catalog`) scarica da CommunityDragon,
progetto della community che estrae i file del client, i dati di gioco della patch live
(`--limit N` per più patch, utile per lo storico): `DataValues` e formule delle abilità e l'art del client.
I valori vengono mostrati per livello con le scalature, es. `6 / 12 / 18 (+ 20% bonus AD)`; ciò che non si
può ricavare con certezza resta `{{ nome }}` ed è segnalato come non disponibile, mai stimato. Lo storico
"Valori abilità" confronta le patch importate (es. Annie R 16.22 → 16.23).

**Modalità.** League Classic usa file Data Dragon propri (`mode/classic/`: campioni `Jade_*`, oggetti con gli
stessi ID di quelli standard ma dati diversi, incantesimi `*_Jade`), salvati con `mode='classic'`. Il frontend
apre queste schede con `?modalita=classic`. Riot pubblica varianti dello stesso oggetto per modalità (es. Mantello
dell'agilità: generico `1018`, ARAM `771018`, League Classic `1018`): in ogni modalità compare solo la variante più
specifica, quindi la generica resta solo nella Landa. Le pagine di oggetti, rune e incantesimi hanno il nome
dell'oggetto (`facts/items/cloak-of-agility.md`, variante ARAM `cloak-of-agility-aram.md`); l'assistente trova
gli oggetti per nome e riceve per ciascuno le modalità in cui è disponibile. Le immagini dei campioni vengono dal client (CommunityDragon) perché
le splash non versionate di Data Dragon sono incoerenti (es. Fiddlesticks); le varianti League Classic dei
campioni rinnovati mostrano la skin "Classic <nome>".

**Tutta la stagione.** `uv run lolwiki sync-catalog --season` importa tutte le versioni Data Dragon della stagione
in corso (16.x per il 2026, l'ultima build di ogni patch); `uv run lolwiki sync-patches --since 2026-01-01`
trova tutti gli articoli delle patch pubblicati da quella data (anche quelli non più nell'archivio Riot, che
ne mostra solo gli ultimi 12) e li compila con Gemini; l'elenco va in `indexes/season-notes.json`.

Le versioni restano in DuckDB e nel testo, non nel percorso: le vecchie cartelle `wiki/facts/<versione>/`
vengono rimosse dal build. `uv run lolwiki rebuild-catalog` rideriva i fatti da `raw/` senza rete
(utile dopo una modifica della pipeline); `uv run lolwiki sync-realm` aggiorna solo la versione live.
La ricerca e il lettore funzionano offline. La chat invia a Gemini la domanda, i risultati dei passi
di navigazione e le sezioni o i fatti letti; non può scrivere file, aprire pagine fuori da `wiki/` né
eseguire SQL libero. Non inserire informazioni riservate.
Gli esempi di comando `lolwiki` in tabella si eseguono con `uv run` dalla radice del backend.
Servizio locale personale, senza autenticazione: non esporre la porta su Internet.

### Blocco pratico: gli indici e la prima pagina

1. **Indice Data Dragon (pronto).** `uv run lolwiki refresh versions` legge il feed ufficiale `/api/versions.json` e salva le prime dieci versioni, nello stesso ordine, in `indexes/versions.json`. La selezione avviene in [ddragon.py](src/lolwiki/ingestion/ddragon.py); test offline: `uv run pytest tests/test_ddragon.py`.
2. **Indice delle note Riot.** `uv run lolwiki refresh notes` legge l'archivio inglese e salva in [notes.json](indexes/notes.json) patch, titolo, data e URL dei primi dieci articoli distinti, nell'ordine dell'archivio. La selezione è in [patch_notes.py](src/lolwiki/ingestion/patch_notes.py).
3. **Prima voce della wiki.** [Azir nella patch 26.23](wiki/knowledge/patches/26.23-azir.md) riporta i valori prima e dopo, l'ambito delle modifiche e la motivazione dichiarata da Riot. È una sintesi curata della fonte collegata, non una pagina generata dal comando `refresh`.

I comandi sostituiscono `indexes/versions.json` e `indexes/notes.json`: non sono snapshot. Non serve l'undicesima versione e non si abbinano versioni Data Dragon e patch di gioco per posizione.

### Generare le pagine dalle patch con Gemini

`uv run lolwiki sync-patches` aggiorna entrambi gli indici e compila la patch più recente. Per elaborare le ultime tre: `uv run lolwiki sync-patches --limit 3` (massimo 10). Non è un servizio in background.

Il codice conserva l'HTML Riot in `raw/patches/`, registra URL, patch, data di acquisizione e SHA-256 in DuckDB e passa solo il testo dell'articolo a Gemini. Il [prompt e lo schema](src/lolwiki/patch_compiler.py) chiedono modifiche concrete, ambito, motivazioni esplicite e brevi estratti. Il compilatore verifica che gli estratti esistano nella fonte: questo controllo non garantisce la correttezza di ogni interpretazione.

La pagina generata è `wiki/knowledge/patches/<patch>.md`; la vecchia pagina dimostrativa su Azir resta separata. Python inventaria paragrafi e punti elenco nell'ordine dell'articolo, sotto le rispettive intestazioni. Le righe prima/dopo (`⇒`) conservano i valori Riot; Gemini elabora le altre voci a gruppi. La pagina viene pubblicata solo dopo aver validato tutti gli ID e gli estratti. Non viene applicato OCR alle immagini. DuckDB conserva i gruppi validati per riutilizzarli, anche dopo un'interruzione. Una nuova compilazione richiede una chiave Gemini valida e può consumare quota. I test usano un generatore simulato.

### Lore e stato di canonicità

```powershell
uv run lolwiki sync-lore                # scarica gli snapshot (rete) e ricostruisce database e pagine
uv run lolwiki sync-lore --source wiki  # solo una fonte: universe | cdragon | wiki
uv run lolwiki build-lore               # ricostruisce documenti e pagine dagli snapshot, offline
uv run lolwiki compile-lore --limit 10  # riassunti Gemini in wiki/knowledge/lore (richiede la chiave)
```

Fonti: API Riot Universe (biografie, storie, regioni, razze, fumetti), CommunityDragon (universi e skinline delle
skin), wiki ufficiale di LoL e wiki Fandom (lore legacy, universi alternativi, incoerenze; testo CC BY-SA con
attribuzione e link alla revisione). Gli snapshot stanno in `raw/lore/` e non si sovrascrivono mai.

Ogni pagina in `wiki/facts/lore/` dichiara `Canon status`, assegnato dal codice in base alla fonte (mai da Gemini):

| Stato | Significato |
|---|---|
| `canon` | pubblicazione Riot corrente (o articolo wiki senza marcatori), valida alla data di revisione indicata |
| `multiverse` | universo alternativo: universi delle skin e articoli wiki "Alternate Universe"; le skinline senza universo sono nel multiverso generico |
| `retconned` | era canon e non lo è più (categorie wiki Old lore, o vecchia revisione di un documento ripubblicato) |
| `non-canon` | solo se la fonte lo dichiara esplicitamente |

**Vale sempre la versione più recente.** Se Riot pubblica una nuova versione dello stesso documento (es. la biografia
di un campione), la nuova diventa canon e la precedente `retconned`, conservata in `facts/lore/legacy/` e collegata
dalla pagina attuale. Fonti diverse non si retconnano tra loro. La chat riporta sempre lo stato e non presenta mai lore
retconnata, multiverso o non canon come canon attuale. `compile-lore` produce `wiki/knowledge/lore/` con frasi
verificate contro il testo sorgente (stesso schema di `sync-patches`); lo stato viene ereditato, non deciso da Gemini.
Il profilo dei campioni mostra la traccia `lore`. Il rilevamento dei retcon dipende dalle categorie delle wiki: ciò che
non è tracciato non viene dichiarato retconnato. Il testo Riot resta in locale, per uso personale.

## Convenzioni

Per domande come `Com'è cambiato Azir durante le patch?`, la chat può consultare cronologicamente le note di gioco importate (`patch_history`), senza dipendere dai risultati di una ricerca. Le citazioni puntano alle singole patch. La copertura riguarda l'archivio locale, non l'intera storia di League of Legends.

- Le parti da completare a mano sono marcate `TODO(you)` e hanno test di accettazione in `tests/`.
- I segreti stanno solo in `.env` (ignorato da git).
