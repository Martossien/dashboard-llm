"""
Service health checking — verification de l'etat des services.

Les fonctions ici font des appels reseau (HTTP, socket TCP), mais
elles sont isolees dans ce module. Le ServiceRegistry, lui, reste pur.
Inclut egalement les utilitaires VRAM wait et prompt-ready check.
"""

import datetime
import json
import logging
import socket
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("dashboard-llm.services.health")

# import conditionnel : requests peut ne pas etre disponible
try:
    import requests as _requests
except Exception:
    _requests = None

# ============================================================================
# Cache prompt-ready LLM (module-level, debounce+cooldown)
# ============================================================================

_LLM_PROMPT_READY: dict[str, Any] = {
    "is_ready": False,
    "last_check": 0.0,
    "cooldown_seconds": 15.0,
    "consecutive_fails": 0,
}


def reset_prompt_ready() -> None:
    """Reset le cache prompt-ready quand un service LLM est arre/redeamarr."""
    _LLM_PROMPT_READY["is_ready"] = False
    _LLM_PROMPT_READY["last_check"] = 0.0
    _LLM_PROMPT_READY["consecutive_fails"] = 0


def get_prompt_ready_state() -> dict[str, Any]:
    """Retourne le cache global (pour lecture/API)."""
    return dict(_LLM_PROMPT_READY)


def check_llm_prompt_ready(
    base_url: str = "http://127.0.0.1:8080",
) -> bool:
    """Verifie qu'un LLM sur base_url est VRAIMENT pret en envoyant un prompt test.

    Auto-detecte le model via /v1/models, puis POST /v1/chat/completions avec un
    prompt minimal ("?"). Retourne True uniquement si la reponse contient du contenu
    (content ou reasoning).

    Debounce : 2s minimum entre tentatives quand non-ready.
    Cooldown : 15s cache quand ready.

    Returns:
        True si le modele a genere des tokens, False sinon.
    """
    if _requests is None:
        return False

    now = time.time()
    if not _LLM_PROMPT_READY["is_ready"] and (now - _LLM_PROMPT_READY["last_check"]) < 2:
        return _LLM_PROMPT_READY["is_ready"]
    if _LLM_PROMPT_READY["is_ready"] and (now - _LLM_PROMPT_READY["last_check"]) < _LLM_PROMPT_READY["cooldown_seconds"]:
        return True

    models_url = base_url.rstrip("/") + "/v1/models"
    chat_url = base_url.rstrip("/") + "/v1/chat/completions"

    model_id = "default"
    try:
        resp = _requests.get(models_url, timeout=2)
        if resp.status_code == 200:
            data = resp.json()
            if "data" in data and len(data["data"]) > 0:
                model_id = data["data"][0].get("id", "default")
    except Exception:
        pass

    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "?"}],
        "max_tokens": 16,
    }

    try:
        resp = _requests.post(chat_url, json=payload, timeout=15)
        if resp.status_code == 200:
            body = resp.json()
            msg = body.get("choices", [{}])[0].get("message", {})
            content = msg.get("content", "") or msg.get("reasoning", "")
            if content:
                _LLM_PROMPT_READY["is_ready"] = True
                _LLM_PROMPT_READY["last_check"] = now
                _LLM_PROMPT_READY["consecutive_fails"] = 0
                logger.info("LLM prompt check PASSED (model=%s, %d chars)",
                            model_id, len(content))
                return True
            finish = body.get("choices", [{}])[0].get("finish_reason", "")
            if finish:
                logger.debug("LLM prompt check PARTIAL: finish=%s no content", finish)
        elif resp.status_code == 429:
            logger.debug("LLM prompt check BUSY (429)")
        else:
            logger.debug("LLM prompt check HTTP %d", resp.status_code)
    except _requests.exceptions.ConnectTimeout:
        logger.debug("LLM prompt check timeout")
    except _requests.exceptions.ConnectionError:
        pass
    except Exception as e:
        logger.debug("LLM prompt check error: %s", e)

    _LLM_PROMPT_READY["is_ready"] = False
    _LLM_PROMPT_READY["last_check"] = now
    return False


def wait_for_llm_prompt_ready(
    base_url: str = "http://127.0.0.1:8080",
    timeout_seconds: int = 120,
    interval: int = 5,
) -> bool:
    """Poll until the LLM at base_url can generate tokens.

    Utilise check_llm_prompt_ready avec reset/cache entre chaque essai.
    Used after start/restart to block until model is truly ready.

    Args:
        base_url: URL de base du service LLM (ex: "http://127.0.0.1:8080").
        timeout_seconds: delai maximal de poll.
        interval: intervalle entre essais en secondes.

    Returns:
        True si le modele est ready dans les temps, False si timeout.
    """
    logger.info("wait_for_llm_prompt_ready: starting poll (base_url=%s, timeout=%ds, interval=%ds)...",
                base_url, timeout_seconds, interval)
    t0 = time.time()
    n = 0
    while (time.time() - t0) < timeout_seconds:
        n += 1
        reset_prompt_ready()
        if check_llm_prompt_ready(base_url=base_url):
            elapsed = time.time() - t0
            logger.info("wait_for_llm_prompt_ready: PASSED in %.0fs after %d attempt(s)",
                        elapsed, n)
            return True
        logger.debug("wait_for_llm_prompt_ready: attempt %d failed (%.0fs elapsed)",
                     n, time.time() - t0)
        time.sleep(interval)

    elapsed = time.time() - t0
    logger.warning("wait_for_llm_prompt_ready: TIMEOUT after %.0fs and %d attempts",
                   elapsed, n)
    return False


