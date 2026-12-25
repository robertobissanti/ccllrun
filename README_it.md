<div align="center">

<img src="studio/web/icon.svg" width="120" alt="icona ccllrun Studio">

# ccllrun

**Claude Code su modelli locali. Inferenza senza cloud.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Versione](https://img.shields.io/badge/versione-0.1.2-d97757)](https://github.com/robertobissanti/ccllrun/releases/latest)
[![Download](https://img.shields.io/github/downloads/robertobissanti/ccllrun/total?label=download&color=success)](https://github.com/robertobissanti/ccllrun/releases)
[![Platform](https://img.shields.io/badge/piattaforma-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows%20(WSL2)-black)](#requisiti)
[![100% Local](https://img.shields.io/badge/AI-100%25%20locale-success)](#)
[![Engine](https://img.shields.io/badge/engine-llama.cpp-blue)](https://github.com/ggml-org/llama.cpp)
[![MLX](https://img.shields.io/badge/backend-MLX-5E5CE6)](https://github.com/ml-explore/mlx)
[![Agent](https://img.shields.io/badge/agent-Claude%20Code-d97757)](https://docs.anthropic.com/claude-code)
[![Models](https://img.shields.io/badge/modelli-GGUF%20%C2%B7%20Qwen-purple)](#modelli)

🇬🇧 [Read it in English](README.md)

</div>

`ccllrun` permette di usare [Claude Code](https://docs.anthropic.com/claude-code) con modelli locali nel lavoro quotidiano: è abbastanza veloce, prevedibile e con i controlli giusti a portata di mano. Non è un nuovo motore di inferenza. Coordina runtime locali esistenti — **llama.cpp** per i modelli GGUF e **MLX** per le cartelle modello MLX — tramite un proxy che traduce le chiamate Anthropic di Claude Code in un'API locale OpenAI-compatibile.

L'obiettivo è semplice: eliminare i colli di bottiglia che rendono lente o fragili le sessioni locali di Claude Code, senza peggiorare la qualità delle risposte. Per riuscirci non basta avviare un modello: bisogna curare instradamento dei modelli, contesto, slot paralleli, batch e micro-batch di prefill, formato della KV cache, stabilità della prompt cache, auto-compact, tool call, PDF/immagini, pulizia dei processi e configurazione.

Puoi usarlo da terminale, come Claude Code, oppure con **ccllrun Studio**, un'app macOS nativa che sta alla CLI come Claude Desktop sta a Claude Code: un'interfaccia grafica per chat, stato dello stack, log, permessi e configurazione.

<p align="center">
  <img src="docs/screenshots/studio-permission.png" width="850" alt="ccllrun Studio: Qwen4 corregge uno script e chiede il permesso di eseguirlo"><br>
  <sub>ccllrun Studio con Qwen4 35B in locale: ha corretto un errore e chiede il permesso prima di eseguire lo script.</sub>
</p>

```
Claude Code ──ANTHROPIC_BASE_URL──▶ proxy.py (:8765) ──┬──▶ llama-server LLM GRANDE (:8001, es. Qwen3.6-35B-A3B)
                                                       └──▶ llama-server LLM PICCOLO (:8002, modello piccolo/veloce)
ccllrun Studio (:8770) ─── dashboard nativa: chat headless, stato, config, log
```

L'inferenza resta sulla tua macchina: prompt, file e risposte vanno ai modelli locali e, di default, tutti i server ascoltano solo su `127.0.0.1`. La rete serve per ciò che chiedi tu: la pagina *Ricerca* di Studio (ricerca web con DuckDuckGo), la pagina *Modelli* (Hugging Face), i server MCP remoti e gli strumenti web o i comandi eseguiti da Claude Code. Serve anche per l'installazione al primo avvio.

Versione corrente di Studio: **0.1.2 (0.1.2)**. Autore/contatto: **Roberto Bissanti** — [roberto.bissanti@gmail.com](mailto:roberto.bissanti@gmail.com). Licenza: **MIT**.

## Download

Dall'[ultima release](https://github.com/robertobissanti/ccllrun/releases/latest):

| Sistema | File | Come si avvia |
|---|---|---|
| **macOS** 12+, Apple Silicon | `ccllrun-Studio-…-macos-arm64.zip` | decomprimi, sposta `ccllrun Studio.app` in Applicazioni, poi vedi [prima apertura](#app-scaricata-prima-apertura) |
| **Linux** | `ccllrun-…-linux-windows-wsl2.tar.gz` | estrai, poi `./ccllrun` per la CLI o `python3 studio/server.py` per Studio su `http://127.0.0.1:8770` |
| **Windows** 10/11 | lo stesso file di Linux | dentro [WSL2](https://learn.microsoft.com/windows/wsl/install): non c'è una versione Windows nativa |

I modelli, `llama-server` e Claude Code non sono inclusi: vedi [Requisiti](#requisiti). Al primo avvio i componenti Python si installano in `~/.ccllrun/venv` (serve la rete).

## Avvio rapido dai sorgenti

Prima installa i [requisiti](#requisiti) (llama.cpp, Claude Code, Python) e scarica un [modello](#modelli) grande e uno piccolo. Poi:

```bash
git clone https://github.com/robertobissanti/ccllrun.git
cd ccllrun && chmod +x ccllrun
sudo ln -sf "$PWD/ccllrun" /usr/local/bin/ccllrun
mkdir -p ~/.ccllrun && cp config.example.json ~/.ccllrun/config.json   # poi imposta big_gguf e small_gguf
ccllrun                                          # avvia tutto e apre Claude Code
```

Se non usi un modello piccolo, imposta `"no_small": true`. Al primo avvio il resto si crea da solo: `~/.ccllrun/`, il venv Python con le dipendenze del proxy, e `proxy.py` dal repo.

## Caratteristiche

- **CLI** (`ccllrun`): avvia LLM grande + LLM piccolo + proxy e apre Claude Code già collegato al modello locale; all'uscita il proxy si ferma, mentre i server dei modelli possono restare attivi per l'avvio successivo.
- **Studio** (`ccllrun Studio.app`): app macOS nativa per lo stesso stack, con chat, avvio/arresto/riavvio, verifiche di stato, log, permessi interattivi, ricerca e download dei modelli e configurazione grafica.
- **Doppio LLM**: un LLM grande per il lavoro vero, un LLM piccolo per le richieste rapide di Claude Code (`ANTHROPIC_DEFAULT_HAIKU_MODEL`, più la deprecata `ANTHROPIC_SMALL_FAST_MODEL`); gli alias `sonnet`/`opus` vanno sull'LLM grande. Internamente le chiavi di configurazione restano `big` e `small`.
- **Due backend**: `llama.cpp` per file GGUF e `mlx-lm` per cartelle MLX, selezionabili dalla stessa configurazione e dalla stessa UI.
- **Slot embedding/RAG**: un terzo server opzionale espone `/v1/embeddings` tramite il proxy per ricerca semantica su documenti, normative, datasheet o codice.
- **PDF**: il proxy converte i blocchi `document` in testo estratto o pagine rasterizzate (`text`/`image`/`hybrid`).
- **Visione**: con il projector `mmproj-*.gguf` accanto al GGUF, screenshot e immagini funzionano.
- **Contesto su misura**: la finestra di auto-compact di Claude Code viene allineata al contesto reale del modello (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`, più `CLAUDE_CODE_MAX_CONTEXT_TOKENS` = `ctx_big` con llama.cpp, perché per un ID sconosciuto Claude Code presume 1M), così la conversazione viene compattata prima di superare il limite.
- **Proxy ottimizzato per la prompt cache**: la serializzazione del prompt resta stabile, così llama-server può riusare il prefisso già elaborato tra un turno e il successivo.

## Requisiti

| Componente | Note | Installazione |
|---|---|---|
| macOS Apple Silicon **o Linux** | testato su macOS (M1 Ultra); Linux funziona con il backend llama.cpp (build CUDA/Vulkan/CPU); Windows tramite WSL2. La finestra nativa di Studio è solo macOS, ma come web app funziona ovunque con `python3 studio/server.py` | — |
| **llama.cpp** (`llama-server`) | build recente (Metal su macOS); servono `--reasoning-budget`, `--cache-reuse`, `-fa`; Qwen4 richiede ≥ 1.1.0 (arch `qwen4exp`), consigliata 1.1.1 | `brew install llama.cpp` (macOS/Linux) o compilazione dai sorgenti |
| **Claude Code** (`claude`) | ≥ 2.x | `npm install -g @anthropic-ai/claude-code` |
| **Python** | ≥ 3.10 con `venv` | `brew install python@3.13` |
| **MLX LM** (`mlx_lm.server`) | solo per il backend MLX, su macOS Apple Silicon | `pip install mlx-lm`, oppure indica il percorso in `mlx_bin` |
| Xcode CLT (`clang++`) | solo per compilare Studio | `xcode-select --install` |

I moduli Python del proxy (`aiohttp`, `pymupdf`) vengono installati **automaticamente** al primo avvio in `~/.ccllrun/venv`. Le dipendenze esterne (llama.cpp, Claude Code) non sono incluse: sono progetti di grandi dimensioni con installer e cicli di rilascio propri — il *setup doctor* di Studio verifica che ci siano e suggerisce il comando di installazione per ciascuna.

Studio include **MathJax 3** localmente (`studio/web/vendor/mathjax/tex-svg.js`) per visualizzare le formule LaTeX nelle risposte della chat. Viene copiato nella `.app` da `make`, servito da `/vendor/...` e non richiede accesso alla rete durante l'esecuzione.

In `~/.claude/settings.json` aggiungi (lo script avvisa se manca):

```json
{ "env": { "CLAUDE_CODE_ATTRIBUTION_HEADER": "0" } }
```

### Memoria

Per il 35B-A3B Q4_K_XL: ~20 GB di pesi + KV cache (dipende da `ctx_big` e `kv_type`) + ~2 GB di mmproj + il modello small. Consigliati **≥ 48 GB** di memoria unificata con la config di default; con meno memoria riduci `ctx_big` o scegli un modello più piccolo.

## Modelli

ccllrun non impone un unico modello. Ragiona per ruoli: un **LLM grande** per il lavoro principale di codice/ragionamento, un **LLM piccolo** per le chiamate rapide di Claude Code, e opzionalmente un **modello embedding** per ricerca semantica e RAG. La configurazione sperimentale attuale usa questi modelli.

### GGUF / llama.cpp

| Ruolo | Modello | Chiave config | Link |
|---|---|---|---|
| **LLM grande** | Qwen3.6-35B-A3B, Q4_K_XL, con `mmproj-F32.gguf` per la visione | `big_gguf`, `mmproj` | [unsloth/Qwen3.6-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF) |
| LLM grande alternativo | **Qwen4-35B-A3B**, Q4_K_M, con `mmproj-Qwen4-35B-A3B-BF16.gguf` — vedi [note Qwen4](#note-qwen4) | `big_gguf`, `mmproj` | [lmstudio-community/Qwen4-35B-A3B-GGUF](https://huggingface.co/lmstudio-community/Qwen4-35B-A3B-GGUF) |
| LLM grande alternativo | Qwen3.6-27B con MTP, utile per esperimenti di speculative decoding | `big_gguf` | [unsloth/Qwen3.6-27B-MTP-GGUF](https://huggingface.co/unsloth/Qwen3.6-27B-MTP-GGUF) |
| **LLM piccolo** | history-9b, Q4_K_M | `small_gguf` | [ghost-actual/Qwen3.6-9B-Heretic-History-Q4_K_M-GGUF](https://huggingface.co/ghost-actual/Qwen3.6-9B-Heretic-History-Q4_K_M-GGUF) |

Scarica i `.gguf` e indica i percorsi in `~/.ccllrun/config.json`. Si può usare qualsiasi GGUF chat-instruct, ma i valori predefiniti sono tarati su un Qwen grande affiancato da un modello piccolo e veloce. Se il nome contiene `MTP` (oppure `spec_mtp` è attivo e il GGUF ha un layer MTP), ccllrun attiva da solo lo speculative decoding.

Prima di avviare un GGUF, ccllrun ne legge l'header con [`ggufinfo.py`](ggufinfo.py) (condiviso da launcher e Studio): rifiuta i modelli di embedding come big/small, usa il sampling consigliato dal modello (`general.sampling.*`) se presente e applica le correzioni di compatibilità note.

#### Note Qwen4

Qwen4 (`general.architecture = qwen4exp`) richiede llama.cpp ≥ 1.1.0 (consigliata 1.1.1); ccllrun gestisce automaticamente i casi critici:

- **Pre-tokenizer**: il GGUF dichiara `tokenizer.ggml.pre = "qwen4"`. llama.cpp 1.1.1 lo supporta in modo nativo; la 1.1.0 lo rifiuta (`unknown pre-tokenizer type: 'qwen4'`). ccllrun parte sempre col tokenizer nativo e, solo se il caricamento fallisce con quell'errore (in meno di un secondo, prima dei pesi), riprova una volta con `--override-kv tokenizer.ggml.pre=str:qwen35` (stessa regex BPE e vocabolario; verificato: token id identici). Un tuo `--override-kv tokenizer.ggml.pre=…` in `extra_big_flags` disattiva il nuovo tentativo.
- **Sampling**: il GGUF consiglia `temp 1.0, top_p 0.95, top_k 20`; ccllrun usa questi al posto del generico `--temp 0.6`. `extra_big_flags` ha comunque la precedenza (es. `--temp 0.3`).
- **Ragionamento**: il template supporta `reasoning_effort` = `off`/`low`/`high`/`xhigh`. Si imposta con la chiave `reasoning_effort` (`off` diventa `--reasoning off`; ccllrun non invia mai `reasoning_effort=off` da solo, che fa fallire il template con *Conflicting thinking settings*).
- **Effort (impegno)**: llama.cpp traduce l'effort di Claude Code (`effortLevel`, `/effort`) nel `reasoning_effort` del template, quindi ccllrun imposta `CLAUDE_CODE_EFFORT_LEVEL` da `reasoning_effort` (`""` → `high`, `off` → `auto`) invece di ereditare un `effortLevel` globale; se esporti già quella variabile, vale il tuo valore. Con `low` Qwen4 quasi non ragiona. Il proxy rimappa i livelli non previsti dal template su quello più vicino elencato in `/props` del server upstream (`medium` → `high`, `max` → `xhigh`) e rimuove il parametro effort se il server upstream lo rifiuta.
- **Impegno per chat (Studio)**: il menu sotto il prompt elenca i livelli dichiarati dal template caricato e la scelta vale solo per quella chat. Il template scrive l'impegno in testa al prompt, quindi cambiarlo a metà chat fa rielaborare una volta tutta la cronologia: conviene sceglierlo all'inizio.
- **MTP**: il modello ha un layer MTP; `spec_mtp: true` attiva `--spec-type draft-mtp`. Il guadagno misurato su M1 Ultra è piccolo (~57,8 vs 56,5 tok/s), quindi è spento di default.

Config minima:

```json
{
  "big_gguf": "~/.lmstudio/models/lmstudio-community/Qwen4-35B-A3B-GGUF/Qwen4-35B-A3B-Q4_K_M.gguf",
  "mmproj": "~/.lmstudio/models/lmstudio-community/Qwen4-35B-A3B-GGUF/mmproj-Qwen4-35B-A3B-BF16.gguf",
  "extra_big_flags": "--jinja",
  "reasoning_effort": ""
}
```

### MLX

Il supporto MLX è implementato tramite `mlx_lm.server`: il proxy non carica direttamente file MLX. In pratica:

- imposta `"backend": "mlx-lm"`;
- imposta `big_mlx` e `small_mlx` a **cartelle modello**, non a singoli file `.safetensors`;
- tieni disponibili i percorsi GGUF se vuoi tornare a `"backend": "llama.cpp"`;
- ricorda che parametri specifici di llama.cpp come `batch`, `ubatch`, `cache_reuse`, `kv_type` e `ngl` non diventano flag del server MLX.

Il proxy mantiene la stessa API verso Claude Code per entrambi i backend. Gestisce anche una particolarità di MLX: se il modello emette tool call come testo, il proxy prova a recuperarle e restituirle nel formato Anthropic-compatibile atteso da Claude Code.

Modelli usati nella sperimentazione MLX:

| Ruolo | Cartella modello / repo | Chiave config |
|---|---|---|
| **LLM grande** | `lmstudio-community/gemma-4-26B-A4B-it-QAT-MLX-4bit` | `big_mlx` |
| **LLM piccolo** | `lmstudio-community/gemma-4-E2B-it-MLX-4bit` | `small_mlx` |

### Embedding e RAG

ccllrun può avviare un server embedding dedicato oltre ai server LLM grande/piccolo. È separato dalla chat: gli embedding trasformano chunk di testo in vettori, utili per ricerca semantica, recupero documentale e workflow RAG.

| Ruolo | Modello | Chiave config | Link |
|---|---|---|---|
| **Embedding** | Qwen3-Embedding-8B, Q4_K_M | `embed_gguf` | [Qwen/Qwen3-Embedding-8B-GGUF](https://huggingface.co/Qwen/Qwen3-Embedding-8B-GGUF) |

Come funziona la pipeline, passo per passo:

1. **Configurazione**: imposta `embed_gguf` in `~/.ccllrun/config.json` (solo backend llama.cpp; `mlx_lm.server` non ha una modalità embedding).
2. **Avvio**: accanto ai server LLM grande e piccolo, ccllrun lancia un terzo `llama-server` con `--embedding --pooling mean` su `embed_port` (default 8003). `--embedding` fa passare il server dalla generazione di testo all'output di vettori; `--pooling mean` media i vettori per-token in un unico vettore per ogni testo.
3. **Instradamento**: il proxy inoltra `POST /v1/embeddings` a quel server in passthrough OpenAI nativo (senza traduzione Anthropic) e risponde `503` se nessun server embedding è configurato. Il traffico chat e gli embedding non si mescolano mai.
4. **Utilizzo**: qualsiasi client OpenAI-compatibile può ora trasformare testo in vettori — `base_url=http://127.0.0.1:8765/v1`, `model="embed"` (l'alias `model_embed`). Un ciclo RAG tipico: spezza i documenti in chunk → chiama `/v1/embeddings` su ogni chunk e salva i vettori → al momento della domanda calcola l'embedding della query, trova i chunk più vicini per similarità del coseno → inserisce quei chunk nel prompt dell'LLM come contesto. È il flusso usato per la ricerca semantica su materiale tecnico: normative, datasheet, documenti di progetto e codice.

I modelli embedding sono protetti intenzionalmente: se un GGUF embedding viene configurato per errore come LLM grande o piccolo, ccllrun rifiuta di avviarlo lì (e il setup doctor di Studio lo segnala in rosso). Un modello embedding non ha stop token: in uno slot chat sembrerebbe generare all'infinito senza mai produrre una risposta.

## Riferimento CLI

```bash
ccllrun [opzioni ccllrun] [argomenti claude...]
```

Tutto ciò che ccllrun non riconosce viene passato a `claude`.

### Sottocomandi

| Comando | Cosa fa |
|---|---|
| `ccllrun` | avvia big + small + proxy (se non già attivi) e apre Claude Code |
| `ccllrun servers` | solo lo stack, senza Claude Code (usato da Studio) |
| `ccllrun stop` | ferma llama-server e proxy (pidfile + fallback sulle porte) |
| `ccllrun tune [big\|small]` | misura la velocità di prefill con diversi valori di `ubatch` e propone il migliore ([dettagli](#taratura-di-ubatch)) |
| `ccllrun logs [big\|small\|proxy]` | segue il log indicato (`tail -f`, default: `big`) |
| `ccllrun --help-ccllrun` | aiuto |
| `ccllrun doctor` / `mcp` / `config` / `update` / `install` / `setup-token` / `--version` / `--help` | passano direttamente a `claude` senza avviare i server |

### Opzioni

| Flag | Descrizione |
|---|---|
| `--config <file>` | usa un config JSON alternativo |
| `--backend <nome>` | `llama.cpp` \| `mlx-lm` (default `llama.cpp`) |
| `--big-gguf <path>` | modello grande |
| `--small-gguf <path>` | modello piccolo (`""` per disattivarlo) |
| `--big-mlx <dir>` / `--small-mlx <dir>` | cartelle dei modelli per il backend MLX |
| `--no-small` | non avviare il modello piccolo |
| `--ctx <n>` | contesto del big (default 98304) |
| `--batch-small <n>` | batch del modello small (default: come il big) |
| `--ubatch <n>` / `--ubatch-small <n>` | micro-batch di prefill (`-ub`, default: = batch); più piccolo = meno memoria di picco nel prefill. Deve essere ≤ batch |
| `--cache-reuse <n>` / `--cache-reuse-small <n>` | gap minimo per riusare la KV cache attorno a un buco (default 256) |
| `--kv <tipo>` | quantizzazione KV cache: `f16` \| `q8_0` \| `q4_0` |
| `--mmproj <path\|off>` | projector visione (default: autodetect accanto al GGUF big) |
| `--mmproj-small <path>` | projector visione dello small (default: nessuno) |
| `--parallel <n>` | slot paralleli del big (**divide il contesto per slot**) |
| `--parallel-small <n>` | slot paralleli dello small (default: come il big) |
| `--pdf-mode <m>` | `text` \| `image` \| `hybrid` |
| `--port <n>` | porta proxy (default 8765) |
| `--tool-search` / `--no-tool-search` | attiva/disattiva la tool search (scavalca il `settings.json` globale) |
| `--subagent-small` / `--no-subagent-small` | con tool search attiva, i subagent girano sul modello small (default: attivo) |
| `--reasoning-effort <v>` / `--reasoning-effort-small <v>` | `off` \| `low` \| `high` \| `xhigh` (default: quello del template) |
| `--mtp` / `--no-mtp` | attiva/disattiva lo speculative decoding MTP sul modello grande |

### Osservare i log da un altro terminale

Mentre Claude Code gira, apri altre finestre di terminale per seguire cosa fanno i server:

```bash
ccllrun logs big       # modello principale: caricamento, token/s, errori di memoria
ccllrun logs small     # modello rapido
ccllrun logs proxy     # richieste Anthropic→OpenAI, conversioni PDF, errori 4xx/5xx
```

Equivale a `tail -f ~/.ccllrun/llama-big.log` ecc.; in alternativa c'è la pagina **Log** di Studio, che si aggiorna da sola. È utile in particolare `logs big` al primo avvio — il caricamento del modello può richiedere 1–2 minuti e lì si vede l'avanzamento — e quando qualcosa non risponde: gli errori out-of-memory di Metal e i `failed to parse grammar` compaiono solo lì.

## ccllrun Studio (app macOS)

Studio è il compagno grafico della CLI, nello stesso spirito di Claude Desktop accanto a Claude Code nel terminale. Non sostituisce la CLI: offre allo stesso stack locale un'interfaccia macOS più comoda per l'uso quotidiano.

| Chat: il turno concluso, con comandi e risultati | Stato: modelli, proxy e taratura |
|---|---|
| ![Chat: il turno concluso, con comandi e risultati](docs/screenshots/studio-chat.png) | ![Stato: modelli, proxy e taratura](docs/screenshots/studio-status.png) |

<p align="center">
  <img src="docs/screenshots/studio-settings-it.png" width="600" alt="Impostazioni, in sei lingue"><br>
  <sub>Impostazioni, in sei lingue</sub>
</p>

| Contesto e memoria | Claude Code |
|---|---|
| ![Contesto e memoria](docs/screenshots/settings-context-it.png) | ![Claude Code](docs/screenshots/settings-claude-code-it.png) |
| **Inferenza** | **PDF e visione** |
| ![Inferenza](docs/screenshots/settings-inference-it.png) | ![PDF e visione](docs/screenshots/settings-vision-it.png) |

```bash
cd studio
make run        # compila e apre "ccllrun Studio.app"
make serve      # solo server su :8770 (sviluppo / LAN con STUDIO_HOST=0.0.0.0)
```

Questi comandi richiedono il repository completo, non l'archivio della release. `make serve` usa il venv in `~/.ccllrun`; se non esiste ancora, avvia una volta `python3 studio/server.py` dalla cartella principale, che lo crea.

All'avvio Studio fa partire da solo lo stack (big + small + proxy), come la CLI; disattivabile con `"studio_autostart": false`.

### Cosa puoi fare in Studio

- **Chat**: Claude Code headless nella cartella di progetto che scegli (la prima è la cartella di lavoro, le altre vanno in `--add-dir`). La conversazione prosegue con `--resume`. Da un browser remoto/LAN il selettore esplora il filesystem del **Mac server**, non il disco del dispositivo client: usa una cartella sincronizzata (per esempio kDrive) oppure monta le cartelle del client sul server via SMB, così compaiono sotto `/Volumes`.
- **Permessi**: selettore per chat (*modifiche file* / *tutto consentito* / *solo piano*). In modalità normale, quando Claude vuole eseguire un comando non coperto compare una **scheda di approvazione** con il comando esatto: *Consenti* (una volta), *Consenti sempre* (salva la regola, es. `Bash(gcc:*)`, in `.claude/settings.local.json` del progetto), *Nega*. Nelle sessioni LAN, le schede di approvazione sono legate al turno di chat che le ha create, quindi un altro browser non può vedere né approvare quella richiesta in sospeso. Se nessuno risponde entro 10 minuti il **turno termina** (comandi in background compresi), invece di lasciare che il modello provi altro: scrivi «continua» per riprendere. Le regole salvate non coprono i comandi che scrivono in modo visibile fuori dalla cartella del progetto (es. `echo x > /tmp/f`): Studio mostra la scheda ogni volta.
- **Risultati dei tool**: ogni riga di comando o tool in chat si apre e mostra il comando esatto e il suo output (di quelli lunghi restano inizio e fine); i comandi Bash falliti si aprono da soli.
- **Stato in tempo reale** sopra il prompt, come nella CLI: tempo trascorso, token generati e fase in corso, es. `(6s · ↓ 386 token · ragiona con impegno alto)`. Funziona anche con *Testo in diretta* spento: quell'interruttore decide solo se mostrare il testo mentre arriva.
- **Markdown** nelle risposte (interruttore in Impostazioni → Studio); la copia restituisce sempre il markdown originale.
- **Formule LaTeX** nelle risposte tramite MathJax incluso localmente (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`), visualizzate offline in formato SVG.
- **Comandi slash** con autocompletamento: `/context`, `/memory`, `/compact`, `/cost`, `/init`, più i comandi custom del progetto.
- **Stato**: pulsanti Avvia/Ferma e Riavvia, schede di stato dei server e setup doctor con i rimedi. Un server attivo ma lento a rispondere risulta *occupato*, non fermo. La pagina si aggiorna ogni 4 s (ogni secondo durante avvio e arresto) e sospende l'aggiornamento quando la finestra è nascosta.
- **Taratura del prefill** (pagina Stato): esegue `ccllrun tune` con avanzamento, tabella dei risultati e un pulsante *Salva* separato ([dettagli](#taratura-di-ubatch)).
- **Server MCP**: editor grafico o JSON grezzo di `~/.ccllrun/mcp_servers.json` (server extra solo per Studio). I server globali di `~/.claude.json` — che ogni sessione Claude Code carica, chat di Studio incluse — sono mostrati sotto in una scheda in **sola lettura**: si gestiscono con `claude mcp` dal terminale, e `~/.claude.json` resta l'unica fonte di verità. Un server Studio omonimo di uno globale mostra un avviso, perché nelle chat di Studio la sua definizione sostituisce quella globale. MCP locali a comando e MCP remoti via URL vengono iniettati nella prossima chat Studio senza riavviare lo stack. Con Accesso LAN attivo, tutti gli utenti remoti condividono la stessa configurazione MCP lato server e gli stessi permessi.
- **Impostazioni**: editor grafico (o JSON grezzo) di `~/.ccllrun/config.json`, con sezioni Base/Avanzate, etichette e tooltip localizzati (`it`, `en`, `es`, `fr`, `de`, `pt`) e unità esplicite per token/slot. L'interfaccia usa "LLM grande" e "LLM piccolo", anche se le chiavi interne restano `big` e `small`. Dopo aver modificato i parametri dei server, premi Riavvia.
- **Log** live di big/small/proxy.
- **Info** con versione 0.1.2, email dell'autore, copyright e licenza MIT.
- **Modelli**: cerca modelli GGUF e MLX su Hugging Face, scarica i file con l'avanzamento e impostali come LLM grande o piccolo.
- **Ricerca**: cerca sul web, apri le fonti e allega estratti alla chat.
- **Skills**: le skill e i comandi locali disponibili per la chat.
- **Pannello laterale**: anteprima dei file e terminale, accanto alla chat. Il terminale si apre solo sul computer che esegue Studio.
- **Niente interruzioni per errore**: ricaricare l'interfaccia, *Ferma*, *Riavvia* e *Riavvia Studio* chiedono conferma se c'è una risposta in corso.

### Accesso LAN

La pagina Stato include un interruttore **Accesso LAN** (chiave di configurazione `studio_lan_enabled`). Normalmente tutto ccllrun ascolta su `127.0.0.1`, cioè è raggiungibile solo dal Mac su cui gira. Quando cambi lo stato dell'interruttore compare il pulsante **↻ Riavvia Studio**: riavvia il solo server di Studio (i modelli restano attivi) per metterlo in ascolto su `0.0.0.0`, aprendo alla rete locale:

- **La dashboard**: qualsiasi dispositivo in rete (un altro Mac, un iPad, un telefono) può aprire `http://<ip-del-mac>:8770` e usare l'intera UI di Studio — chat, stato, impostazioni, log e anteprima dei file. Fa eccezione il terminale integrato, che funziona solo sul Mac che esegue Studio.
- **L'API di inferenza**: Studio inoltra `/v1` al proxy locale (`proxy.py`, che resta in ascolto solo su `127.0.0.1`). Claude Code su un'altra macchina può quindi usare i tuoi modelli, con lo stesso instradamento sull'LLM piccolo, la stessa conversione dei PDF e la stessa prompt cache che ha sul Mac; i client OpenAI-compatibili possono usare `http://<ip-del-mac>:8770/v1` come base URL. I server dei modelli non vengono mai esposti direttamente.

Sull'altra macchina, usa i valori di `model_big`, `model_small` e `ctx_big` della tua configurazione:

```bash
ANTHROPIC_BASE_URL=http://<ip-del-mac>:8770 \
ANTHROPIC_AUTH_TOKEN=sk-local \
ANTHROPIC_MODEL=qwen-big \
ANTHROPIC_DEFAULT_HAIKU_MODEL=small-fast \
CLAUDE_CODE_MAX_CONTEXT_TOKENS=98304 \
CLAUDE_CODE_ATTRIBUTION_HEADER=0 \
claude
```

`98304` è il valore predefinito di `ctx_big`. Se `parallel` è maggiore di 1, dividilo per il numero di slot; con MLX usa il contesto del modello.

I file e i comandi restano sulla macchina dove gira Claude Code: sul Mac avviene solo l'inferenza. Con un solo slot parallelo, le richieste di più client aspettano il proprio turno e si contendono la stessa prompt cache.

**Attenzione: non c'è autenticazione.** Chiunque sulla rete può chattare con i tuoi modelli, leggere file e log, modificare la configurazione e **far eseguire comandi a Claude Code sul tuo Mac** con il tuo utente, dalla chat di Studio. Il blocco del terminale non lo impedisce. Abilita l'accesso LAN solo su reti fidate; altrove lascialo spento (il default, "solo localhost").

La pagina Stato è volutamente operativa: se lo stack è attivo solo in parte, o se processi bloccati occupano ancora le porte attese, Studio chiede a ccllrun di ripulire e riavviare l'intero stack invece di fidarsi di uno stato incoerente. Nell'inferenza locale basta un server rimasto bloccato per far sembrare attiva l'interfaccia mentre Claude Code non può lavorare davvero.

### Cartelle remote e limiti delle sessioni LAN

Studio non può far lavorare Claude Code direttamente su cartelle che esistono solo sul disco del dispositivo client. Il processo `claude` gira sul Mac che ospita Studio e ha bisogno di percorsi reali su quel filesystem. Per lavorare da più dispositivi le opzioni pratiche sono:

- tenere i progetti in una cartella sincronizzata presente su entrambe le macchine, per esempio kDrive, e selezionare in Studio il percorso lato server;
- condividere al volo una cartella del client via SMB, montarla sul Mac server e selezionarla da `/Volumes`;
- creare spazi di lavoro lato server per singolo utente quando Studio avrà autenticazione e autorizzazione reali.

La modalità LAN attuale resta un'infrastruttura per utente singolo/rete fidata. Include protezioni importanti — localhost di default, interruttore LAN esplicito, schede di approvazione isolate per token — ma **non** è ancora un sistema multiutente sicuro. Una futura versione multiutente dovrà introdurre login e sessioni, cartelle radice per utente e controlli lato server sugli endpoint di navigazione, chat, file e MCP.

### Compilazione e Gatekeeper (firma del codice)

Compilata dai sorgenti con `make`, l'app si apre normalmente, senza avvisi.

#### App scaricata: prima apertura

L'app nelle [release](https://github.com/robertobissanti/ccllrun/releases) ha una firma ad hoc, non un Apple Developer ID, quindi macOS la blocca la prima volta. Aprila una volta, poi vai in **Impostazioni di Sistema → Privacy e sicurezza** e scegli **Apri comunque**. Oppure, dal terminale:

```bash
xattr -dr com.apple.quarantine "/Applications/ccllrun Studio.app"
```

Se preferisci evitarlo, compilala dai sorgenti: bastano pochi secondi. Per chi mantiene il progetto, `make dist` crea i file della release dall'ultimo commit.

> Ricompilare dopo ogni `git pull` è comunque buona pratica: `make` aggiorna anche le copie di `server.py`, `ccllrun` e della web UI incorporate nell'app.

## Configurazione

Precedenza (dal più debole al più forte): **default interni → `~/.ccllrun/config.json` → env `ccllrun_*` → flag CLI**. Tutte le chiavi sono opzionali, i percorsi supportano `~`. Vedi `config.example.json`.

### Tutte le chiavi di configurazione

| Chiave | Env | CLI | Default | Descrizione |
|---|---|---|---|---|
| `big_gguf` | `ccllrun_GGUF_BIG` | `--big-gguf` | Qwen3.6-35B-A3B Q4_K_XL | file dell'LLM grande |
| `small_gguf` | `ccllrun_GGUF_SMALL` | `--small-gguf` | history-9b Q4_K_M | file dell'LLM piccolo (per disattivarlo usa `no_small`: un valore vuoto qui lascia il default) |
| `backend` | `ccllrun_BACKEND` | `--backend` | `llama.cpp` | backend runtime (`llama.cpp` per GGUF, `mlx-lm` per cartelle MLX) |
| `big_mlx` | `ccllrun_MLX_BIG` | `--big-mlx` | `""` | cartella MLX dell'LLM grande |
| `small_mlx` | `ccllrun_MLX_SMALL` | `--small-mlx` | `""` | cartella MLX dell'LLM piccolo |
| `no_small` | — | `--no-small` | `false` | non avviare l'LLM piccolo |
| `model_big` | `ccllrun_MODEL_BIG` | — | `qwen-big` | alias API dell'LLM grande |
| `model_small` | `ccllrun_MODEL_SMALL` | — | `small-fast` | alias API dell'LLM piccolo |
| `ctx_big` | `ccllrun_CTX_BIG` | `--ctx` | 98304 | contesto dell'LLM grande, in token (**diviso per `parallel`**) |
| `ctx_small` | — | — | 32768 | contesto dell'LLM piccolo, in token (**diviso per `parallel_small`**) |
| `batch` | — | — | 2048 | batch size del big (`-b`) |
| `batch_small` | — | `--batch-small` | `""` (= `batch`) | batch dello small; abbassalo per alleviare la pressione sulla KV cache dello small |
| `ubatch` | — | `--ubatch` | `""` (= `batch`) | micro-batch di prefill del big (`-ub`); abbassalo per ridurre la memoria di picco nel prefill |
| `ubatch_small` | — | `--ubatch-small` | `""` (= `batch_small`) | `-ub` dello small; **deve essere ≤ `batch_small`** (non eredita `ubatch`) |
| `cache_reuse` | — | `--cache-reuse` | 256 | gap minimo per riusare la KV cache attorno a un blocco rimosso/editato; alzalo solo se vedi cache-miss su conversazioni compattate |
| `cache_reuse_small` | — | `--cache-reuse-small` | `""` (= `cache_reuse`) | come sopra, per lo small |
| `kv_type` | `ccllrun_KV_TYPE` | `--kv` | `q8_0` | quantizzazione KV cache (`f16`/`q8_0`/`q4_0`) — `q8_0` dimezza la memoria |
| `ngl` | — | — | 99 | layer su GPU (99 = tutti) |
| `parallel` | — | `--parallel` | 1 | slot paralleli del big (>1 divide il contesto per slot) |
| `parallel_small` | — | `--parallel-small` | `""` (= `parallel`) | slot paralleli dello small; tienilo a 1 così ogni richiesta ha tutto `ctx_small` |
| `reasoning_budget` | — | — | 4096 | token massimi di ragionamento |
| `reasoning_effort` | — | `--reasoning-effort` | `""` (default del template) | `off` / `low` / `high` / `xhigh`; `off` → `--reasoning off`, gli altri → `--reasoning-effort` (solo llama.cpp) |
| `reasoning_effort_small` | — | `--reasoning-effort-small` | `""` (= `reasoning_effort`) | idem, per il modello piccolo |
| `spec_mtp` | — | `--mtp` / `--no-mtp` | `false` | speculative decoding MTP se il GGUF ha un layer MTP (sempre attivo se il nome contiene `MTP`) |
| `presence_penalty` | — | — | 1.5 | anti-ripetizione (abbassare se il codice esce degradato) |
| `mmproj` | `ccllrun_MMPROJ` | `--mmproj` | `""` (autodetect) | projector visione; `"off"` per disattivare |
| `mmproj_small` | `ccllrun_MMPROJ_SMALL` | `--mmproj-small` | `""` | projector visione dell'LLM piccolo; vuoto = niente visione sul piccolo |
| `pdf_mode` | `ccllrun_PDF_MODE` | `--pdf-mode` | `hybrid` | `text` / `image` / `hybrid` |
| `proxy_port` | `ccllrun_PROXY_PORT` | `--port` | 8765 | porta del proxy |
| `big_port` | `ccllrun_BIG_PORT` | — | 8001 | porta llama-server big |
| `small_port` | `ccllrun_SMALL_PORT` | — | 8002 | porta llama-server small |
| `embed_gguf` | — | — | `""` | GGUF di embedding opzionale; se valorizzato avvia un terzo server che espone `/v1/embeddings` via proxy (ricerca semantica / RAG). Un GGUF non-embedding qui viene solo segnalato, mentre in big/small viene rifiutato |
| `embed_port` | — | — | 8003 | porta llama-server embedding |
| `model_embed` | — | — | `embed` | alias API del modello embedding |
| `embed_batch` | — | — | 8192 | batch e contesto del server embedding, in token; deve coprire il chunk più lungo |
| `kb_dir` | — | — | `""` | cartella di knowledge base passata a Claude Code con `--add-dir` nelle sessioni avviate dalla CLI, se esiste; in Studio aggiungi la cartella alla chat |
| `llama_bin` | `ccllrun_LLAMA_BIN` | — | `llama-server` | binario llama-server |
| `mlx_bin` | `ccllrun_MLX_BIN` | — | `mlx_lm.server` | binario del server MLX |
| `extra_big_flags` | — | — | `""` | flag extra per il big, es. `"--mlock --kv-unified"` |
| `extra_small_flags` | — | — | `""` | flag extra per lo small, es. `"--jinja"` (necessario per il tool calling dei subagent su llama.cpp). Un `--chat-template-file` scritto per un altro tipo di modello (es. quello di Qwen su Gemma 4, che dà risposte vuote) viene ignorato con un avviso; vale anche per `extra_big_flags` |
| `cc_auto_compact_window` | — | — | 115000 | soglia di auto-compact di Claude Code, minimo 100000. Con llama.cpp Claude Code la limita anche al contesto reale (`ctx_big`), ed è questo che conta con i default; con un `ctx_big` più grande tienila un po' sotto |
| `cc_max_output_tokens` | — | — | 32000 | output massimo di Claude Code |
| `cc_tool_search` | — | — | `false` | attiva la tool search di Claude Code (prefill più veloce con molti server MCP; opzione d'avvio) |
| `cc_subagent_small` | — | — | `true` | con tool search attiva, i subagent girano sul modello small (`CLAUDE_CODE_SUBAGENT_MODEL`) |
| `cc_max_file_gb` | — | — | 20 | dimensione massima (GiB) di ogni file scritto da Claude Code e dai suoi comandi; un processo in loop viene fermato prima di riempire il disco (`0` = nessun tetto; alzalo per scaricare da Claude modelli più grandi) |
| `studio_markdown` | — | — | `true` | rendering markdown nella chat di Studio |
| `studio_autostart` | — | — | `true` | Studio avvia lo stack all'apertura |
| `studio_lan_enabled` | — | — | `false` | espone Studio sulla LAN al prossimo avvio; usare solo su reti fidate |

Il ragionamento alla base di questi parametri — la separazione big/small, la distinzione tra contesto, memoria e cache, la stabilità della prompt cache e `cc_auto_compact_window` — è spiegato nelle **Note di design** più avanti.

> **Su `cc_tool_search`.** La tool search di Claude Code (`ENABLE_TOOL_SEARCH`) invia solo pochi tool per chiamata e carica gli altri al bisogno: con molti server MCP collegati il prefill diventa molto più veloce. Si attiva automaticamente solo su un endpoint diretto Anthropic, quindi dietro un proxy va abilitata manualmente. Il proxy inoltra i blocchi `tool_reference` su cui si basa questa funzionalità, garantendone il funzionamento completo. Si comporta come **opzione d'avvio**: nella chat di Studio il valore viene bloccato al primo turno della conversazione (cambiarlo a metà comprometterebbe le tool call in corso) e ccllrun imposta `ENABLE_TOOL_SEARCH` di conseguenza, scavalcando quanto presente nel `settings.json` globale. È disattivata di default: attivala se hai molti server MCP e vuoi un prefill più veloce.

> **Funzioni abbinate alla tool search.** Con la tool search attiva, ccllrun aggiunge due comportamenti. Il primo: aggiunge in coda al system prompt del modello big una riga con i **nomi** dei server MCP configurati (letti da `~/.claude.json`, più il `mcp_servers.json` di Studio nell'app) — solo i nomi, mai gli schemi dei tool, che restano differiti. I modelli locali non seguono in modo affidabile i promemoria sui tool differiti: senza questa nota tendono a negare che i server MCP esistano o a cercare nei file di configurazione; con la nota sanno cosa è disponibile dal primo turno e caricano solo i tool del server pertinente con una query `ToolSearch` mirata (`+<nome server>`), mantenendo leggero il prefill (~11k token di base di Claude Code anziché sommarvi tutti gli schemi MCP). La nota rimane nel system prompt, reinviato a ogni turno, quindi sopravvive all'auto-compact. Il secondo: con `cc_subagent_small` (default `true`) imposta `CLAUDE_CODE_SUBAGENT_MODEL` sul modello small, così i subagent (Explore, general-purpose, …) eseguono il loro prefill sul server small; questa impostazione viene saltata se il modello small è disattivato (`no_small`), e le versioni meno recenti di Claude Code (< 2.1.196) possono ignorare la variabile. Entrambi i comportamenti non hanno effetto con la tool search disattivata, caso in cui tutti gli schemi vengono comunque inviati in anticipo. Due note pratiche: caricare i tool di un server a metà conversazione cambia il prefisso serializzato, quindi quel turno paga un cache-miss una tantum sulla prompt cache — meglio un caricamento mirato rispetto a ricerche esplorative; inoltre, affinché i subagent possano chiamare tool sul modello small, il llama-server dello small deve avere il tool calling attivo — imposta `extra_small_flags: "--jinja"` (llama.cpp applica il chat template del modello, e quindi il tool calling, solo con `--jinja`).

### Note di design — a *cosa serve* ogni gruppo di opzioni

La tabella sopra è un elenco piatto; questa sezione spiega il ragionamento dietro ciascuna famiglia di opzioni, così da regolarle in modo mirato invece che per tentativi.

**Due LLM, due budget.** Claude Code parla con due endpoint: l'*LLM grande* gestisce il ragionamento e il codice vero e proprio, mentre un *LLM piccolo* si occupa delle chiamate frequenti e usa-e-getta (titoli delle conversazioni, sotto-attività leggere). Nel codice e nella configurazione si chiamano ancora `big` e `small`, ma nell'interfaccia utente vengono mostrati come LLM grande e LLM piccolo per chiarirne il ruolo. Hanno profili di carico molto diversi, perciò hanno **limiti indipendenti**: `ctx`, `batch`, `ubatch`, `parallel` e `cache_reuse` esistono in versione big e `*_small`. Le chiavi `*_small` ereditano il valore del big quando sono vuote, così non si rompe nulla se le ignori. *Perché conta:* prima di questa separazione l'LLM piccolo ereditava silenziosamente le impostazioni dell'LLM grande — incluso un numero di slot `parallel` che divideva il suo `ctx_small`, già più ridotto, in fette troppo strette per i prompt reali, generando `Context size has been exceeded` in `llama-small.log`. Impostare `parallel_small: 1` dà a ogni richiesta dell'LLM piccolo tutto il contesto. Il vantaggio è un LLM piccolo che non va più in errore sotto carico, senza sacrificare il throughput dell'LLM grande.

**Contesto vs. memoria vs. cache — tre leve indipendenti.** Sembrano simili ma risolvono problemi diversi, e confonderle è la causa tipica di una cattiva taratura:
- `ctx_*` è *quanta conversazione ci sta*. Con `parallel > 1` llama-server lo divide tra gli slot, quindi il contesto effettivo per richiesta è `ctx / parallel`.
- `ubatch` (micro-batch di prefill) è *la memoria di picco durante il prefill*. Abbassarlo riduce leggermente la velocità di prefill in cambio di un picco di memoria più basso — la leva giusta quando i prompt lunghi causano `failed to find a memory slot`. Deve restare `≤ batch`, motivo per cui `ubatch_small` si allinea a `batch_small` invece di ereditare l'`ubatch` del big.
- `cache_reuse` è *il riuso del prefisso*. È il gap minimo che llama-server tollera per riusare la KV cache attorno a un blocco cambiato a metà conversazione (es. dopo un auto-compact). Migliora la latenza sulle cronologie modificate e ha effetto quasi nullo quando il prefisso è già identico.

**Stabilità della prompt cache (il guadagno invisibile).** Claude Code è stateless: reinvia l'intera cronologia a ogni turno e llama-server salta il ricalcolo solo del prefisso *identico byte per byte*. Il proxy normalizza la cronologia in forma canonica: le tool call sono serializzate con chiavi ordinate e **senza l'`id` opaco Anthropic** (che cambia tra le richieste e prima rompeva la corrispondenza). *Perché conta:* con un prefisso instabile, ogni turno rieseguiva il prefill dell'intero prompt; con questa correzione, un secondo turno misurato è sceso da **~7957 a 17 token rielaborati (~0.2%)**. È latenza pura risparmiata su ogni sessione multi-turno, ed è ciò che rende sensato tarare `cache_reuse`. Vedi `test/PROMPTCACHE.md`.

**Contesto su misura (`cc_auto_compact_window`).** Claude Code presume una finestra da 1M per un ID di modello che non riconosce (200k prima della v2.1.323); con llama.cpp ccllrun dichiara anche quella reale (`CLAUDE_CODE_MAX_CONTEXT_TOKENS` = `ctx_big`, a meno che tu non esporti già quella variabile; in Studio serve `ctx_big` nel file di configurazione). Senza questa impostazione, un modello locale supererebbe il proprio limite e la richiesta fallirebbe. Questa chiave fa compattare prima: accetta almeno 100000 ed è limitata alla finestra dichiarata, quindi fa differenza solo se `ctx_big` è più grande. Con MLX la finestra non viene dichiarata: se il contesto del modello è più piccolo di questa soglia, imposta tu `CLAUDE_CODE_MAX_CONTEXT_TOKENS`.

**Due backend, un'unica interfaccia.** ccllrun esegue file GGUF via `llama.cpp` o cartelle MLX via `mlx_lm.server`, scelti con `backend`. I modelli GGUF e MLX si configurano separatamente (`*_gguf` vs `*_mlx`) e vengono validate solo le impostazioni del backend attivo. I parametri `batch`/`ubatch`/`cache_reuse` sono **solo per llama.cpp** — `mlx_lm.server` non ha questi flag (batch dinamico, contesto dal modello), quindi `ctx_big` e `ctx_small` non hanno effetto su MLX: lì si agisce dal lato di Claude Code, con `cc_auto_compact_window` e `CLAUDE_CODE_MAX_CONTEXT_TOKENS`. Il proxy compensa anche le particolarità di MLX: trasmette ragionamento e testo man mano che vengono generati, recupera le tool call che il server MLX emette come testo semplice (anche spezzate tra più chunk) e inoltra ogni tool call intera a fine turno, così l'uso dei tool funziona allo stesso modo su entrambi i backend.

**Documenti e visione.** `pdf_mode` decide come i blocchi `document` raggiungono un modello locale solo-testo: `text` estrae il testo, `image` rasterizza le pagine, `hybrid` estrae il testo e rasterizza solo quando ce n'è troppo poco (`CCRUN_PDF_TEXT_MIN`). Immagini e screenshot funzionano quando un projector `mmproj-*.gguf` sta accanto al GGUF, compresi quelli che il modello apre con un tool (Read su un PNG). Senza, le immagini nei risultati dei tool sono sostituite da una breve nota e un'immagine incollata dà errore. Un'immagine che il server non sa leggere (WebP con llama.cpp) viene esclusa automaticamente.

**Qualità di generazione.** `kv_type` quantizza la KV cache (`q8_0` ne dimezza la memoria con perdita trascurabile — il default che lascia spazio a un contesto più grande); `reasoning_budget` limita i token di ragionamento; `presence_penalty` combatte la ripetizione ma degrada il codice se spinto troppo, perciò è esposto per la taratura per-modello.

**Embedding e la guardia anti-embedding.** I modelli di embedding trasformano il testo in vettori invece di generare testo — non hanno un token di stop, quindi se ne metti uno come `big_gguf`/`small_gguf` non smette mai di generare e va in loop. ccllrun **rileva** i GGUF di embedding (dal metadato `<arch>.pooling_type`) e si rifiuta di usarli negli slot big/small, mostrando un errore chiaro invece di entrare in un loop silenzioso; anche il setup doctor di Studio lo segnala. I modelli di embedding restano utili — ricerca semantica e RAG su normative, datasheet e codice — perciò dispongono di uno slot dedicato opzionale: imposta `embed_gguf` e ccllrun avvia un terzo server, esposto come `/v1/embeddings` via proxy (una richiesta a quel percorso restituisce `503` se nessun modello di embedding è configurato). Il vantaggio: ciò che prima causava un loop infinito diventa un endpoint di ricerca semantica utilizzabile, su una porta dedicata, senza interferire con la chat.

### Variabili d'ambiente del proxy

| Variabile | Default | Descrizione |
|---|---|---|
| `CCRUN_PDF_MAX_PAGES` | 10 | pagine massime nella rasterizzazione PDF |
| `CCRUN_PDF_DPI` | 150 | DPI di rasterizzazione |
| `CCRUN_PDF_TEXT_MIN` | 40 | caratteri minimi per tenere il testo estratto in modalità `hybrid` |
| `CCRUN_KEEP_THINKING` | 1 | reinvia a llama.cpp il ragionamento precedente del modello (il template di Qwen4 se lo aspetta; quei token sono già nella KV cache, quindi il prefisso continua a combaciare); `0` lo toglie come prima. Ignorato in modalità MLX/OpenAI |
| `CCRUN_OPENAI_IMAGES` | `auto` | modalità MLX/OpenAI: le immagini (anche nei risultati dei tool, es. uno screenshot aperto con Read, e le pagine PDF rasterizzate) partono come `image_url`; se il server le rifiuta, come fa `mlx_lm.server`, il proxy riprova con un segnaposto di testo e se lo ricorda per 5 minuti. `0` usa sempre il segnaposto |
| `CCRUN_OPENAI_TOOLS` | `text` | modalità MLX/OpenAI, come il modello vede le chiamate precedenti ai tool e i relativi risultati: `text` funziona con ogni chat template (le chiamate parallele sono numerate, così ogni risultato si abbina alla sua); `native` usa `tool_calls` + `role=tool`, meglio se il template del modello supporta i tool, e ripiega su `text` se il server lo rifiuta |
| `CCRUN_REPEAT_LIMIT` | 3 | chiamate consecutive identiche allo stesso tool con lo stesso risultato, oltre le quali le ripetizioni vengono accorpate (il modello vede solo le prime 2 e una nota per cambiare approccio); `< 2` disattiva |
| `CCRUN_REPEAT_BREAK` | 6 | ripetizioni identiche in coda allo storico oltre le quali il proxy chiude il turno da sé invece di chiamare il modello; `0` disattiva |
| `CCRUN_CRASH_HINT` | 1 su macOS | quando un comando termina a causa di un segnale (codice di uscita 133, 134, 138 o 139, `Trace/BPT trap: 5`, `Segmentation fault: 11`…), il primo risultato di questo tipo riceve una nota con il comando che stampa lo stack dal crash report di macOS; una pipeline semplice (`./x \| head`) nasconde il codice di uscita, quindi non viene rilevata; `0` disattiva |

### Variabili d'ambiente di Studio

| Variabile | Default | Descrizione |
|---|---|---|
| `STUDIO_PORT` | 8770 | porta della dashboard |
| `STUDIO_HOST` | 127.0.0.1 | indirizzo di ascolto (`0.0.0.0` per l'accesso LAN) |
| `CCLLRUN_BIN` | autodetect | percorso dello script `ccllrun` |
| `CLAUDE_BIN` | autodetect | percorso del binario `claude` |

### Taratura di ubatch

```bash
ccllrun stop            # la misura vuole la GPU tutta per sé
ccllrun tune            # LLM grande; `ccllrun tune small` per il piccolo
```

Solo llama.cpp. Esegue `llama-bench` sul modello configurato con le stesse impostazioni del server (flash attention, layer in GPU, tipo di KV, flag extra che contano), tre giri in ordine alternato su 256, 512, 1024 e 2048 (`--values 512,1024` per sceglierli), di solito 2–5 minuti. Tra i valori pari al più veloce entro il rumore misurato (almeno 1%) vince il **più piccolo**, perché il buffer di prefill cresce in proporzione a `ubatch`. Se le misure sono troppo instabili non propone nulla.

Non scrive nulla senza conferma (`--save` salta la domanda). Cambia solo `ubatch` (o `ubatch_small`), oltre al batch qualora risultasse inferiore al micro-batch; in quel caso un `batch_small` ereditato viene fissato al valore precedente, così l'LLM piccolo non cambia. Il file precedente resta in `config.json.bak.tune`. Se la riga di comando o l'ambiente cambiano un parametro usato dalla misura (modello, batch, ubatch, tipo di KV, layer in GPU, flag extra), misura ma non salva; lo stesso se uno di questi parametri cambia nel file durante la misura.

`llama-bench` carica un solo modello con un contesto corto: con tutti i modelli caricati la memoria è molto più stretta. Se il Mac va in swap, o il log dice `failed to find a memory slot`, torna al valore più piccolo. Esempio (M1 Ultra, Qwen4-35B-A3B Q4_K_M): 256 → 727 t/s, 512 → 868, 1024 → 945, 2048 → 937: vince 1024, con metà del buffer di 2048.

Dopo ogni modifica ai parametri dei server: `ccllrun stop` e riavvio (o Studio → Stato → Riavvia) — altrimenti il controllo di stato riusa i server attivi con i vecchi parametri.

## File e log

```
~/.ccllrun/                 ← creata automaticamente al primo avvio
├── proxy.py                # installato/aggiornato dal repo
├── config.json             # configurazione (opzionale)
├── mcp_servers.json        # server MCP gestiti da Studio (opzionale)
├── venv/                   # creato al primo avvio
├── llama-big.log/.pid
├── llama-small.log/.pid
└── proxy.log
```

## Risoluzione problemi

- **`image input is not supported … mmproj`** → manca il projector: scarica `mmproj-*.gguf` nella cartella del GGUF big. Poi `ccllrun stop` e riavvia.
- **`exceeds the available context size` / `Context size has been exceeded` / `failed to find a memory slot` in `ccllrun logs big`** → `parallel > 1` divide `ctx_big` tra gli slot: riportalo a 1 o aumenta `ctx_big`.
- **stessi errori in `ccllrun logs small`** → lo small divide `ctx_small` tra gli slot `parallel_small` (eredita `parallel` se non impostato). Imposta `parallel_small: 1` così ogni richiesta ha tutto `ctx_small`. Se l'errore riguarda il memory slot, abbassa anche `batch_small`/`ubatch_small` (`ubatch_small` ≤ `batch_small`).
- **`qwen-big non pronto`** → guarda `ccllrun logs big` (spesso memoria insufficiente: riduci `ctx_big` o usa `kv_type: q8_0`; oppure percorso del GGUF errato).
- **Errori `kIOGPUCommandBufferCallbackErrorOutOfMemory`** → contesto troppo grande per la memoria: riduci `ctx_big` o usa `kv_type: q8_0`.
- **I PDF arrivano come `[PDF rimosso]`** → `~/.ccllrun/venv/bin/pip install pymupdf`.
- **Output ripetitivo o codice degradato** → abbassa `presence_penalty` (1.0 o 0).
- **`unknown pre-tokenizer type: 'qwen4'`** → llama.cpp è precedente alla 1.1.1: aggiornalo (`brew upgrade llama.cpp`), oppure fuori da ccllrun aggiungi `--override-kv tokenizer.ggml.pre=str:qwen35`.
- **`Conflicting thinking settings` (HTTP 500)** → qualcosa ha passato `reasoning_effort=off` senza `enable_thinking=false`; usa invece `reasoning_effort: "off"` nella config (diventa `--reasoning off`).
- **L'interfaccia di Studio sembra obsoleta** → barra laterale → *Ricarica UI* (chiede conferma se c'è una risposta in corso).

## Roadmap

- [ ] **Stima della memoria nella pagina *Modelli***: indicare se un modello rientra nella memoria disponibile (pesi + KV cache al contesto scelto) prima di scaricarlo.
- [ ] Cambio modello al volo senza riavvio dello stack.
- [ ] Finestra nativa di Studio su Linux (la CLI e Studio come web app funzionano già).

## Autore

**Roberto Bissanti** ([roberto.bissanti@gmail.com](mailto:roberto.bissanti@gmail.com)) è un ingegnere aerospaziale che lavora nel settore delle energie rinnovabili, con esperienza specifica nei sistemi stand-alone integrati multifonte. ccllrun nasce dall'esigenza pratica di usare Claude Code su hardware proprio (Mac Studio M1 Ultra), con documenti tecnici, dati di progetto e codice che non lasciano mai la macchina.

## Crediti e licenza

- Licenza **MIT** — vedi [LICENSE](LICENSE).
- Il wrapper nativo di Studio (launcher C++ + WKWebView, `studio/native/webview.h`) e l'impostazione della dashboard derivano da **[DStudio](https://github.com/sk8erboi17/DStudio)** di **Giuseppe Perrotta** (BSD-3-Clause, vedi `studio/native/LICENSE.DStudio`). Grazie!
- Studio include **MathJax 3** per il rendering SVG offline delle formule LaTeX nella chat.
- Motore: [llama.cpp](https://github.com/ggml-org/llama.cpp) · Agente: [Claude Code](https://docs.anthropic.com/claude-code) · Modelli: [Qwen](https://huggingface.co/Qwen) quantizzati da [unsloth](https://huggingface.co/unsloth).
