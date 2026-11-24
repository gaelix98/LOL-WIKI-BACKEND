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
uv run lolwiki sync-catalog  # importa il catalogo corrente, genera le pagine; nessuna chiave
uv run lolwiki sync-patches  # aggiorna gli indici e compila la patch corrente con Gemini
uv run lolwiki serve         # http://127.0.0.1:8000 ; Ctrl+C per fermare
uv run lolwiki --help
uv run pytest
```

## Roadmap della base

| Fase | Contenuto | Comando | Stato |
|---|---|---|---|
| 0 | Setup, config, CLI, AGENTS.md | `lolwiki info` | completata |
| 1 | Ultime 10 versioni Data Dragon, 10 note Riot e prima voce su Azir | `lolwiki refresh versions` / `lolwiki refresh notes` | completata |
| 2 | Catalogo Data Dragon versionato in DuckDB | `lolwiki sync-catalog`, `lolwiki stats` | pronta |
| 3 | Pagine `wiki/facts/` deterministiche, ricostruibili offline | `lolwiki build-facts` | pronta |
| 4 | Ricerca BM25 per sezione nella wiki locale | `lolwiki search "Azir soldiers"` | pronta |
| 5 | Assistente Gemini read-only con citazioni | `lolwiki ask "What is Azir's base attack range?"` | pronta |
| 6 | FastAPI + UI inglese, ricerca, lettore, chat | `lolwiki serve` | pronta |

L'import conserva i quattro JSON ufficiali per versione e lingua, registrando hash e URL in `sources`.
`catalog` identifica ciascun record con versione, lingua, tipo e ID. Il comando importa l'ultima
versione del feed per default. Per il test storico esegui **in sequenza** `uv run lolwiki sync-catalog --limit 10` e `uv run lolwiki sync-patches --limit 10` (scrivono nello stesso DuckDB). Il primo segue il feed Data Dragon, il secondo l'archivio Riot; le due liste non sono abbinate per posizione. Il lettore offre un indice per ogni catalogo importato.
Le pagine mantengono versione e lingua nel percorso, così una citazione non cambia alla patch successiva.
La ricerca e il lettore funzionano offline. La chat invia a Gemini la domanda e i record recuperati
da DuckDB e BM25; non può scrivere file né eseguire SQL libero. Non inserire informazioni riservate.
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

## Convenzioni

Per domande come `Com'è cambiato Azir durante le patch?`, la chat consulta cronologicamente le note di gioco importate, senza limitarsi ai primi sei risultati BM25. Le citazioni puntano alle singole patch. La copertura riguarda l'archivio locale, non l'intera storia di League of Legends.

- Le parti da completare a mano sono marcate `TODO(you)` e hanno test di accettazione in `tests/`.
- I segreti stanno solo in `.env` (ignorato da git).
