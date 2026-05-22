"""
Service controller — start/stop/restart/force-stop des services.

Encapsule la logique de controle admin. Utilise CommandRunner pour
toutes les commandes systeme. Respecte admin.allow_force_stop.

Inclut la logique aggressive vLLM :
- kill_vllm_workers_violent pour EngineCore + Worker_TP + resource_tracker
- wait_for_vram_free avant restart
- wait_for_llm_prompt_ready pour verifier la generation avant de Considerer un LLM pret
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from llm_dashboard.monitors.gpu.processes import (
    kill_display_processes as _kill_display_processes,
    kill_gpu_processes as _kill_gpu_processes_from_lister,
    kill_vllm_workers_violent as _kill_vllm_workers_violent,
    process_vram_mib as _process_vram_mib,
)
from llm_dashboard.services.health import (
    wait_for_llm_prompt_ready as _wait_for_llm_prompt_ready,
    wait_for_vram_free as _wait_for_vram_free,
    check_llm_prompt_ready as _check_llm_prompt_ready,
    reset_prompt_ready as _reset_prompt_ready,
)

logger = logging.getLogger("dashboard-llm.control")


@dataclass(frozen=True)
class ControlResult:
    """Resultat d'une operation de controle (start/stop/restart/force_stop)."""

    key: str              # cle du service
    success: bool
    message: str
    stdout: str = ""
    stderr: str = ""
    killed_pids: tuple[int, ...] = ()


