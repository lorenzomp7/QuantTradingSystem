"""render.yaml: riserva su Render senza bot, broker paper e nessun segreto scritto nel file."""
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
    assert env["AUTO_START_BOT"] == ("value", "false")
    assert env["BROKER"] == ("value", "paper")


def test_nessun_segreto_nel_file():
    env = _env()
    # generata da Render al primo avvio (mai vuota), poi sostituita da chiavi-render.yml con quella di GitHub
    assert env["CONTROL_API_KEY"] == ("generateValue", "true")
    for k, (kind, _) in env.items():
        if re.search(r"KEY|SECRET|TOKEN|PASSWORD", k):
            assert kind in {"sync", "generateValue"}, f"{k}: i segreti arrivano da GitHub (chiavi-render.yml), non da render.yaml"
