"""La repo è pubblica: l'IP della VM sta solo nel secret VM_HOST (come in BoatRadar).

Nessun file tracciato da git lo scrive, né come IP (al posto del secret o della variabile) né dentro
un nome sslip.io; l'unico IP ammesso negli esempi è 130.61.10.20.
"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = {"130-61-10-20", "130.61.10.20"}
# indirizzi locali e privati (servizi dei test, container) non sono l'IP della VM
LOCAL = re.compile(r"^(127\.|0\.0\.0\.0$|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)")


def _tracked():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    keep = re.compile(r"\.(ya?ml|md|py|js|json|sh|html)$")
    return [f for f in out.split("\0") if f and (keep.search(f) or f.endswith("Dockerfile")) and (ROOT / f).is_file()]


def test_ip_della_vm_solo_nel_secret():
    files = _tracked()
    assert ".github/workflows/deploy-backend.yml" in files
    for f in files:
        text = (ROOT / f).read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"\b(\d{1,3}(?:-\d{1,3}){3})\.sslip\.io", text):
            assert m.group(1) in EXAMPLES, f"{f}: nome sslip.io con un IP vero: usa il secret VM_HOST"
        for m in re.finditer(r"VM_HOST\s*[:=]\s*\$\{\{([^}]*)\}\}", text):
            assert m.group(1).strip() == "secrets.VM_HOST", f"{f}: VM_HOST va preso solo dal secret"
        if f.startswith(".github/workflows/"):
            for m in re.finditer(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
                assert m.group(0) in EXAMPLES or LOCAL.match(m.group(0)), f"{f}: indirizzo IPv4 scritto nel file: usa il secret VM_HOST"
    for f in ("deploy-backend.yml", "pages.yml"):
        text = (ROOT / ".github/workflows" / f).read_text(encoding="utf-8")
        assert re.search(r"::add-mask::\$\{VM_HOST//\./-\}", text), f"{f}: ::add-mask:: della forma con i trattini"


def _workflows():
    return sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def test_nessun_ip_nei_nomi_sslip_con_i_punti():
    # anche la forma con i punti, <app>.<IP con i punti>.sslip.io (sslip.io accetta punti e trattini), in ogni file tracciato
    for f in _tracked():
        text = (ROOT / f).read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"\b(\d{1,3}(?:\.\d{1,3}){3})\.sslip\.io", text):
            assert m.group(1) in EXAMPLES, f"{f}: nome sslip.io con un IP vero: usa il secret VM_HOST"


def test_ogni_workflow_che_legge_vm_host_maschera_la_forma_con_i_trattini():
    # GitHub maschera il secret com'è (con i punti), non la forma con i trattini dei nomi sslip.io
    lettori = [p for p in _workflows() if "secrets.VM_HOST" in p.read_text(encoding="utf-8")]
    assert len(lettori) >= 4, [p.name for p in lettori]
    for p in lettori:
        text = p.read_text(encoding="utf-8")
        diretta = re.search(r"::add-mask::\$\{VM_HOST//\./-\}", text)
        via = re.search(r"(\w+)=\"\$\{VM_HOST//\./-\}\"", text)
        assert diretta or (via and f"::add-mask::${via.group(1)}" in text), \
            f"{p.name}: legge VM_HOST ma non maschera la forma con i trattini"
