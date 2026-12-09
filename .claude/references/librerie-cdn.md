# Librerie JavaScript dal CDN (dashboard)

`templates/dashboard.html` carica due librerie da jsDelivr, sempre con versione esatta,
`integrity` (Subresource Integrity, sha384) e `crossorigin="anonymous"` (Piano 66):

| Libreria | Versione | File | Licenza | Uso |
|---|---|---|---|---|
| [Chart.js](https://www.chartjs.org) | 4.4.1 | `npm/chart.js@4.4.1/dist/chart.umd.js` | MIT | grafico dell'equity |
| [TradingView Lightweight Charts™](https://www.tradingview.com/lightweight-charts/) | 5.3.0 (10/11/2026) | `npm/lightweight-charts@5.3.0/dist/lightweight-charts.standalone.production.js` | Apache-2.0 | candele, medie, ordini e drawdown (Piano 19 e 45) |

Pyodide (`tools/build_static_site.py`, `PYODIDE_URL`) si carica con `import()` e non ha ancora
`integrity`: è nel giro 5.

## Perché jsDelivr `/npm/`

Sotto `/npm/<pacchetto>@<versione>/` jsDelivr serve i file del pacchetto npm così come sono:
l'hash si calcola dal pacchetto scaricato con npm (che ne verifica lo sha512 del registro) e
vale per i byte che il browser riceve. Prima Chart.js arrivava da cdnjs (`chart.umd.min.js`,
un file rigenerato da cdnjs, di cui non avevamo i byte): ora è lo stesso `chart.umd.js` del pacchetto.
Non usare i file `.min.js` generati da jsDelivr né `/+esm`: sono trasformazioni, con altri byte.

## Come ricalcolare gli hash (aggiornando una versione)

```bash
mkdir -p /tmp/lwc && cd /tmp/lwc
npm pack lightweight-charts@5.3.0          # stampa anche lo sha512 del registro, verificato da npm
tar -xzf lightweight-charts-5.3.0.tgz
echo "sha384-$(openssl dgst -sha384 -binary package/dist/lightweight-charts.standalone.production.js | base64 -w0)"
# Chart.js: npm pack chart.js@4.4.1, poi lo stesso comando su package/dist/chart.umd.js
```

Controlli: `CHARTJS_FILE=… LWC_FILE=… python -m pytest -q tests/test_dashboard_page.py -k hashes`
ricalcola gli hash dai file; `tools/smoke_dashboard.sh` e `tools/smoke_static.sh` con
`CHARTJS_FILE` e `LWC_FILE` caricano le copie locali con lo stesso `integrity` della pagina
(il browser verifica l'hash) e controllano che una copia alterata venga rifiutata.

Hash attuali (5.3.0 e 4.4.1):

- `lightweight-charts.standalone.production.js`: `sha384-qGyrXqhWsMe1Lr86L5fJi0yolgjPNWh66KdDZpqJs28GQzwhNfqrIi26VP6NJ0EP`
  (pacchetto: `sha512-w16fu2/FteUkIJdgc9G2tOCKs1fwFSqnqF8+kMgHGv0uGIfcfpEJhziSaQbML1yrkbeg4nQXV3msjmhBzhLNhw==`)
- `chart.umd.js`: `sha384-dug+JxfBvklEQdJ4AYuBBAIScUz0bVN73xpy273gcAwHjb3qI0fXmuYNaNfdyYJG`

## Licenza di Lightweight Charts (Apache-2.0)

Il README del pacchetto chiede di indicare TradingView come autore: la nota di attribuzione e
un link a <https://www.tradingview.com/> nella pagina che gli utenti vedono; l'opzione
`layout.attributionLogo` (predefinita `true`) mette quel link sul grafico e basta per il link.
Nella dashboard: `attributionLogo: true` nel grafico e, sotto, la riga «Grafico: TradingView
Lightweight Charts™, Copyright © TradingView, Inc.» con il link (un test controlla entrambi).
Il file servito porta già l'intestazione di licenza («Licensed under Apache License 2.0»); il
codice non è copiato nella repo. Include parti di tslib (BSD Zero Clause).
