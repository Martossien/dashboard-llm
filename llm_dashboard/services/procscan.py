"""
Instantane partage des processus vivants (pid, name, cmdline).

Pourquoi : get_services_status / get_logs / detect_* parcouraient chacun
psutil.process_iter(['cmdline']), parfois une fois par service. Sur une machine
avec un conteneur qui ne reapait pas ses enfants (PID 1 = `sleep infinity`
sans --init), 75 000 zombies faisaient monter /api/data a ~90 s : psutil ouvre
plusieurs fichiers /proc par zombie a chaque passe.

Ici : une seule lecture de /proc/<pid>/cmdline par pid, zombies et threads
noyau ecartes (cmdline vide), resultat mis en cache quelques secondes et
partage par tous les appelants d'un meme poll.
"""

from __future__ import annotations

import os
import threading
import time

import psutil

_CACHE_TTL_SECONDS = 2.0
_cache_lock = threading.Lock()
_cache: dict = {"ts": 0.0, "procs": None}


def _read_name(pid: int, cmdline: list[str]) -> str:
    try:
        with open(f"/proc/{pid}/comm", "rb") as f:
            name = f.read().decode("utf-8", "replace").strip()
    except OSError:
        name = ""
    # comm est tronque a 15 caracteres (ex. "VLLM::EngineCor") : comme psutil,
    # completer depuis argv[0] quand il commence par le nom tronque.
    if len(name) >= 15 and cmdline:
        exe = os.path.basename(cmdline[0])
        if exe.startswith(name):
            name = exe
    return name


# PIDs dont /proc/<pid>/cmdline est vide : zombies et threads noyau. Ils le
# restent tant que le pid existe (un pid n'est pas reattribue avant d'avoir
# disparu de /proc), on evite donc de rouvrir leurs fichiers a chaque scan.
# Avec 75 000 zombies, cela ramene un scan de ~4 s a ~0,1 s.
_empty_pids: set[int] = set()


def _scan_proc() -> list[dict]:
    global _empty_pids
    procs = []
    seen_empty = set()
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in _empty_pids:
            seen_empty.add(pid)
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if not raw:
            seen_empty.add(pid)  # zombie ou thread noyau
            continue
        # Titre reecrit (setproctitle) : pas de NUL final, arguments separes
        # par des espaces — meme regle que psutil.
        sep = b"\0" if raw.endswith(b"\0") else b" "
        parts = raw.rstrip(b"\0").split(sep)
        cmdline = [p.decode("utf-8", "replace") for p in parts]
        procs.append({"pid": pid, "name": _read_name(pid, cmdline), "cmdline": cmdline})
    # Ne garder que les pids encore presents : un zombie reape sort du set.
    _empty_pids = seen_empty
    return procs


def _scan_psutil() -> list[dict]:
    procs = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        info = proc.info
        if info.get("cmdline"):
            procs.append({"pid": info["pid"], "name": info.get("name") or "",
                          "cmdline": info["cmdline"]})
    return procs


def live_processes() -> list[dict]:
    """Liste des processus vivants : [{'pid', 'name', 'cmdline'}], cache 2 s."""
    with _cache_lock:
        now = time.monotonic()
        if _cache["procs"] is None or now - _cache["ts"] >= _CACHE_TTL_SECONDS:
            _cache["procs"] = _scan_proc() if os.path.isdir("/proc") else _scan_psutil()
            # TTL compte depuis la fin du scan : sinon un scan plus long que
            # le TTL serait refait a chaque appel.
            _cache["ts"] = time.monotonic()
        return _cache["procs"]


def with_create_time(info: dict) -> dict:
    """Copie de info completee par create_time (calcule seulement pour un match)."""
    out = dict(info)
    try:
        out["create_time"] = psutil.Process(info["pid"]).create_time()
    except (psutil.Error, OSError):
        out["create_time"] = None
    return out
