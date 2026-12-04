"""render.yaml: riserva su Render con il bot spento all'avvio (parte solo a staffetta, core/standby.py, quando la
VM non risponde), broker paper e nessun segreto né indirizzo della VM scritto nel file."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / "render.yaml").read_text(encoding="utf-8")


def _env():
    """Coppie key → value (o «sync: false») dalle envVars, senza dipendere da PyYAML."""
    out = {}
    for m in re.finditer(r"-\s*key:\s*(\S+)\s*\n\s*(value|sync|generateValue):\s*(.+)", TEXT):
        out[m.group(1)] = (m.group(2), m.group(3).strip().strip('"'))
    return out


def test_un_solo_servizio_con_nome_fisso():
    assert len(re.findall(r"^\s*-\s*type:\s*web\s*$", TEXT, re.M)) == 1
    assert re.search(r"^\s*name:\s*QuantTradingSystem\s*$", TEXT, re.M)
    assert re.search(r"^\s*plan:\s*free\s*$", TEXT, re.M)
    assert re.search(r"^\s*healthCheckPath:\s*/health\s*$", TEXT, re.M)


def test_bot_spento_e_broker_paper():
    env = _env()
    # spento all'avvio: parte solo a staffetta, quando la VM non risponde (core/standby.py)
    assert env["AUTO_START_BOT"] == ("value", "false")
    assert env["BROKER"] == ("value", "paper")


def test_staffetta_con_indirizzo_della_vm_fuori_dalla_repo():
    # contiene l'IP della VM: lo scrive staffetta-render.yml dal secret VM_HOST, il Blueprint non lo tocca
    assert _env()["STANDBY_PRIMARY_URL"] == ("sync", "false")
    wf = (ROOT / ".github/workflows/staffetta-render.yml").read_text(encoding="utf-8")
    chiavi = (ROOT / ".github/workflows/chiavi-render.yml").read_text(encoding="utf-8")
    sid = re.search(r'RENDER_SERVICE_ID:\s*"(srv-[a-z0-9]+)"', chiavi).group(1)
    assert f'RENDER_SERVICE_ID: "{sid}"' in wf, "staffetta-render.yml deve scrivere sullo stesso servizio di chiavi-render.yml"
    assert 'RENDER_SERVICE_NAME: "QuantTradingSystem"' in wf
    assert "STANDBY_PRIMARY_URL=\"https://${API_HOST:-quant.${VM_HOST//./-}.sslip.io}/health\"" in wf
    assert "::add-mask::$STANDBY_PRIMARY_URL" in wf


def test_sentinella_tiene_sveglio_questo_servizio():
    wf = (ROOT / ".github/workflows/sentinella.yml").read_text(encoding="utf-8")
    assert "quant/health" in wf
    assert "RENDER_HOST: ${{ vars.RENDER_HOST || 'quanttradingsystem.onrender.com' }}" in wf
    assert 'RENDER_URLS="https://' in wf and '/health"' in wf
    codice = "\n".join(l for l in wf.splitlines() if not l.lstrip().startswith("#")).lower()
    assert "boatradar" not in codice, "la sentinella di questo progetto controlla solo QuantTradingSystem"
    guardia = (ROOT / ".github/workflows/guardia-sentinella.yml").read_text(encoding="utf-8")
    assert "workflows: [Sentinella VM]" in guardia


def test_nessun_segreto_nel_file():
    env = _env()
    # generata da Render al primo avvio (mai vuota), poi sostituita da chiavi-render.yml con quella di GitHub
    assert env["CONTROL_API_KEY"] == ("generateValue", "true")
    for k, (kind, _) in env.items():
        if re.search(r"KEY|SECRET|TOKEN|PASSWORD", k):
            assert kind in {"sync", "generateValue"}, f"{k}: i segreti arrivano da GitHub (chiavi-render.yml), non da render.yaml"
