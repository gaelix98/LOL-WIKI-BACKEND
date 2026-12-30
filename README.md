# LoL Knowledge Wiki — backend

Knowledge base locale di League of Legends, costruita da fonti ufficiali e interrogata da un agente LLM
(Gemini) che **naviga la wiki come un ricercatore**, cita ogni affermazione e dichiara lo stato di canonicità
della lore. Il frontend è in un repository separato (`lol-wiki-chat`).

- **Fonti immutabili e verificabili.** Ogni file scaricato viene salvato con URL, data e SHA-256 e non viene
  mai sovrascritto; le pagine della wiki sono generate in modo deterministico dagli snapshot.
- **Risposte ancorate alle fonti.** L'agente legge sezioni reali della wiki locale e cita solo ciò che ha letto.
  Se i dati non bastano lo dice, senza inventare.
- **Versioni e modalità mai mescolate.** Versioni Data Dragon (16.x) e patch di gioco (26.x) sono tracce
  distinte; Summoner's Rift, ARAM, Arena e League Classic hanno dati propri.
- **Lore con stato di canonicità** (`canon`, `multiverse`, `retconned`, `non-canon`) assegnato dal codice in
  base alla fonte, mai dal modello.

```
raw/  (fonti immutabili: Data Dragon, CommunityDragon, note di patch Riot, lore)
  └─> DuckDB + wiki/facts/ (catalogo, pagine deterministiche) e wiki/knowledge/ (sintesi con evidenze verificate)
        └─> ricerca BM25 + agente di navigazione (Gemini) + API FastAPI
```

## Requisiti

