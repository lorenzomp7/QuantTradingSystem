#!/usr/bin/env python3
"""
Scrive config.js per GitHub Pages in modalità VM: l'elenco dei server della dashboard, prima la VM Oracle (sempre
accesa) poi Render (si addormenta), come tools/config-pages.js di BoatRadar. La pagina passa da sola a Render
quando la VM non risponde e torna alla VM appena risponde di nuovo.

Ingressi (variabili d'ambiente, da pages.yml):
  VM_HOST     IP della VM (secret, mai scritto nella repo) → https://quant.<IP con i trattini>.sslip.io
  API_HOST    nome HTTPS dell'API sulla VM, se c'è un dominio (al posto di sslip.io)
  RENDER_HOST nome del servizio di riserva su Render (predefinito quanttradingsystem.onrender.com)

Uso: python3 tools/config_pages.py > _site/config.js
Esce con 1, senza scrivere nulla, se un indirizzo non è un nome di host valido.
"""
from __future__ import annotations

import json
import os
import re
import sys

RENDER_DEFAULT = "quanttradingsystem.onrender.com"
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
NAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$", re.I)
IPV4_RE = re.compile(r"^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$")


def _is_name(h: str) -> bool:
    return bool(IPV4_RE.match(h)) if re.fullmatch(r"[\d.]+", h) else bool(NAME_RE.match(h))


def clean_host(value: str | None, name: str) -> str:
    """'https://x.onrender.com/' → 'x.onrender.com'; vuoto → ''."""
    host = re.sub(r"/+$", "", re.sub(r"^https?://", "", str(value or "").strip(), flags=re.I))
    if host and not _is_name(host):
        raise ValueError(f"{name} non valido: serve un nome di host, es. {RENDER_DEFAULT}")
    return host


def backends(env: dict) -> list[dict]:
    vm_ip = str(env.get("VM_HOST") or "").strip()
    if vm_ip and not IPV4_RE.match(vm_ip) and not env.get("API_HOST"):
        # niente valore nel messaggio: è il secret con l'IP della VM
        raise ValueError("VM_HOST non valido: serve l'IP pubblico della VM (oppure imposta API_HOST)")
    api = clean_host(env.get("API_HOST"), "API_HOST")
    vm = api or (vm_ip and f"quant.{vm_ip.replace('.', '-')}.sslip.io")
    out = []
    if vm:
        out.append({"url": f"https://{vm}", "name": "VM Oracle", "sleeps": False})
    render = clean_host(env.get("RENDER_HOST") or RENDER_DEFAULT, "RENDER_HOST")
    if render.lower() != (vm or "").lower():
        out.append({"url": f"https://{render}", "name": "Render", "sleeps": True})
    return out


def config_js(env: dict) -> str:
    lst = backends(env)
    return (f"window.QTS_APIS = {json.dumps(lst, separators=(',', ':'))};\n"
            "window.QTS_API = window.QTS_APIS[0].url;\n")


if __name__ == "__main__":
    try:
        sys.stdout.write(config_js(dict(os.environ)))
    except ValueError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        sys.exit(1)
