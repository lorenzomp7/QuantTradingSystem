---
name: strategy-change
description: Procedura per aggiungere o modificare una strategia, il backtest o le metriche di QuantTradingSystem senza introdurre look-ahead, costi sbagliati o confronti falsati. Usala per ogni modifica a strategy/quant_model.py, core/engine.py o all'endpoint /api/backtest.
---

# Modificare strategie e backtest

## 1. Prima di scrivere codice
- Leggi `strategy/quant_model.py` (`BaseStrategy`, `MovingAverageCrossover`, `compute_metrics`)
  e `tests/test_quant_model.py`, in particolare `test_backtest_has_no_lookahead`.
- Scrivi in una frase la regola della strategia: quando è long, quando è flat, con quali parametri.

## 2. Nuova strategia
- Una sottoclasse di `BaseStrategy` con `name` univoco e `generate_signals(data)` che
  restituisce una copia di `data` con almeno:
  - `signal`: posizione desiderata alla chiusura della barra (0 flat, 1 long)
  - `position`: `signal.diff()` (+1 BUY, -1 SELL, 0 hold)
- Il segnale della barra t usa solo dati fino a t compreso: niente `shift(-1)`, niente
  medie centrate, niente indicatori calcolati sull'intera serie e poi riusati indietro.
- Errori chiari (`ValueError`) per colonne mancanti o dati insufficienti, come la strategia esistente.
- Nuovi parametri in `StrategyParams` con validazione in `__post_init__`.
- `warmup_bars()`: indice della prima barra con tutti gli indicatori definiti (0 se non servono).
  Il backtest valuta strategia e Buy & Hold solo da lì.
- Non toccare `BaseStrategy.backtest`: applica già il ritardo di una barra e i costi.
- Registro (contratto I21): dichiara nel corpo della classe `params_class` (la sua dataclass, con tutti i
  campi di `COMMON_PARAM_FIELDS`), `label`, `description` e `param_specs` (un `ParamSpec` per ogni campo
  specifico, nello stesso ordine della dataclass, con tipo e limiti): così la strategia si registra da sola
  (`__init_subclass__`) e la scelgono per nome API e sito (`strategy=`, `GET /api/strategies`), studi e bot
  (`STRATEGY`, `STRATEGY_PARAMS`). Senza `params_class` nel corpo non si registra (le classi dei test).
  Nome già usato o `param_specs` incoerenti = `TypeError` all'import. Una strategia concreta in
  `strategy/` deve essere registrata (`tests/test_strategy_registry.py`). Training/test e griglia
  restano solo per le medie mobili (`web.studies.check_study_strategy`).
- Per costruire una strategia dai parametri usa `strategy_from_params(params)` o
  `make_strategy(nome, campi)`, non `MovingAverageCrossover(...)` scritto a mano.

## 3. Regole che non si cambiano
- La posizione detenuta in t è il segnale di t-1 (`shift(1)` in `backtest`).
- L'ordine si esegue all'open della barra t (`execution="next_open"`, predefinito): la barra
  d'ingresso rende open→close, quella d'uscita close precedente→open. `execution="close"`
  (close della barra del segnale) serve solo per confronto: non usarlo per presentare risultati.
