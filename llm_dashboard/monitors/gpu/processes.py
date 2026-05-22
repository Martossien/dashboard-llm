"""
GPU Process model — representation normalisee d'un processus GPU.

Inspire de nvitop et gpustat. Format stable pour API REST et Prometheus.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class GPUProcess:
    """Representation unifiee d'un processus utilisant un GPU.

    Frozen=True : immuable une fois cree.
    """

    pid: int
    used_vram_mib: float
    process_name: str = "unknown"
    gpu_index: Optional[int] = None
    username: Optional[str] = None
    command: Optional[str] = None
    service_guess: str = "unknown"
    backend: str = "unknown"
    gpu_uuid: Optional[str] = None

    def to_dict(self, show_command: bool = True) -> dict:
        """Convertit en dictionnaire pret pour JSON.

        Args:
            show_command: si False, command est None.
        """
        return {
            "pid": self.pid,
            "gpu_index": self.gpu_index,
            "process_name": self.process_name,
            "used_vram_mib": self.used_vram_mib,
            "username": self.username,
            "command": self.command if show_command else None,
            "service_guess": self.service_guess,
            "backend": self.backend,
            "gpu_uuid": self.gpu_uuid,
        }


def guess_gpu_process_service(process_name: Optional[str], command: Optional[str],
                              service_patterns: Optional[dict] = None) -> str:
    """Devine le service auquel appartient un processus GPU.

    Heuristiques basees sur le nom du processus et sa ligne de commande.
    Peut recevoir un dict {service_key: [patterns]} depuis la config
    pour etre entierement dynamique.

    Returns:
        Cle de service devinee ou "unknown".
    """
    name_lower = (process_name or "").lower()
    cmd_lower = (command or "").lower()
    combined = f"{name_lower} {cmd_lower}"

    if service_patterns:
        for svc_key, patterns in service_patterns.items():
            if patterns:
                if any(p in combined for p in patterns):
                    return svc_key

    # Default heuristics (universal)
    if "ik_llama" in combined:
        return "ik_llama_cpp"
    if "vllm" in combined or "VLLM::" in combined or "vllm.entrypoints" in cmd_lower:
        return "vllm"
    if "ollama" in combined:
        return "ollama"
    if "sglang" in combined:
        return "sglang"
    if "llama-server" in combined or "llama.cpp" in combined:
        return "llama_cpp"
    if "python" in name_lower:
        return "python"

    return "unknown"


def process_vram_mib(proc: dict) -> float:
    """Extrait la VRAM d'un dict processus (nouveau ou ancien schema)."""
    try:
        return float(proc.get("used_vram_mib", proc.get("vram_mib", 0)) or 0)
    except (TypeError, ValueError):
        return 0.0


def normalize_gpu_process_dict(raw: dict, show_command: bool = True) -> dict:
    """Normalise un dict de processus GPU (ancien format) vers le nouveau schema.

    Args:
        raw: dict avec au moins "pid" et "vram_mib" ou "used_vram_mib".
        show_command: si False, command est None.

    Returns:
        dict compatible avec GPUProcess.to_dict().
    """
    pid = raw.get("pid", 0)
    process_name = raw.get("process_name") or raw.get("name", "unknown")
    used_vram = raw.get("used_vram_mib") or raw.get("vram_mib", 0.0)
    command = raw.get("command")
    gpu_index = raw.get("gpu_index")
    username = raw.get("username")
    backend = raw.get("backend", "unknown")
    gpu_uuid = raw.get("gpu_uuid")

    service_guess = raw.get("service_guess")
    if not service_guess:
        service_guess = guess_gpu_process_service(process_name, command)

    return {
        "pid": _safe_int(pid),
        "gpu_index": gpu_index if isinstance(gpu_index, int) else None,
        "process_name": process_name,
        "used_vram_mib": _safe_float(used_vram),
        "username": username,
        "command": command if show_command else None,
        "service_guess": service_guess or "unknown",
        "backend": backend,
        "gpu_uuid": gpu_uuid,
    }


import datetime
import logging
import os
import psutil
import subprocess
import time