def check_service_health(base_url: str, health_endpoint: str,
                         timeout_seconds: float = 2.0) -> tuple[str, float | None]:
    """Verifie la sante d'un service via HTTP GET sur son health endpoint.

    Args:
        base_url: URL de base (ex: "http://127.0.0.1:8080")
        health_endpoint: chemin du health check (ex: "/health")
        timeout_seconds: timeout HTTP en secondes

    Returns:
        tuple (status, latency_seconds):
        - status: "UP" si HTTP < 400, "DOWN" sinon
        - latency_seconds: temps de reponse en secondes, ou None si echec
    """
    if _requests is None:
        return "DOWN", None

    url = base_url.rstrip("/") + "/" + health_endpoint.lstrip("/")
    start = time.time()
    try:
        response = _requests.get(url, timeout=timeout_seconds)
        latency = time.time() - start
        status = "UP" if response.status_code < 400 else "DOWN"
        return status, latency
    except Exception as e:
        logger.debug("check_service_health error for %s: %s", url, e)
        return "DOWN", None


def check_port_is_open(host: str = "127.0.0.1", port: int = 8080,
                       timeout: float = 1.0) -> bool:
    """Verifie si un port TCP est ouvert (connexion acceptee).

    Args:
        host: adresse IP
        port: numero de port
        timeout: timeout socket en secondes

    Returns:
        True si le port accepte les connexions.
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        result = sock.connect_ex((host, port))
        sock.close()
        return result == 0
    except Exception:
        return False


def wait_for_port_free(host: str = "127.0.0.1", port: int = 8080,
                       timeout: int = 10) -> bool:
    """Attend qu'un port TCP soit libere.

    Args:
        host: adresse IP
        port: numero de port
        timeout: temps maximum d'attente en secondes

    Returns:
        True si le port est libre, False si toujours occupe apres timeout.
    """
    for _ in range(timeout):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1)
            result = sock.connect_ex((host, port))
            sock.close()
            if result != 0:  # connexion refusee = port libre
                return True
        except Exception:
            return True
        time.sleep(1)
    return False


def wait_for_vram_free(
    vram_checker: Callable[[], dict],
    max_wait_seconds: int = 30,
    target_per_gpu_mib: int = 1024,
    interval: int = 3,
) -> bool:
    """Attend que chaque GPU ait au moins target_per_gpu_mib de VRAM libre.

    Args:
        vram_checker: callable() -> dict avec cle "gpus" (liste de dicts avec "free_mb").
        max_wait_seconds: delai d'attente maximum.
        target_per_gpu_mib: VRAM libre minimum par GPU en MiB.
        interval: intervalle entre poll en secondes.

    Returns:
        True si tous les GPUs sont libres, False si timeout.
    """
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=max_wait_seconds)
    while datetime.datetime.now() < deadline:
        try:
            vram = vram_checker()
        except Exception:
            return True  # Si on ne peut pas lire la VRAM, on continue
        if not vram.get("gpus"):
            return True
        all_free = True
        for g in vram["gpus"]:
            if g["free_mb"] < target_per_gpu_mib:
                all_free = False
                logger.info("wait_for_vram_free: GPU %s (%.0f/%.0f MiB libres, objectif=%.0f) — attends...",
                            g["index"], g["free_mb"], g["total_mb"], target_per_gpu_mib)
                break
        if all_free:
            logger.info("wait_for_vram_free: VRAM OK sur tous les GPUs.")
            return True
        time.sleep(interval)

    logger.warning("wait_for_vram_free: timeout apres %ds — VRAM pas encore libre.", max_wait_seconds)
    return False


def check_systemd_unit_active(unit: str, timeout: int = 3) -> bool:
    """Verifie si un service systemd est actif via CommandRunner.

    Args:
        unit: nom du service systemd (ex: "launch_llm.service")
        timeout: timeout subprocess en secondes

    Returns:
        True si systemctl is-active retourne "active" ou "activating".
    """
    from llm_dashboard.services.commands import CommandRunner
    runner = CommandRunner()
    try:
        result = runner.systemctl_is_active(unit, timeout=timeout)
        return result.success and result.stdout.strip() in ("active", "activating")
    except ValueError as e:
        logger.debug("check_systemd_unit_active validation error for %s: %s", unit, e)
        return False
