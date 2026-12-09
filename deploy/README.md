# Backend sulla VM Oracle Cloud (Always Free)

> La VM è facoltativa: senza la variabile `USA_VM` = `true` il bot gira ogni ora su GitHub Actions e la dashboard
> funziona da sola su GitHub Pages (README, sezione «Deploy gratuito senza server»). Questa guida
> serve quando vuoi il bot sempre acceso, i controlli Avvia/Ferma e l'API.

La parte statica del progetto è su **GitHub Pages**; il server gira su una VM Oracle Cloud
*Always Free*, condivisa con gli altri progetti (BoatRadar, DressIt, QuantTradingSystem). Costo: **0 €/mese** entro i limiti Always Free (Ampere A1: 2 OCPU e
12 GB di RAM in totale, 200 GB di disco, 10 TB/mese di traffico in uscita).

## Una volta sola: crea la VM

1. Registrati su <https://www.oracle.com/cloud/free/> (serve una carta per la verifica;
   finché resti nei limiti Always Free non viene addebitato nulla). Scegli una *home region*
   vicina, per esempio Frankfurt o Milan: non si può cambiare dopo.
2. **Compute → Instances → Create instance**
   - Image: **Ubuntu 24.04** · Shape: **VM.Standard.A1.Flex**, 2 OCPU e 12 GB.
   - Rete: lascia la VCN proposta con IP pubblico.
   - SSH keys: *Generate a key pair* e scarica la **chiave privata**.
   Se compare *Out of capacity*, riprova più tardi o scegli un altro *availability domain*.
3. **Networking → Virtual cloud networks → (la tua VCN) → Security → Security List di default →
   Add Ingress Rules**: sorgente `0.0.0.0/0`, TCP, porte di destinazione `80,443`.
   (Il firewall interno della VM lo apre da solo `bootstrap.sh` del cancello, repo GateVM.)
4. Annota l'**IP pubblico** della VM.

Docker, firewall e Caddy (HTTPS automatico con Let's Encrypt) li installa il primo deploy.

## Per ogni repository

In **Settings → Secrets and variables → Actions**:

| Tipo | Nome | Valore |
|---|---|---|
| Secret | `VM_HOST` | IP pubblico della VM, es. `130.61.10.20` (secret e non variabile: GitHub lo nasconde nei log) |
| Variable | `VM_USER` | facoltativa, di base `ubuntu` |
| Secret | `VM_SSH_KEY` | chiave privata di deploy **solo di questo progetto**. Dal PC: `ssh-keygen -t ed25519 -f "$HOME\.ssh\quanttradingsystem_deploy" -C quanttradingsystem_deploy`, poi `Get-Content "$HOME\.ssh\quanttradingsystem_deploy.pub" \| ssh -i "$HOME\.ssh\oracle-vm.key" ubuntu@<IP della VM> "sudo deploy-gate-add-key quanttradingsystem"` (la chiave può solo pubblicare quanttradingsystem: cancello delle chiavi, repo GateVM) e la chiave privata nel secret |
| Variable | `API_HOST` | facoltativa: tuo dominio per il server, es. `api.miosito.it` |

Gli altri secret dipendono dal progetto (vedi il README principale).

Poi in **Settings → Pages → Build and deployment → Source** scegli **GitHub Actions**
(se il progetto ha una parte su Pages) e lancia una volta da **Actions** i workflow
*Deploy backend* e *GitHub Pages* (*Run workflow*). Il primissimo deploy installa Docker sulla VM:
fallo per un progetto alla volta, poi gli altri. Dai push successivi su `main` si
aggiornano da soli.

## Chiavi su Render (server di riserva)

Le chiavi del server si scrivono solo nei secret di GitHub: la VM le riceve da **Deploy backend**, Render dal workflow
**Chiavi su Render** (`.github/workflows/chiavi-render.yml`), che le copia nell'Environment del servizio di riserva e,
solo se qualcosa è cambiato, avvia un deploy. Render prende il codice da GitHub senza passare dalle Actions e i secret
non li vede: per questo serve il workflow. Una volta sola: secret `RENDER_API_KEY` (Render → Account Settings → API
Keys). Il servizio Render di riserva lo crea Claude e ne scrive id e nome nel workflow, che prima di scrivere controlla il
nome; finché non c'è, il workflow non fa niente. Chiavi copiate: `CONTROL_API_KEY`, obbligatoria (senza, gli endpoint di
controllo del bot sarebbero pubblici anche su Render: se manca il workflow si ferma con un errore). Il bot su Render parte
solo a staffetta (`core/standby.py`), quando la VM non risponde: il servizio ha `AUTO_START_BOT=false` ed
`ENVIRONMENT=production`.

## Indirizzi

Senza un dominio, ogni server riceve un nome gratuito di [sslip.io](https://sslip.io) che punta
all'IP della VM, con certificato HTTPS valido: `<app>.<IP con i trattini>.sslip.io`,
per esempio `boatradar.130-61-10-20.sslip.io`. Con un dominio tuo crea un record DNS `A`
verso l'IP e mettilo in `API_HOST`.

## Comandi utili sulla VM

```bash
ssh -i chiave.key ubuntu@IP
sudo docker ps                                  # container attivi
sudo docker logs -f <app>                       # log di un'app
sudo docker compose -p <app> -f /opt/apps/<app>/deploy/compose.yml restart
```

## Controllo dopo il deploy

Dopo `/health` il workflow chiama `/api/data-health`. Se risponde 503 il deploy è
rosso anche se il container gira: il bot non invia ordini perché usa la serie mock
al posto di Yahoo (Yahoo non risponde dalla VM), perché l'ultima candela è troppo
vecchia o perché i **dati sono insufficienti** (meno candele chiuse di quelle che la
strategia chiede: `closed_bars` < `bars_needed`). Il riepilogo del job mostra fonte
richiesta, fonte usata, ultima candela e motivo. Dalla VM si ripete con
`curl -s https://<API_HOST>/api/data-health`. Nel container
`docker exec quanttradingsystem python -m utils.data_health` dice solo se Yahoo risponde:
prova i canarini BTC-USD e SPY, non la configurazione del bot (simbolo, candele, periodo),
e non conta le candele chiuse.

Con un'azione e candele intraday (per esempio `SYMBOL=SPY`, `DATA_INTERVAL=5m`) a mercato
chiuso l'ultima candela è vecchia di ore: il controllo risponde 503 e il deploy è rosso
anche se è tutto a posto, e il bot non opera fino alla seduta successiva. Con il simbolo
predefinito BTC-USD (aperto 24/7) non succede. Per un'azione conviene `DATA_INTERVAL=1d`,
oppure fare il deploy a mercato aperto.