_logger = logging.getLogger("dashboard-llm.gpu.processes")


def get_gpu_display_processes() -> list[dict]:
    """Retourne les processus GPU graphics/display (Xorg, navigateur, compositor, etc.).

    Utilise : nvidia-smi --query-display-apps

    Returns:
        liste de dicts : {pid, name, vram_mib, type="display"}
    """
    processes: list[dict] = []
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-display-apps=pid,process_name,used_gpu_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            _logger.debug("get_gpu_display_processes: nvidia-smi returned rc=%d", result.returncode)
            return processes
        for line in result.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                try:
                    pid = int(parts[0])
                    name = parts[1]
                    vram_mib = float(parts[2])
                    processes.append({"pid": pid, "name": name, "vram_mib": vram_mib, "type": "display"})
                except (ValueError, IndexError):
                    continue
    except Exception as exc:
        _logger.warning("get_gpu_display_processes failed: %s", exc)
    return processes


def get_all_gpu_processes(
    compute_processes: list[dict] | None = None,
) -> list[dict]:
    """Fusionne processus GPU compute + display, sans doublons PID.

    Args:
        compute_processes: liste optionnelle de processus compute (de get_gpu_process_dict).
                          Si None, appelle nvidia-smi --query-compute-apps.

    Returns:
        liste de dicts fusionnes avec champ 'type' mis a jour.
    """
    if compute_processes is None:
        compute_processes = _get_gpu_compute_processes()
    display = get_gpu_display_processes()

    seen: dict[int, dict] = {}

    for p in compute_processes:
        pid = p.get("pid", 0)
        if pid and pid not in seen:
            entry = dict(p)
            entry.setdefault("type", "compute")
            if "used_vram_mib" in entry and "vram_mib" not in entry:
                entry["vram_mib"] = entry["used_vram_mib"]
            seen[pid] = entry

    for p in display:
        pid = p.get("pid", 0)
        if pid and pid not in seen:
            seen[pid] = dict(p)
        else:
            ex = seen[pid]
            ex["vram_mib"] = max(ex.get("vram_mib", 0), p.get("vram_mib", 0))
            ct = ex.get("type", "")
            if "compute" not in ct and "display" not in ct:
                ex["type"] = "compute+display"

    return list(seen.values())


def _get_gpu_compute_processes() -> list[dict]:
    """Interroge nvidia-smi pour les processus GPU compute."""
    processes: list[dict] = []
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_gpu_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return processes
        for line in result.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                try:
                    pid = int(parts[0])
                    name = parts[1]
                    vram_mib = float(parts[2])
                    processes.append({"pid": pid, "name": name, "vram_mib": vram_mib, "type": "compute"})
                except (ValueError, IndexError):
                    continue
    except Exception as exc:
        _logger.warning("get_gpu_compute_processes failed: %s", exc)
    return processes