- [uv](https://docs.astral.sh/uv/) (installa Python 3.13 da solo)
- Una chiave [Gemini](https://ai.google.dev/) per chat, compilazione delle patch e riassunti di lore. Catalogo,
  pagine, ricerca e lettore funzionano senza chiave.

## Avvio rapido

Dalla radice di questo repository:

```powershell
uv sync                                                  # crea .venv e installa le dipendenze
if (!(Test-Path .env)) { Copy-Item .env.example .env }   # poi imposta GEMINI_API_KEY nel file .env
uv run lolwiki sync-catalog                              # Data Dragon, versione live, League Classic, dati di gioco
uv run lolwiki sync-lore                                 # lore: Riot Universe, CommunityDragon, wiki (rete)
uv run lolwiki sync-patches                              # indici e compilazione della patch corrente (Gemini)
uv run lolwiki serve                                     # http://127.0.0.1:8000
uv run pytest                                            # test
```

`sync-catalog` e `sync-lore` non richiedono la chiave. Per una cronologia più lunga:
`sync-catalog --season` importa tutte le versioni Data Dragon della stagione e
`sync-patches --since 2026-01-01` compila tutte le patch pubblicate da quella data.

Il frontend inoltra le richieste `/api` a questo servizio (porta 8000). Dalla radice del progetto completo,
`start.ps1` avvia entrambi.

## Configurazione

Le impostazioni si leggono, in ordine di priorità, da variabili d'ambiente, dal file `.env` e dai valori di
default in `src/lolwiki/config.py`. I percorsi relativi sono risolti dalla radice del repository.

| Variabile | Default | Uso |
|---|---|---|
| `GEMINI_API_KEY` | — | Chiave Gemini (chat, compilatori). Mai stampata né registrata nei log |
| `LLM_MODEL` | `gemini-3.1-flash-lite` | Modello usato dall'agente |
| `RAW_DIR` | `raw` | Snapshot immutabili delle fonti |
| `DATABASE_PATH` | `database/lolwiki.duckdb` | Catalogo e lore |
| `WIKI_DIR` | `wiki` | Pagine Markdown generate |
| `CONVERSATIONS_DB_PATH` | `database/conversations.duckdb` | Cronologia delle chat, separata dal catalogo |
| `CHAT_HISTORY_MESSAGES` | `6` | Messaggi precedenti passati al modello per risolvere i follow-up |
| `DDRAGON_LOCALE`, `DDRAGON_REALM` | `en_US`, `euw` | Lingua dei dati e regione che decide la versione live |
| `UNIVERSE_BASE_URL`, `LORE_LOCALE` | Riot Universe, `en_us` | Fonte e lingua della lore |

`uv run lolwiki info` mostra la configurazione attiva (la chiave appare solo come `set` o `missing`).

## Come risponde la chat

L'agente non riceve i primi risultati di una ricerca: a ogni passo sceglie un'azione.

| Azione | Cosa fa |
|---|---|
| `search` | Ricerca BM25 per sezione, usata solo per trovare pagine e sezioni |
| `open` | Indice delle sezioni e link di una pagina |
| `read` | Testo completo delle sezioni scelte (diventa citabile) |
| `lookup` | Fatti strutturati del catalogo per nome esatto, con tutte le varianti per modalità |
| `patch_history` | Tutte le note di patch su un'entità, in ordine cronologico e raggruppate per modalità |
| `answer` | Le sezioni lette bastano, oppure non c'è altro da cercare |

Segue i link tra le pagine (cronologia del campione → note della patch) e legge il contesto della pagina quando
serve. Solo ciò che ha letto può essere citato; le sezioni lunghe sono divise in parti da al massimo 6000
caratteri, ripetendo l'intestazione delle tabelle, quindi nessun testo viene troncato.

Prima di rispondere un controllo verifica che le fonti bastino: se manca un dato la navigazione riprende
indicando cosa cercare; se il modello prova a rispondere senza aver letto nulla, o ripete una risposta già
respinta senza leggere altro, viene rimandato a leggere. Limiti per domanda: 14 passi, 3 nuovi tentativi dopo
una verifica negativa e circa 200.000 caratteri letti.

Regole di risposta: stessa lingua della domanda, citazioni `[n]` accanto a ogni affermazione, numeri presi dalle
fonti strutturate, modalità di gioco sempre separate, lore con stato di canonicità, nessuna ripetizione dei
disclaimer nei follow-up. Il contratto completo è in [AGENTS.md](AGENTS.md).

### Log della chat

Ogni domanda stampa eventi JSON nel terminale del backend (stderr), anche con `uv run lolwiki ask "..."`.
`request_id` collega domanda, passi di navigazione (`navigation.step`, `navigation.observation`), sezioni lette
con il numero usato nelle citazioni (`retrieval.record`) ed esito (`answer.evaluated`, `answer.accepted`,
`answer.refused`, `request.completed`). Non viene creato alcun file di log; chiavi API e dettagli grezzi delle
eccezioni non vengono registrati. Domande e record compaiono per intero: non condividere i log se contengono
dati riservati. Dopo un aggiornamento del codice riavvia il servizio.

## Comandi

Tutti i comandi si eseguono con `uv run lolwiki <comando>` dalla radice del repository.

| Comando | Cosa fa |
|---|---|
| `sync-catalog [--limit N] [--season]` | Importa Data Dragon, il file realm e i dati di gioco, poi costruisce le pagine |
| `sync-game-data [--limit N]` | Valori delle abilità e art del client (CommunityDragon) per le ultime N patch |
| `sync-realm` | Aggiorna solo la versione live della regione |
| `rebuild-catalog` / `build-facts` | Ricostruiscono fatti e pagine dagli snapshot, senza rete |
| `sync-patches [--limit N] [--since DATA]` | Aggiorna gli indici Riot e compila le note di patch con Gemini |
| `refresh versions` / `refresh notes` | Aggiornano solo gli indici (`indexes/versions.json`, `indexes/notes.json`) |
| `sync-lore [--source universe\|cdragon\|wiki]` | Scarica gli snapshot di lore e ricostruisce documenti e pagine |
| `build-lore` | Ricostruisce lore e stati di canonicità dagli snapshot, senza rete |
| `compile-lore [--limit N] [--kind K]` | Riassunti Gemini dei documenti di lore, con evidenze verificate |
| `search "..."` | Ricerca BM25 nella wiki locale |
| `ask "..."` | Interroga l'assistente |
| `stats` | Copertura del catalogo locale |
| `serve [--port N]` | Avvia l'API e l'interfaccia di servizio |

## API

Documentazione interattiva su `http://127.0.0.1:8000/docs` con il servizio in esecuzione.

| Endpoint | Uso |
|---|---|
| `GET /api/status` | Versione live, conteggi, dati di gioco importati |
| `GET /api/wiki`, `GET /api/wiki/{pagina}` | Indice delle pagine e pagina renderizzata in HTML |
| `GET /api/search?q=` | Ricerca per sezione |
| `GET /api/champions`, `GET /api/modes` | Campioni live e albero modalità → campioni, oggetti, rune, incantesimi |
| `GET /api/entities/{tipo}/{id}` | Profilo di un'entità: stato attuale e tracce di storico per fonte |
| `POST /api/chat` | Domanda singola senza cronologia |
| `/api/conversations` | Elenco, creazione, lettura, nuovi messaggi, rinomina ed eliminazione delle conversazioni |

Servizio locale e senza autenticazione: non esporlo su Internet. Esegui un solo worker, perché DuckDB ammette
un solo processo in scrittura per file.

## Struttura della wiki

Ogni entità ha **una sola pagina** con i dati live; le versioni restano in DuckDB e nel testo, non nel percorso.

```
wiki/index.md                                 punto di ingresso
wiki/facts/index.md                           modalità ed elenco di campioni, oggetti, rune, incantesimi
wiki/facts/modes/<modalità>/index.md          Landa, ARAM, Arena, League Classic
wiki/facts/champions/<Id>.md                  dati live: infobox, statistiche, abilità, skin, consigli
wiki/facts/champions/<Id>/patch-history.md    differenze Data Dragon, valori abilità per patch, link alle patch
wiki/facts/items/<nome>.md                    oggetti (varianti per modalità: <nome>-aram.md, <nome>-arena.md)
wiki/facts/classic/...                        dati League Classic (campioni Jade_*, oggetti, incantesimi)
wiki/facts/lore/...                           lore con stato di canonicità, universi delle skin, versioni legacy
wiki/knowledge/patches/<patch>.md             note delle patch (sintesi Gemini con estratti verificati)
wiki/knowledge/lore/...                       riassunti Gemini dei documenti di lore
```

Le pagine di oggetti con lo stesso nome in più modalità hanno una sezione "Other versions" con i link e un
confronto di costi e statistiche. La pagina di un campione segue l'impaginazione della League of Legends Wiki,
ma **tutti i testi e i numeri** vengono da Data Dragon e dai dati di gioco.

### Valori delle abilità

Data Dragon lascia vuota la maggior parte dei segnaposto dei tooltip. `sync-game-data` (eseguito anche da
`sync-catalog`) scarica da CommunityDragon, progetto della community che estrae i file del client, i `DataValues`
e le formule delle patch live. I valori sono mostrati per livello con le scalature, per esempio
`6 / 12 / 18 (+ 20% bonus AD)`; ciò che non si può ricavare con certezza resta `{{ nome }}` ed è segnalato come
non disponibile, mai stimato.

### Modalità di gioco

League Classic usa file Data Dragon propri (`mode/classic/`: campioni `Jade_*`, oggetti con gli stessi ID di
quelli standard ma dati diversi). Riot pubblica varianti dello stesso oggetto per modalità (per esempio
generica, ARAM e League Classic): in ogni modalità compare solo la variante più specifica. L'assistente riceve
per ogni oggetto le modalità in cui è disponibile e non mescola mai le varianti.

## Lore e stato di canonicità

Fonti: API Riot Universe (biografie, storie, regioni, razze, fumetti), CommunityDragon (universi e skinline),
wiki ufficiale di LoL e wiki Fandom (lore legacy, universi alternativi; testo CC BY-SA con attribuzione e link
alla revisione). Gli snapshot stanno in `raw/lore/`. Per le sezioni che l'API della wiki restituisce vuote
(schede, tab, tabelle) l'importazione salva anche il testo estratto dall'HTML della stessa revisione, in uno
snapshot separato.

| Stato | Significato |
|---|---|
| `canon` | Pubblicazione Riot corrente (o articolo wiki senza marcatori), valida alla data di revisione indicata |
| `multiverse` | Universo alternativo: universi delle skin e articoli wiki "Alternate Universe" |
| `retconned` | Era canon e non lo è più: categorie wiki "Old lore", o vecchia revisione di un documento ripubblicato |
| `non-canon` | Solo se la fonte lo dichiara esplicitamente. Tutto ciò che viene da Legends of Runeterra è trattato come what-if |

**Vale sempre la versione più recente**: una nuova revisione dello stesso documento diventa canon e la
precedente `retconned`, conservata in `facts/lore/legacy/` e collegata dalla pagina attuale. Fonti diverse non si
retconnano tra loro. Il rilevamento dei retcon dipende dalle categorie delle wiki: ciò che non è tracciato non
viene dichiarato retconnato.

## Valutazione

`evals/dataset.jsonl` contiene 25 casi (31 turni) su lore multi-hop, rigore sul canon, astensione, precisione di
gioco e conversazioni a più turni. Il runner misura rispetto della lingua, presenza delle citazioni, astensione
corretta, presenza dei dati attesi, latenza e passi di navigazione.

```powershell
uv run python evals/run_benchmark.py                 # tutti i casi
uv run python evals/run_benchmark.py --ids T06,T18   # solo alcuni
```

I report vengono scritti in `evals/results/` (`benchmark.json` e `benchmark.md`, più una copia con data). Le
risposte dei modelli non sono deterministiche: ripeti i casi che falliscono prima di trarre conclusioni.

## Test

```powershell
uv run pytest
```

I test non usano la rete né Gemini: i download e il modello sono simulati. La suite copre pipeline, pagine,
lore, ricerca, navigazione dell'agente, API e conversazioni.

## Struttura del repository

```
src/lolwiki/
  agent.py            agente di navigazione, controllo delle risposte, citazioni
  retrieval.py        ricerca BM25, sezioni, cronologia delle patch
  catalog.py          catalogo Data Dragon versionato (DuckDB) e lookup strutturato
  game_data.py        valori e art dal client (CommunityDragon); game_formulas.py: formule dei tooltip
  wiki_pages.py       pagine deterministiche di campioni, oggetti, rune, incantesimi
  modes.py            modalità di gioco e appartenenza delle entità
  lore.py             documenti di lore, stato di canonicità, pagine; lore_compiler.py: riassunti verificati
  patch_compiler.py   compilazione delle note di patch con verifica degli estratti
  ingestion/          scaricamento e integrità degli snapshot (Data Dragon, patch, lore)
  api.py, cli.py      servizio FastAPI e riga di comando
tests/                suite pytest      evals/   benchmark dell'agente      indexes/   indici Riot (versioni, note)
```

## Sicurezza e note legali

- I segreti stanno solo in `.env`, ignorato da Git; `.env.example` contiene solo i nomi delle variabili.
- La chat invia a Gemini la domanda, i risultati dei passi di navigazione e le sezioni lette. Non può scrivere
  file, aprire pagine fuori da `wiki/` né eseguire SQL libero. Non inserire informazioni riservate.
- Il contenuto di gioco e di lore appartiene a Riot Games e ai contributori delle wiki. Gli snapshot (`raw/`,
  `wiki/`, `database/`) sono ricostruibili con i comandi sopra, restano in locale per uso personale e non fanno
  parte del repository. Il testo delle wiki è CC BY-SA 3.0 con attribuzione.
- Progetto indipendente, non affiliato né approvato da Riot Games. League of Legends è un marchio di Riot Games, Inc.
