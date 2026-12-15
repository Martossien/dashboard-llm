"""
Service metrics — Ollama model list and llama.cpp Prometheus metrics.

No dependency on monitor.py — takes config as a parameter.
"""

import logging

import requests as _requests

from llm_dashboard.services.detection import join_url

_logger = logging.getLogger("dashboard-llm.metrics")


def _parse_prometheus_metrics(text: str) -> dict:
    result = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        parts = stripped.rsplit(" ", 1)
        if len(parts) == 2:
            key = parts[0].split("{")[0].strip()
            try:
                result[key] = float(parts[1])
            except ValueError:
                pass
    return result


def get_ollama_models(config: dict) -> list:
    svc = config.get("services", {}).get("ollama", {})
    if not svc.get("base_url"):
        return []
    url = join_url(svc["base_url"], "/api/tags")
    timeout = svc.get("timeout_seconds", 3)
    try:
        resp = _requests.get(url, timeout=timeout)
        if resp.status_code == 200:
            return resp.json().get("models", [])
    except Exception:
        pass
    return []


# Backends qui n'exposent pas d'endpoint /metrics Prometheus.
#   ik_llama.cpp : repond HTTP 501 "This server does not support metrics endpoint"
#   ollama / proxy : pas de /metrics (404)
# Les interroger produisait un aller-retour inutile par service et par poll, et
# noyait les logs de llama-server sous les 501 (mesure : ~4000 par jour).
NO_METRICS_BACKENDS = {"ik_llama.cpp", "ollama", "proxy"}


def get_llama_metrics(config: dict) -> dict:
    services = config.get("services", {})
    seen_urls = set()
    for svc_key, svc_conf in services.items():
        if not isinstance(svc_conf, dict):
            continue
        base_url = svc_conf.get("base_url")
        if not base_url:
            continue
        if svc_conf.get("backend") in NO_METRICS_BACKENDS:
            continue
        # Les services d'un meme groupe exclusif partagent le port : un seul
        # tourne a la fois, inutile d'interroger la meme URL plusieurs fois.
        url = join_url(base_url, "/metrics")
        if url in seen_urls:
            continue
        seen_urls.add(url)
        try:
            resp = _requests.get(url, timeout=2)
            if resp.status_code == 200:
                return _parse_prometheus_metrics(resp.text)
        except Exception:
            continue
    return {}