- Rendimenti, costi, prezzi dei trade e posizione effettiva escono da una sola funzione,
  `position_path` (`position_returns` ne è l'involucro senza stop)
  (`strategy/quant_model.py`), usata anche da `research.window_returns` e, in matrice, da
  `optimization.sma_grid_vectorized`: una modifica alla formula va fatta lì.
- I costi sono `fee_bps` a ogni cambio di posizione, sulla barra d'esecuzione, in forma
  moltiplicativa: `(1 − fee_bps/10000)`.
- Stop loss, take profit e trailing stop (`stop_loss_pct`, `take_profit_pct`, `trailing_pct`, spenti
  di norma) stanno solo in `position_path`: livelli dal prezzo d'ingresso eseguito; gap all'apertura
  -> uscita all'open; candela che tocca stop e target -> stop (regola prudente); trailing dal massimo
  delle barre **precedenti**; barra d'ingresso con `next_open` solo minimo/massimo, uscita a
  min(livello, open) per stop e trailing (il livello supera l'open se s > sl/(1 − sl)); nessun controllo
  sulla barra dell'uscita da segnale; nessun rientro finché il segnale non torna a 0. Il bot li
  applica solo se impostati (`STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`, `TRAILING_PCT`) con la regola del
  backtest a eventi `close` (`core.pipeline.StrategyExits`, `EXIT_BOT_RULE`): dalla candela chiusa
  dopo quella dell'acquisto, vendita al livello, senza lente. Ogni modifica va con il test di prefisso
  (`test_stops_are_prefix_invariant`: `backtest(dati[:t+1])` = inizio di `backtest(dati)`) e con la
  parità bot = backtest a eventi `close` con gli stop (`tests/test_bot_exits.py`).
- `position_size_pct` < 100: a ogni BUY si investe quella quota della cassa e **non si ribilancia**
  fino alla vendita (`scale_exposure`, chiamata dopo i rendimenti al 100%; mai «quota × rendimento
  per barra»). Al 100% la funzione non si chiama e i risultati restano identici al bit. Il Buy &
  Hold resta al 100%; la griglia in matrice delega a `grid_search`.
- Un segnale che cambia sull'ultima barra non è un trade: va in `metrics["pending_order"]`.
- Il bot live (`core/engine.py`) in intraday usa solo barre chiuse: l'ultima barra in
  formazione si scarta prima di `latest_signal`.
- Il broker predefinito resta `paper`.

## 4. Test obbligatori (tests/test_quant_model.py)
- Segnali uguali alla definizione su dati costruiti a mano (come `test_signals_match_sma_definition`).
- Look-ahead: su una serie sempre crescente la prima barra con `signal == 1` non guadagna.
- Look-ahead per troncamento (`tests/test_lookahead.py`): `assert_no_lookahead(strategia, dati_mock)` di `strategy/lookahead.py` deve passare. Il test `test_every_strategy_has_no_lookahead` lo applica da solo a ogni sottoclasse concreta di `BaseStrategy`; per indicatori ricorsivi (EMA, RSI) o segnali a stato misura con `check_recursive` la dipendenza dallo storico e riportala.
- Esecuzione (`tests/test_execution.py`): su dati costruiti a mano il salto tra il close del
  segnale e l'open successivo non è guadagnato e i trade hanno data e open della barra d'esecuzione.
- Costi: con `fee_bps > 0` il rendimento è più basso che con `fee_bps = 0`.
- Parità con il backtest a eventi (`tests/test_event_driven.py`, `backtest/event_driven.py`): stessi
  trade e prezzi, equity uguale tolto il fattore noto delle commissioni (`expected_event_equity`).
  Se una modifica al vettorizzato la rompe, trova la regola diversa: non allargare le tolleranze.
- Parametri non validi e dati insufficienti sollevano `ValueError`.
- Solo dati mock o costruiti: nessuna chiamata di rete.

## 5. Verifica e resoconto
- `python -m pytest -q` (parte anche dall'hook a fine turno).
- Riporta in tabella, sugli stessi dati mock e stesso capitale: rendimento totale, CAGR,
  Sharpe, max drawdown e numero di trade della strategia, accanto al Buy & Hold
  (`buy_and_hold_return_pct`: stesso inizio dopo il riscaldamento, stessa esecuzione, commissione
  d'ingresso). Per confrontare strategie con riscaldamenti diversi passa lo stesso `start`.
- Nella tabella del resoconto aggiungi beta, alfa, tracking error (`relative_metrics`) e il profilo di rischio
  (`risk_profile`) di strategia e Buy & Hold (giro 11: dalla risposta di `/api/backtest` o da `web.report`).
- Se confronti con backtesting.py o Backtrader, usa stessi dati, commissioni e
  regola di esecuzione (ordine deciso alla chiusura di t, eseguito all'open di t+1: `next_open`
  di QTS, il predefinito di Backtrader e backtesting.py) e spiega le differenze.
- Dichiara sempre la regola d'esecuzione usata (`metrics["params"]["execution"]`) e, se ci sono,
  `pending_order` e `open_missing_bars`.
- Non presentare un backtest come previsione di rendimenti futuri.