def get_x11_status() -> dict:
    """Detecte les serveurs d'affichage X11/Xorg/Xwayland.

    Returns:
        dict avec : running, pids, processes, using_gpu_vram, gpu_vram_mib
    """
    result = {
        "running": False,
        "pids": [],
        "processes": [],
        "using_gpu_vram": False,
        "gpu_vram_mib": 0,
    }
    x11_pids: set[int] = set()

    for pattern in ["Xorg.*:0", "Xwayland.*:0"]:
        try:
            res = subprocess.run(
                ["pgrep", "-f", pattern],
                capture_output=True, text=True, timeout=5,
            )
            if res.returncode == 0 and res.stdout.strip():
                for line in res.stdout.strip().splitlines():
                    if line.strip().isdigit():
                        x11_pids.add(int(line.strip()))
        except Exception:
            pass

    if not x11_pids:
        return result

    result["running"] = True
    result["pids"] = sorted(x11_pids)

    for pid in result["pids"]:
        try:
            proc = psutil.Process(pid)
            result["processes"].append({
                "pid": pid,
                "name": proc.name(),
                "cmdline": proc.cmdline(),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            result["processes"].append({
                "pid": pid,
                "name": "unknown",
                "cmdline": [],
            })

    gpu_procs = get_gpu_display_processes()
    gpu_x11 = [p for p in gpu_procs if p["pid"] in x11_pids]
    result["using_gpu_vram"] = len(gpu_x11) > 0
    result["gpu_vram_mib"] = sum(p["vram_mib"] for p in gpu_x11)
    _logger.info("get_x11_status: running=%s, pids=%s, using_gpu_vram=%s, vram=%.0f MiB",
                 result["running"], result["pids"], result["using_gpu_vram"], result["gpu_vram_mib"])
    return result


def kill_display_processes(vram_threshold_mib: float = 50, sigkill_after: int = 5) -> list[int]:
    """Tue les processus graphics/display GPU au-dessus du seuil VRAM.

    PROTECT automatiquement X11/Xorg/Xwayland.

    Args:
        vram_threshold_mib: seuil de VRAM en MiB pour cibler un processus.
        sigkill_after: delai en secondes entre SIGTERM et SIGKILL.

    Returns:
        Liste des PIDs tus.
    """
    x11 = get_x11_status()
    protected: set[int] = set(x11.get("pids", []))
    processes = get_gpu_display_processes()
    targets = [p for p in processes if p["vram_mib"] >= vram_threshold_mib and p["pid"] not in protected]

    if not targets:
        _logger.info("kill_display_processes: aucun processus display GPU au-dessus de %.0f MiB.", vram_threshold_mib)
        return []

    pids_killed: list[int] = []
    _logger.info("kill_display_processes: %d processus a eliminer: %s",
                 len(targets), [(p["pid"], p["name"]) for p in targets])

    for p in targets:
        try:
            os.kill(p["pid"], 15)
            pids_killed.append(p["pid"])
            _logger.info("  SIGTERM -> PID %d (%s, %.0f MiB)", p["pid"], p["name"], p["vram_mib"])
        except ProcessLookupError:
            _logger.info("  PID %d deja mort", p["pid"])
        except PermissionError:
            _logger.warning("  Permission refusee pour PID %d", p["pid"])

    time.sleep(sigkill_after)

    survivors = get_gpu_display_processes()
    for p in survivors:
        if p["pid"] in pids_killed and p["pid"] not in protected:
            try:
                os.kill(p["pid"], 9)
                _logger.info("  SIGKILL -> PID %d", p["pid"])
            except ProcessLookupError:
                pass
            except PermissionError:
                _logger.warning("  Permission refusee SIGKILL PID %d", p["pid"])

    _logger.info("kill_display_processes: done. %d PIDs killed.", len(pids_killed))
    return pids_killed


def kill_x11_servers() -> dict:
    """Arrete les serveurs X11/Xorg/Xwayland pour liberer la VRAM.

    ATTENTION : cela coupe l'affichage graphique si un bureau est actif.

    Returns:
        dict {success, message, pids_killed}
    """
    x11 = get_x11_status()
    if not x11["running"]:
        _logger.info("kill_x11_servers: aucun serveur X11 detecte.")
        return {"success": True, "message": "Aucun serveur X11 detecte.", "pids_killed": []}

    pids_killed: list[int] = []
    _logger.warning("kill_x11_servers: arret de %d serveur(s) X11 (PIDs: %s)",
                    len(x11["pids"]), x11["pids"])

    for pid in x11["pids"]:
        try:
            os.kill(pid, 15)
            pids_killed.append(pid)
            name = x11["processes"][0]["name"] if x11["processes"] else "unknown"
            _logger.info("kill_x11_servers: SIGTERM -> PID %d (%s)", pid, name)
        except ProcessLookupError:
            _logger.info("kill_x11_servers: PID %d deja mort", pid)
        except PermissionError:
            _logger.warning("kill_x11_servers: Permission refusee PID %d", pid)

    time.sleep(5)

    x11_after = get_x11_status()
    for pid in x11_after.get("pids", []):
        if pid in pids_killed:
            try:
                os.kill(pid, 9)
                _logger.info("kill_x11_servers: SIGKILL -> PID %d", pid)
            except ProcessLookupError:
                pass

    _logger.info("kill_x11_servers: done. %d PIDs killed.", len(pids_killed))
    return {"success": True, "message": "Serveurs X11 arretes.", "pids_killed": pids_killed}


def kill_process_tree(pid: int, sigkill_after: int = 5) -> None:
    """Tue un processus et TOUS ses enfants (psutil process tree).

    Strategie : SIGTERM sur parent + enfants, attend sigkill_after, puis SIGKILL les survivants.

    Args:
        pid: PID du processus parent.
        sigkill_after: delai en secondes entre SIGTERM et SIGKILL.
    """
    if pid <= 1:
        _logger.warning("kill_process_tree: refus de tuer PID %d (processus systeme).", pid)
        return

    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        _logger.info("kill_process_tree(PID %d): processus deja mort.", pid)
        return

    try:
        children = parent.children(recursive=True)
        _logger.info("kill_process_tree(PID %d): tuant %d enfant(s).", pid, len(children))

        for child in children:
            try:
                child.send_signal(15)
                _logger.info("  SIGTERM -> PID %d (%s)", child.pid, child.name())
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass

        try:
            parent.send_signal(15)
            _logger.info("  SIGTERM -> PID %d (%s)", parent.pid, parent.name())
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass

        psutil.wait_procs(children + [parent], timeout=sigkill_after)

        golem = parent.children(recursive=True) + [parent]
        for g in golem:
            try:
                if g.status() != psutil.STATUS_ZOMBIE:
                    g.kill()
                    _logger.info("  SIGKILL -> PID %d", g.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
    except psutil.NoSuchProcess:
        _logger.info("kill_process_tree(PID %d): processus deja mort.", pid)


def kill_gpu_processes(
    gpu_process_lister,
    terminate_pid,
    kill_vram_threshold_mib: float = 500,
    sigkill_after: int = 5,
) -> list[int]:
    """Tue les processus GPU compute et display au-dessus du seuil VRAM.

    Strategie : SIGTERM sur tous les targets, attend sigkill_after, puis SIGKILL les survivants.
    Utilise get_all_gpu_processes pour couvrir compute + display.

    Args:
        gpu_process_lister: callable() -> list[dict] (ex: gpu_monitor.gpu_processes).
        terminate_pid: callable(pid, signal) -> bool (ex: controller.terminate_pid).
        kill_vram_threshold_mib: seuil de VRAM en MiB pour cibler un processus.
        sigkill_after: delai en secondes entre SIGTERM et SIGKILL.

    Returns:
        Liste des PIDs tus.
    """
    raw_procs = gpu_process_lister() if gpu_process_lister else []
    all_procs = get_all_gpu_processes(compute_processes=raw_procs)

    if not all_procs:
        _logger.info("kill_gpu_processes: aucun processus GPU detecte (compute+display).")
        return []

    big_procs = [p for p in all_procs if p.get("vram_mib", 0) >= kill_vram_threshold_mib]

    if not big_procs:
        _logger.info("kill_gpu_processes: aucun processus GPU au-dessus de %.0f MiB. "
                      "Processus detectes: %s",
                      kill_vram_threshold_mib, all_procs)
        return []

    pids_killed: list[int] = []
    _logger.info("kill_gpu_processes: %d processus GPU au-dessus de %.0f MiB: %s",
                 len(big_procs), kill_vram_threshold_mib,
                 [(p["pid"], p.get("name", "?"), p.get("vram_mib", 0)) for p in big_procs])

    for p in big_procs:
        pid = p.get("pid", 0)
        if pid and pid > 1:
            terminate_pid(pid, "TERM")
            pids_killed.append(pid)

    time.sleep(sigkill_after)

    survivors = gpu_process_lister() if gpu_process_lister else []
    all_survivors = get_all_gpu_processes(compute_processes=survivors)
    for p in all_survivors:
        pid = p.get("pid", 0)
        if pid and pid in pids_killed and p.get("vram_mib", 0) >= kill_vram_threshold_mib:
            terminate_pid(pid, "KILL")
            _logger.info("kill_gpu_processes: SIGKILL survivant PID %d", pid)

    time.sleep(2)
    _logger.info("kill_gpu_processes: done. %d PIDs killed.", len(pids_killed))
    return pids_killed


def kill_vllm_workers_violent(timeout_seconds: int = 30) -> dict:
    """Tue agressivement TOUS les processus vLLM (EngineCore + workers TP + resource_tracker).

    Strategie :
    1. pgrep VLLM:: (EngineCore + Worker_TP)
    2. pgrep vllm serve
    3. Recurse enfants via psutil
    4. SIGTERM sur tous les PIDs, puis SIGKILL les survivants
    5. Force-kill final sur les residus GPU vLLM

    Args:
        timeout_seconds: delai maximal entre SIGTERM et SIGKILL.

    Returns:
        dict {success, message, pids_killed}
    """
    all_pids: set[int] = set()

    # Methode 1 : pgrep VLLM:: (EngineCore + Worker_TP)
    try:
        r = subprocess.run(
            ["pgrep", "-f", "VLLM::(?:EngineCore|Worker_TP)"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            for line in r.stdout.strip().splitlines():
                if line.strip().isdigit():
                    all_pids.add(int(line.strip()))
    except Exception as exc:
        _logger.debug("kill_vllm_workers_violent: pgrep VLLM:: failed: %s", exc)

    # Methode 2 : pgrep vllm serve
    try:
        r = subprocess.run(
            ["pgrep", "-f", "vllm serve"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            for line in r.stdout.strip().splitlines():
                if line.strip().isdigit():
                    all_pids.add(int(line.strip()))
    except Exception as exc:
        _logger.debug("kill_vllm_workers_violent: pgrep vllm serve failed: %s", exc)

    # Methode 3 : resource_tracker enfants du vllm serve
    for p in list(all_pids):
        try:
            parent = psutil.Process(p)
            for child in parent.children(recursive=True):
                all_pids.add(child.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    if not all_pids:
        _logger.info("kill_vllm_workers_violent: aucun processus vLLM detecte.")
        return {"success": True, "message": "Aucun processus vLLM detecte.", "pids_killed": []}

    pids = sorted(all_pids)
    _logger.info("kill_vllm_workers_violent: %d processus vLLM a eliminare: %s", len(pids), pids)

    # Phase SIGTERM
    for pid in pids:
        try:
            os.kill(pid, 15)
            _logger.info("  SIGTERM -> PID %d", pid)
        except ProcessLookupError:
            _logger.info("  PID %d deja mort", pid)
        except PermissionError:
            _logger.warning("  Permission refusee PID %d", pid)

    # Attendre que les processus meurent
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=timeout_seconds)
    while datetime.datetime.now() < deadline:
        still = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                still.append(pid)
            except ProcessLookupError:
                pass
        if not still:
            _logger.info("kill_vllm_workers_violent: tous les processus vLLM arretes proprement.")
            return {"success": True, "message": "Tous les processus vLLM arretes proprement.",
                    "pids_killed": pids}
        _logger.info("kill_vllm_workers_violent: en attente... %d processus restants.", len(still))
        time.sleep(2)

    _logger.warning("kill_vllm_workers_violent: timeout, SIGKILL %d processus restants.", len(still))
    for pid in still:
        try:
            os.kill(pid, 9)
            _logger.info("  SIGKILL -> PID %d", pid)
        except ProcessLookupError:
            pass

    time.sleep(2)

    # Force-kill final sur les residus GPU
    remaining = get_all_gpu_processes()
    vllm_left = [
        p for p in remaining
        if any(kw in p.get("name", "").lower() for kw in ["vllm", "python", "python3"])
        and p.get("vram_mib", 0) >= 100
    ]
    if vllm_left:
        _logger.warning("kill_vllm_workers_violent: %d processus GPU vLLM encore en vie, SIGKILL final.",
                        len(vllm_left))
        for p in vllm_left:
            try:
                os.kill(p["pid"], 9)
            except ProcessLookupError:
                pass

    _logger.info("kill_vllm_workers_violent: done. %d PIDs targeted.", len(pids))
    return {"success": True, "message": "vLLM tue (force).", "pids_killed": pids}


def _safe_int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