class ServiceController:
    """Controle du cycle de vie des services (start/stop/restart/force_stop).

    Utilise ServiceRegistry pour les configs et CommandRunner pour l'execution.
    Les operations destructives (force_stop, kill GPU) sont gardees par
    admin.allow_force_stop.
    """

    def __init__(self, registry, runner, vram_checker=None, port_checker=None,
                  gpu_process_lister=None, active_key_getter=None,
                  base_url_getter=None,
                  allow_force_stop: bool = False):
        """Initialise le controller.

        Args:
            registry: ServiceRegistry
            runner: CommandRunner
            vram_checker: callable() -> dict (ex: get_vram_status)
            port_checker: callable(port, timeout) -> bool (ex: wait_for_port_free)
            gpu_process_lister: callable() -> list[dict] (ex: get_gpu_processes)
            active_key_getter: callable(group) -> key actif, si connu
            base_url_getter: callable(key) -> base_url pour prompt-ready check
            allow_force_stop: si True, autorise fuser/kill GPU
        """
        self.registry = registry
        self.runner = runner
        self._vram_checker = vram_checker
        self._port_checker = port_checker
        self._gpu_process_lister = gpu_process_lister
        self._active_key_getter = active_key_getter
        self._base_url_getter = base_url_getter
        self.allow_force_stop = allow_force_stop

    # ---- API publique ----

    def start_service(self, key: str) -> ControlResult:
        """Demarre un service. Si groupe exclusif, arrete d'abord le concurrent."""
        svc = self.registry.get(key)
        if svc is None:
            return ControlResult(key, False, f"Service inconnu: {key}")
        if not svc.systemd_unit and not svc.start_command:
            return ControlResult(key, False, f"Pas de systemd_unit ni start_command pour: {key}")

        # Verifier VRAM (somme totale libre sur tous les GPUs)
        if svc.vram_min_mib > 0 and self._vram_checker:
            vram = self._vram_checker()
            if vram.get("enabled") and not vram.get("error"):
                gpus = vram.get("gpus", [])
                total_free = sum(gpu["free_mb"] for gpu in gpus)
                if total_free < svc.vram_min_mib:
                    gpu_details = ", ".join(
                        f"GPU {g['index']} ({g['name']}): {g['free_mb']:.0f} MiB"
                        for g in gpus
                    )
                    return ControlResult(key, False,
                        f"VRAM totale libre: {total_free:.0f} MiB "
                        f"(min: {svc.vram_min_mib:.0f} MiB). "
                        f"Detail: {gpu_details}")

        # Arreter le concurrent si groupe exclusif
        if svc.exclusive_group and self._active_key_getter:
            running_key = self._active_key_getter(svc.exclusive_group)
            if running_key and running_key != key:
                self.stop_service(running_key)
                time.sleep(3)

        # systemd prioritaire, puis start_command
        if svc.systemd_unit:
            result = self.runner.systemctl_start(svc.systemd_unit, timeout=60)
        else:
            result = self.runner.run_command(svc.start_command, timeout=60)
        if result.success:
            return ControlResult(key, True, f"Service {key} demarre.")
        return ControlResult(key, False,
            f"Echec du demarrage (rc={result.returncode}): {result.stderr}",
            stderr=result.stderr)

    def stop_service(self, key: str) -> ControlResult:
        """Arrete un service proprement (systemctl stop + fallback agressive).

        STRATEGIE vLLM SPECIFIQUE :
        - Timeout systemctl stop passe a 60s pour vLLM (5 procs, ~28 GiB VRAM)
        - kill_vllm_workers_violent pour tuer EngineCore + Worker_TP0/TP1 + resource_tracker
        - wait_for_vram_free pour s'assurer que la VRAM est vraiment libre
        - kill_display_processes pour liberer les residus display GPU
        - reset_prompt_ready pour invalidation du cache LLM
        """
        svc = self.registry.get(key)
        if svc is None:
            return ControlResult(key, False, f"Service inconnu: {key}")
        if not svc.systemd_unit and not svc.stop_command:
            return ControlResult(key, False, f"Pas de systemd_unit ni stop_command pour: {key}")

        port = svc.port or 0
        is_vllm = "vllm" in key.lower() or "vllm" in (svc.display_name or "").lower()
        is_llm = svc.role == "llm"
        is_any_llm_8080 = is_llm and port == 8080

        # Reset cache prompt-ready si on arrete un LLM sur 8080
        if is_any_llm_8080:
            _reset_prompt_ready()

        # Etape 1: systemctl stop (timeout 60s pour vLLM, 15s sinon)
        stop_timeout = 60 if is_vllm else 15
        logger.info("stop_service(%s): systemctl stop (timeout=%ds)...", key, stop_timeout)
        if svc.systemd_unit:
            result = self.runner.systemctl_stop(svc.systemd_unit, timeout=stop_timeout)
        else:
            result = self.runner.run_command(svc.stop_command, timeout=stop_timeout)
        if not result.success:
            if "inactive" in result.stderr.lower() or "not loaded" in result.stderr.lower():
                logger.info("stop_service(%s): already inactive.", key)
            else:
                logger.warning("stop_service(%s): systemctl stop failed (rc=%d): %s",
                              key, result.returncode, result.stderr[:200])
                if not self.allow_force_stop:
                    return ControlResult(key, False,
                        f"Echec de l'arret (rc={result.returncode}): {result.stderr}",
                        stderr=result.stderr)
            if svc.systemd_unit and self.allow_force_stop:
                self.runner.systemctl_kill(svc.systemd_unit, timeout=10)

        # Etape 1.5: vLLM SPECIFIQUE — tuer agressivement les workers
        if is_vllm:
            logger.info("stop_service(%s): kill_vllm_workers_violent...", key)
            vllm_result = _kill_vllm_workers_violent(timeout_seconds=30)
            logger.info("stop_service(%s): vllm kill result: %s", key, vllm_result["message"])

        # Etape 2: verifier le port
        if port and self._port_checker:
            if not self._port_checker(port, timeout=8):
                if not self.allow_force_stop:
                    return ControlResult(key, False,
                        f"Port {port} encore occupe apres stop; force stop desactive.")
                logger.warning("stop_service(%s): port %d still occupied, force kill...", key, port)
                self.runner.fuser_kill_port(port, signal="TERM", timeout=10)
                time.sleep(3)
                if not self._port_checker(port, timeout=5):
                    self.runner.fuser_kill_port(port, signal="KILL", timeout=10)
                    time.sleep(2)

        # Etape 3: tuer les processus GPU residuels (LLM uniquement, seuil BAS pour vLLM)
        if is_llm:
            threshold = 100 if is_vllm else 500
            logger.info("stop_service(%s): kill_gpu_processes (seuil=%.0f MiB)...", key, threshold)
            killed = self._kill_gpu_processes_with_fallback(threshold, sigkill_after=5)
            if killed:
                logger.info("stop_service(%s): %d GPU compute processes killed.", key, len(killed))
                time.sleep(2)
            killed_display = _kill_display_processes(vram_threshold_mib=threshold, sigkill_after=3)
            if killed_display:
                logger.info("stop_service(%s): %d display GPU processes killed.", key, len(killed_display))

        # Etape 4: verification VRAM libre pour vLLM
        if is_vllm and self._vram_checker:
            vram_min = svc.vram_min_mib or 3072
            logger.info("stop_service(%s): wait_for_vram_free (target=%.0f MiB/gpu)...", key, vram_min)
            vram_ok = _wait_for_vram_free(
                self._vram_checker,
                max_wait_seconds=30,
                target_per_gpu_mib=vram_min,
            )
            if not vram_ok:
                logger.warning("stop_service(%s): VRAM pas completement libre!", key)

        # Etape 5: verification finale
        if port and self._port_checker:
            if not self._port_checker(port, timeout=5):
                return ControlResult(key, False,
                    f"Port {port} encore occupe apres stop et force kill. Processus GPU residuels?")

        return ControlResult(key, True, f"Service {key} arrete.")

    def restart_service(self, key: str) -> ControlResult:
        """Redemarre un service (stop + wait_for_vram_free + start + wait_for_llm_prompt_ready).

        Pour les services vLLM :
        - wait_for_vram_free attend libération VRAM (~28 GiB)
        - kill GPU residus avec seuil bas (100 MiB)
        - wait_for_llm_prompt_ready poll jusqu'à génération tokens
        """
        svc = self.registry.get(key)
        is_vllm = svc and ("vllm" in key.lower() or "vllm" in (svc.display_name or "").lower())
        is_llm = svc and svc.role == "llm"
        port_8080 = svc and svc.port == 8080

        stop_result = self.stop_service(key)

        # Attendre explicitement que la VRAM soit libre avant de relancer
        if self._vram_checker:
            vram_min = (svc.vram_min_mib or 1024) if svc else 1024
            wait_sec = 30 if is_vllm else 10
            logger.info("restart_service(%s): wait_for_vram_free (target=%.0f MiB, wait=%ds)...",
                        key, vram_min, wait_sec)
            _wait_for_vram_free(self._vram_checker, max_wait_seconds=wait_sec,
                                target_per_gpu_mib=vram_min)

        # Tuer un dernier coup les residus GPU (sécurité)
        self._kill_gpu_processes_with_fallback(100, sigkill_after=3)
        time.sleep(2)

        start_result = self.start_service(key)

        # Pour LLM sur port 8080 : verifier que le modele genere bien des tokens
        if is_llm and port_8080 and start_result.success:
            base_url = None
            if self._base_url_getter:
                base_url = self._base_url_getter(key)
            if not base_url and svc:
                base_url = svc.base_url
            final_url = base_url or "http://127.0.0.1:8080"

            _reset_prompt_ready()
            logger.info("restart_service(%s): waiting for LLM prompt readiness...", key)
            prompt_ok = _wait_for_llm_prompt_ready(
                base_url=final_url,
                timeout_seconds=120,
                interval=5,
            )
            if not prompt_ok:
                logger.warning("restart_service(%s): LLM started but prompt check TIMEOUT", key)
                start_result = ControlResult(
                    key, start_result.success,
                    start_result.message + " (ATTENTION: verification generation en cours)",
                    stdout=start_result.stdout,
                    stderr=start_result.stderr,
                    killed_pids=start_result.killed_pids,
                )
            else:
                logger.info("restart_service(%s): LLM prompt-ready PASSED", key)

        return start_result

    def force_stop_service(self, key: str) -> ControlResult:
        """Force kill d'un service (stop normal + kill GPU compute+display + fuser -KILL)."""
        if not self.allow_force_stop:
            return ControlResult(key, False,
                "Force stop refuse: admin.allow_force_stop est desactive.")

        svc = self.registry.get(key)
        if svc is None:
            return ControlResult(key, False, f"Service inconnu: {key}")

        normal_result = self.stop_service(key)

        # Kill GPU processes agressif (seuil bas, compute + display)
        killed_pids = self._kill_gpu_processes_with_fallback(threshold_mib=100, sigkill_after=5)

        # Force kill sur le port
        if svc.port:
            self.runner.fuser_kill_port(svc.port, signal="KILL", timeout=15)
            time.sleep(2)
            if self._port_checker and not self._port_checker(svc.port, timeout=5):
                return ControlResult(key, False,
                    f"Port {svc.port} encore occupe apres force kill!",
                    killed_pids=tuple(killed_pids))

        return ControlResult(key, True,
            f"Force kill {key} effectue. {len(killed_pids)} PIDs GPU tus.",
            killed_pids=tuple(killed_pids),
            stdout=normal_result.message)

    def stop_group(self, group: str) -> list[ControlResult]:
        """Arrete tous les services d'un groupe exclusif."""
        results = []
        for svc in self.registry.by_group(group):
            if svc.systemd_unit or svc.stop_command:
                if svc.systemd_unit:
                    result = self.runner.systemctl_stop(svc.systemd_unit, timeout=60)
                else:
                    result = self.runner.run_command(svc.stop_command, timeout=60)
                if result.success:
                    results.append(ControlResult(svc.key, True, "stopped"))
                else:
                    results.append(ControlResult(svc.key, False,
                        result.stderr, stderr=result.stderr))

        # Nettoyage du port du groupe
        group_svc = next(iter(self.registry.by_group(group)), None)
        if group_svc and group_svc.port:
            time.sleep(3)
            if self._port_checker and not self._port_checker(group_svc.port, timeout=5):
                if self.allow_force_stop:
                    self.runner.fuser_kill_port(group_svc.port, signal="TERM", timeout=10)
                    time.sleep(3)
                else:
                    logger.warning(
                        "stop_group(%s): port %d still occupied; force stop disabled.",
                        group, group_svc.port,
                    )

        # GPU cleanup (compute + display)
        if self.allow_force_stop:
            self._kill_gpu_processes_with_fallback(threshold_mib=500, sigkill_after=5)
            time.sleep(2)

        return results

    # ---- PID management ----

    def terminate_pid(self, pid: int, signal_name: str = "TERM") -> bool:
        """Envoie un signal a un processus.

        Args:
            pid: PID du processus (> 1)
            signal_name: 'TERM' (signal 15) ou 'KILL' (signal 9)

        Returns:
            True si le signal a ete envoye, False si le processus n'existe pas.
        """
        if pid <= 1:
            logger.warning("Refusing to signal PID %d (system process)", pid)
            return False
        if signal_name not in ("TERM", "KILL"):
            raise ValueError(f"Invalid signal: {signal_name}")

        try:
            self.runner.kill_pid(pid, signal_name)
            logger.info("Sent SIG%s to PID %d", signal_name, pid)
            return True
        except ProcessLookupError:
            logger.info("PID %d already dead", pid)
            return False
        except PermissionError:
            logger.warning("Permission denied for PID %d", pid)
            return False

    # ---- Interne ----

    def _kill_gpu_processes(self, threshold_mib: int = 500,
                            sigkill_after: int = 5) -> list[int]:
        """Tue les processus GPU compute au-dessus du seuil de VRAM (legacy).

        Version interne qui utilise uniquement les processus compute
        returns GPU monitor.
        """
        if not self._gpu_process_lister:
            return []

        processes = self._gpu_process_lister()
        if not processes:
            logger.info("_kill_gpu_processes: no GPU processes found.")
            return []

        big_procs = [p for p in processes if _process_vram_mib(p) >= threshold_mib]

        if not big_procs:
            logger.info("_kill_gpu_processes: no GPU process above %d MiB.", threshold_mib)
            return []

        pids_killed = []
        logger.info("_kill_gpu_processes: %d GPU processes above %d MiB",
                    len(big_procs), threshold_mib)

        # SIGTERM
        for p in big_procs:
            pid = _safe_process_pid(p)
            if pid is not None and self.terminate_pid(pid, "TERM"):
                pids_killed.append(pid)

        time.sleep(sigkill_after)

        # Survivants → SIGKILL
        survivors = self._gpu_process_lister()
        survivor_pids = {
            pid for p in survivors
            if (pid := _safe_process_pid(p)) is not None
            and _process_vram_mib(p) >= threshold_mib
        }
        if survivor_pids:
            logger.warning("_kill_gpu_processes: %d processes survived SIGTERM",
                          len(survivor_pids))
            for pid in survivor_pids:
                self.terminate_pid(pid, "KILL")
            time.sleep(2)

        logger.info("_kill_gpu_processes: done. %d PIDs killed.", len(pids_killed))
        return pids_killed

    def _kill_gpu_processes_with_fallback(self, threshold_mib: int = 500,
                                          sigkill_after: int = 5) -> list[int]:
        """Tue les processus GPU compute + display au-dessus du seuil de VRAM.

        Utilise kill_gpu_processes de llm_dashboard.monitors.gpu.processes
        qui couvre compute ET display (via get_all_gpu_processes).

        Args:
            threshold_mib: seuil minimum de VRAM en MiB pour cibler un processus
            sigkill_after: delai en secondes avant SIGKILL apres SIGTERM

        Returns:
            Liste des PIDs tues.
        """
        if not self._gpu_process_lister:
            return []

        processes = self._gpu_process_lister()
        if not processes:
            logger.info("_kill_gpu_processes: no GPU processes found.")
            return []

        big_procs = [p for p in processes if _process_vram_mib(p) >= threshold_mib]

        if not big_procs:
            logger.info("_kill_gpu_processes: no GPU process above %d MiB.", threshold_mib)
            return []

        pids_killed = []
        logger.info("_kill_gpu_processes: %d GPU processes above %d MiB",
                   len(big_procs), threshold_mib)

        # SIGTERM
        for p in big_procs:
            pid = _safe_process_pid(p)
            if pid is not None and self.terminate_pid(pid, "TERM"):
                pids_killed.append(pid)

        time.sleep(sigkill_after)

        # Survivants → SIGKILL
        survivors = self._gpu_process_lister()
        survivor_pids = {
            pid for p in survivors
            if (pid := _safe_process_pid(p)) is not None
            and _process_vram_mib(p) >= threshold_mib
        }
        if survivor_pids:
            logger.warning("_kill_gpu_processes: %d processes survived SIGTERM",
                         len(survivor_pids))
            for pid in survivor_pids:
                self.terminate_pid(pid, "KILL")
            time.sleep(2)

        logger.info("_kill_gpu_processes: done. %d PIDs killed.", len(pids_killed))
        return pids_killed





def _safe_process_pid(proc: dict):
    """Extrait un PID valide (> 1) d'un dict processus. Retourne None si invalide."""
    try:
        pid = int(proc.get("pid", 0) or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 1:
        return None
    return pid

