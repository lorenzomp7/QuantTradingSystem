# QuantTradingSystem

Sistema didattico di trading quantitativo in Python ≥ 3.10: strategie registrate
per nome (medie mobili, RSI/MACD fuzzy), backtest vettorizzato (pandas/NumPy), paper broker e dashboard
FastAPI. Dashboard su GitHub Pages; bot ogni ora su GitHub Actions (stato nel branch
`bot-state`, backtest nel browser con Pyodide) oppure, con la variabile `USA_VM` = `true` (IP dal secret `VM_HOST`), API e bot in Docker su una VM Oracle
Cloud Always Free (`Dockerfile`, `deploy/`, workflow in `.github/workflows/`), con Render di riserva come in BoatRadar
(dashboard che passa da sola a Render, bot a staffetta in `core/standby.py`, `sentinella.yml`). Lavora su `main_claude` salvo indicazione diversa.

## Struttura

- `strategy/quant_model.py`: segnali, backtest, metriche e registro delle strategie (`strategy_names`,
  `make_strategy`, `strategy_from_params`; `/api/strategies`). È il cuore del progetto.
- `core/engine.py`: ciclo asincrono dati → strategia → broker.
- `execution/broker.py`: `PaperBroker` (predefinito); Alpaca e ccxt sono segnaposto.
- `utils/data_fetcher.py`: Yahoo Finance con cache e serie mock deterministica (GBM).
- `main.py`: API e dashboard (`templates/dashboard.html`); `config.py`: variabili d'ambiente.
- `config/bot.json`: regole di trading del bot (26 chiavi, stessi nomi delle variabili d'ambiente), lette da
  `config.py` con l'ordine predefinito → file → variabile d'ambiente (vince l'ambiente; `BOT_RULES_FILE`, `off` =
  nessun file). Chiave sconosciuta o tipo sbagliato fermano l'avvio. Restano solo ambiente chiavi, broker,
  archivio, staffetta, lavori e CORS. Mai `config/__init__.py` (oscurerebbe `config.py`). Su VM, Render e Actions le
  variabili di `deploy/compose.yml`, dei workflow e di `render.yaml` vincono sul file finché non si tolgono.
- `tests/`: pytest; `conftest.py` forza dati mock e nessuna chiamata di rete.

## Comandi

| Scopo | Comando |
|---|---|
| Dipendenze | `python -m pip install -r requirements-dev.txt` |
| **Verifica standard** | `python -m pytest -q` (alcuni minuti: circa 4 sulla macchina del cloud; gira anche in CI) |
| Avvio locale | `cp .env.example .env` poi `uvicorn main:app --reload --port 10000` |
| Dati senza rete | `DATA_SOURCE=mock` |
| Salute della fonte dati | `python -m utils.data_health` (usa la rete; esce con 1 se Yahoo non risponde) |
| Prova della dashboard nel browser | `bash tools/smoke_dashboard.sh`; `PAGES=1` per pagina e API su origini diverse come su GitHub Pages (agent-browser; senza CDN: `ALLOW_NO_CHARTJS=1` o `CHARTJS_FILE=…/chart.umd.js`) |
| Prova della dashboard statica (Pages senza VM) | `bash tools/smoke_static.sh` (Pyodide dal CDN; senza rete `PYODIDE_DIR=` cartella estratta dalla release di Pyodide 314.0.8) |
| Confronto con Vibe-Trading | `python tools/compare_external.py --vibe-python <python con vibe-trading-ai>` (ambiente separato, Python ≥ 3.11) |
| Confronto con Backtesting.py e Backtrader | `QTS_COMPARE_PYTHON=<python con requirements-compare.txt> python tools/compare_external.py --engine backtesting backtrader` (ambiente separato; esce con 0 uguale, 1 «DIVERSO», 2 uso o libreria mancante, 3 errore; test: `python -m pytest -q -m external`, saltati se le librerie mancano) |
| Benchmark della griglia | `python tools/bench_grid.py` (ciclo contro vettorizzata; profilo: `flameox capture --provider py-spy --operation rank_cpu_hotspots -- python tools/bench_grid.py --mode loop --repeat 1`) |
| Schede delle app di riferimento | `bash tools/analyze_apps.sh` (sul computer con il telefono via adb; REA, JADX, Apktool; vedi `docs/app-analizzate/README.md`) |

Esegui la verifica standard prima di dichiarare finito un cambio. Riporta i
comandi davvero eseguiti e i loro esiti.

## Regole del progetto

- **Niente look-ahead**: la posizione al tempo t usa solo il segnale di t-1.
  Ogni modifica a segnali o backtest deve mantenerlo, con un test che lo provi.
  Il controllo per troncamento dei dati è in `strategy/lookahead.py` (`assert_no_lookahead`) e
  `tests/test_lookahead.py` lo applica a ogni strategia.
- I costi di transazione restano in punti base (`fee_bps`) e vanno applicati
  a ogni cambio di posizione.
- Le metriche (CAGR, Sharpe, Sortino, drawdown, win rate) vanno confrontate con
  il benchmark Buy & Hold sullo stesso capitale e periodo.
- Il broker predefinito è e resta `paper`: non abilitare ordini reali, non
  aggiungere chiavi API ai file e non cambiare `deploy/compose.yml` né i workflow di deploy senza richiesta.
- Gli stop della strategia nel bot (`STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`, `TRAILING_PCT`, spenti di norma) usano la
  regola del backtest a eventi con `execution="close"` (`_bar_exit`, dalla candela chiusa dopo quella
  dell'acquisto): una modifica a quella regola vale per entrambi e va con il test di parità
  (`tests/test_bot_exits.py`). `RISK_STOP_LOSS_PCT` è un'altra cosa: stop delle protezioni al prezzo del ciclo.
- I test non devono usare la rete: usa i dati mock.
- Per confrontare il backtest con librerie esterne (Vibe-Trading, Backtesting.py, Backtrader)
  usa stessi dati, commissioni, capitale, inizio e regole di esecuzione, e riporta le differenze:
  `tools/compare_external.py` lo fa per tutti e tre (`--engine vibe|backtesting|backtrader|all`;
  regole e tolleranze nel suo docstring). Backtesting.py (AGPL-3.0) e Backtrader (GPLv3+) sono
  solo strumenti di prova: stanno in `requirements-compare.txt`, in un ambiente separato, e
  girano in sottoprocesso dai runner di `tools/external_runners/` (dipendenze fissate in
  `constraints-compare.txt`). Mai in `requirements.txt`,
  `requirements-dev.txt`, nel `Dockerfile` o nei file del sito statico, e nessun codice copiato
  da loro (i runner e `requirements-compare.txt` finiscono nell'immagine perché `COPY . .` copia
  tutta la repo, ma lì nessuno installa né esegue le librerie). Equity e drawdown si confrontano dopo
  aver tolto lo scarto noto (1 − c²)^ingressi (equity entro 1e-6). Se un confronto dà «DIVERSO», non
  allargare le tolleranze: trova la regola che non coincide.
- Il sito senza server esegue `strategy/`, `utils/`, `backtest/`, `core/pipeline.py`, `execution/` e `web/` nel browser (Pyodide 314.0.8, che ha
  pandas 3 mentre il server usa pandas 2): niente import di rete, di FastAPI o di `config` a livello di
  modulo nei file di `PY_FILES` (`tools/build_static_site.py`), e `web/static_api.py` deve
  restituire esattamente ciò che danno `/api/backtest` e `/api/backtest/costs` (test e
  `tools/smoke_static.sh` lo controllano).
- Per scegliere parametri usa `strategy/research.py` (`walk_forward`): scelta solo sul
  training, test fuori campione e periodo finale riservato. Mai scegliere sul test.

## Procedure per gli agenti (`.claude/skills/`)

- **Verifiche nel browser**: usa `agent-browser` (non il Chrome personale); prima esegui
  `agent-browser skills get core` e usa una `--session` tua. Per la dashboard c'è già
  `tools/smoke_dashboard.sh` (e `tools/smoke_static.sh` per la modalità senza server):
  lanciali dopo ogni modifica a `templates/dashboard.html`
  o alle API che la alimentano (punti 19, 20 e 26 del Piano).
- **Sicurezza** (`security-and-hardening`): leggila prima di toccare `execution/broker.py`
  (ordini, broker reali, chiavi API), l'autenticazione `X-API-Key`, CORS o `config.py`.
- **Osservabilità** (`observability-and-instrumentation`): per log, metriche e avvisi del bot
  (punti 23 e 31 del Piano) e ogni volta che un errore del ciclo o un blocco degli ordini
  potrebbe passare inosservato: il bot gira da solo, senza i log di una piattaforma gestita.
