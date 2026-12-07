"""Guardia della sentinella (guardia-sentinella.yml): lo script del passo gira davvero, con gh, date e sleep finti.

Caso del 07/12/2026: un'esecuzione della sentinella resta «Pending — waiting for another serialized run» senza
nessuna in corso. Tiene occupato il gruppo di concurrency: ogni esecuzione nuova le si mette dietro e annulla quella
che aspettava prima, così mettere in coda un'altra esecuzione non serve. La guardia deve annullare quella bloccata
(con l'annullamento forzato se quello normale non basta) e solo dopo avviarne una nuova.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WF = ROOT / ".github/workflows/guardia-sentinella.yml"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None, reason="servono bash e jq (ci sono in CI)"
)

FAKE_GH = r'''#!/usr/bin/env bash
# gh finto per i test della guardia: stato delle esecuzioni in $STATE/runs.json, chiamate in $STATE/calls.log
echo "$*" >> "$STATE/calls.log"
R="$STATE/runs.json"
jqarg() { local a; while [ $# -gt 0 ]; do if [ "$1" = "--jq" ]; then echo "$2"; return; fi; shift; done; }
setst() { jq --argjson id "$1" --arg s "$2" 'map(if .databaseId == $id then .status = $s else . end)' "$R" > "$R.t" && mv "$R.t" "$R"; }
case "$1 $2" in
  "run list") jq -r "$(jqarg "$@")" "$R" ;;
  "run view") jq -r --argjson id "$3" '.[] | select(.databaseId == $id)' "$R" | jq -r "$(jqarg "$@")" ;;
  "run cancel") [ -n "$CANCEL_STUCK" ] || setst "$3" completed ;;
  "api -X") id="$(sed -E 's#.*/runs/([0-9]+)/force-cancel#\1#' <<< "$4")"; setst "$id" completed ;;
  "workflow run")
    n=$(( $(jq 'map(.databaseId) | max // 0' "$R") + 1 ))
    if [ "$(jq '[.[] | select(.status == "pending" or .status == "queued")] | length' "$R")" -gt 0 ]; then s=pending; else s=in_progress; fi
    jq --argjson id "$n" --arg s "$s" '[{databaseId: $id, status: $s}] + .' "$R" > "$R.t" && mv "$R.t" "$R" ;;
  "repo view") echo true ;;
  "issue list") echo "" ;;
  "issue create") : ;;
  *) echo "gh finto: comando non previsto: $*" >&2; exit 2 ;;
esac
'''
FAKE_DATE = r'''#!/usr/bin/env bash
if [ "$1" = "+%s" ]; then cat "$STATE/clock"; else exec /bin/date "$@"; fi
'''
FAKE_SLEEP = r'''#!/usr/bin/env bash
echo $(( $(cat "$STATE/clock") + ${1%s} )) > "$STATE/clock"
'''


def _script():
    """Il blocco «run: |» del passo della guardia, senza il rientro dello YAML."""
    lines = WF.read_text(encoding="utf-8").splitlines()
    i = next(n for n, l in enumerate(lines) if l.strip() == "run: |")
    out = []
    for l in lines[i + 1:]:
        if l.strip() and not l.startswith(" " * 10):
            break
        out.append(l[10:])
    return "\n".join(out) + "\n"


def _run(tmp_path, runs, dopo="", cancel_stuck=False, giri=12):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("gh", FAKE_GH), ("date", FAKE_DATE), ("sleep", FAKE_SLEEP)):
        f = bin_dir / name
        f.write_text(body, encoding="utf-8", newline="\n")
        f.chmod(0o755)
    (tmp_path / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
    (tmp_path / "clock").write_text("1000000", encoding="utf-8")
    (tmp_path / "calls.log").write_text("", encoding="utf-8")
    script = tmp_path / "guardia.sh"
    script.write_text(_script(), encoding="utf-8", newline="\n")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STATE": str(tmp_path),
        "GH_REPO": "lorenzomp7/quanttradingsystem",
        "OWNER": "lorenzomp7",
        "RAMO": "main",
        "DOPO": dopo,
        "TITOLO": "Sentinella ferma: non riparte da sola",
        "GIRI": str(giri),
        "PAUSA": "300",
    }
    env.pop("CANCEL_STUCK", None)
    if cancel_stuck:
        env["CANCEL_STUCK"] = "1"
    p = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], env=env, capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
    return p, calls


def test_esecuzione_in_attesa_bloccata_viene_annullata_e_la_catena_riparte(tmp_path):
    # #32 in attesa da sola (nessuna in corso): la guardia la annulla e poi ne avvia una nuova, che parte
    p, calls = _run(tmp_path, [{"databaseId": 32, "status": "pending"}, {"databaseId": 31, "status": "completed"}], dopo="31")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "run cancel 32" in calls
    assert calls.index("run cancel 32") < calls.index("workflow run sentinella.yml --ref main")
    assert not any("force-cancel" in c for c in calls)
    assert not any(c.startswith("issue create") for c in calls)


def test_se_l_annullamento_normale_non_basta_usa_quello_forzato(tmp_path):
    p, calls = _run(tmp_path, [{"databaseId": 32, "status": "pending"}], dopo="31", cancel_stuck=True)
    assert p.returncode == 0, p.stdout + p.stderr
    forzato = "api -X POST repos/lorenzomp7/quanttradingsystem/actions/runs/32/force-cancel"
    assert forzato in calls
    assert calls.index(forzato) < calls.index("workflow run sentinella.yml --ref main")


def test_in_attesa_da_meno_di_15_minuti_non_tocca_niente(tmp_path):
    # due giri da 5 min: l'attesa è di 5 min, non si annulla; dopo i giri resta la issue come prima
    p, calls = _run(tmp_path, [{"databaseId": 40, "status": "pending"}], giri=2)
    assert p.returncode == 1
    assert not any(c.startswith("run cancel") or "force-cancel" in c for c in calls)
    assert not any(c.startswith("workflow run") for c in calls)
    assert any(c.startswith("issue create") for c in calls)


def test_senza_esecuzioni_ne_avvia_una(tmp_path):
    p, calls = _run(tmp_path, [{"databaseId": 31, "status": "completed"}])
    assert p.returncode == 0, p.stdout + p.stderr
    assert calls.count("workflow run sentinella.yml --ref main") == 1
    assert not any(c.startswith("run cancel") for c in calls)


def test_con_una_in_corso_esce_subito(tmp_path):
    p, calls = _run(tmp_path, [{"databaseId": 36, "status": "in_progress"}, {"databaseId": 37, "status": "pending"}])
    assert p.returncode == 0
    assert not any(c.startswith(("run cancel", "workflow run")) for c in calls)


def test_l_esecuzione_che_finisce_non_conta_ne_si_annulla(tmp_path):
    # DOPO è la sentinella che ha avviato la guardia, ancora nel suo ultimo passo: mai annullata
    p, calls = _run(tmp_path, [{"databaseId": 37, "status": "pending"}, {"databaseId": 36, "status": "in_progress"}], dopo="36")
    assert not any(c == "run cancel 36" or "/runs/36/" in c for c in calls)
