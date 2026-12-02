"""config.js della dashboard su Pages: prima la VM, poi Render (come tools/config-pages.js di BoatRadar)."""
import json
import re
from pathlib import Path

import pytest

from tools.config_pages import backends, config_js

ROOT = Path(__file__).resolve().parent.parent


def _apis(js: str) -> list:
    m = re.search(r"window\.QTS_APIS = (\[.*\]);", js)
    return json.loads(m.group(1))


def test_vm_poi_render():
    lst = backends({"VM_HOST": "130.61.10.20"})
    assert lst == [
        {"url": "https://quant.130-61-10-20.sslip.io", "name": "VM Oracle", "sleeps": False},
        {"url": "https://quanttradingsystem.onrender.com", "name": "Render", "sleeps": True},
    ]


def test_config_js_ha_elenco_e_primo_server():
    js = config_js({"VM_HOST": "130.61.10.20"})
    assert _apis(js)[0]["name"] == "VM Oracle"
    assert "window.QTS_API = window.QTS_APIS[0].url;" in js


def test_api_host_e_render_host():
    lst = backends({"VM_HOST": "130.61.10.20", "API_HOST": "https://api.example.com/",
                    "RENDER_HOST": "https://altro.onrender.com/"})
    assert [b["url"] for b in lst] == ["https://api.example.com", "https://altro.onrender.com"]


@pytest.mark.parametrize("env", [
    {"VM_HOST": "300.1.2.3"},
    {"VM_HOST": "vm.example.com"},              # un nome senza API_HOST: sslip.io vuole un IP
    {"VM_HOST": "130.61.10.20", "API_HOST": "a b"},
    {"VM_HOST": "130.61.10.20", "RENDER_HOST": "x;alert(1)"},
])
def test_valori_non_validi(env):
    with pytest.raises(ValueError) as e:
        config_js(env)
    assert "300.1.2.3" not in str(e.value)        # l'IP del secret non va nei messaggi


def test_pages_usa_lo_script_in_modalita_vm():
    text = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
    assert "tools/config_pages.py > _site/config.js" in text
    assert "RENDER_HOST" in text


def test_dashboard_conosce_l_elenco_dei_server():
    html = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    assert "window.QTS_APIS" in html
    assert "PRIMARY_RECHECK_MS" in html
