"""Client HTTP avec retries : les flux open data tombent parfois quelques minutes."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from pipeline.config import HTTP_TIMEOUT_S, USER_AGENT

log = logging.getLogger("http")

# Un corps vide ou une page HTML à la place du JSON (observé ~3 fois par jour sur
# data.grandlyon.com fin 2026) : on retente après ces pauses, en secondes.
INVALID_BODY_RETRY_DELAYS_S = (10, 30)


class SourceUnavailable(RuntimeError):
    """La source ne répond pas, ou pas avec du JSON, malgré les nouvelles tentatives.

    Panne passagère côté producteur, pas un bug du pipeline : la collecte est sautée et le
    trou apparaît dans la couverture calculée chaque nuit (pipeline.ingest.compact).
    """


def build_session() -> requests.Session:
    retry = Retry(
        total=4,
        backoff_factor=2,  # 0 s, 2 s, 4 s, 8 s
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session


def fetch_json(
    url: str,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """GET puis JSON. Lève SourceUnavailable si la source reste muette ou illisible.

    Les erreurs réseau et les codes 429/5xx sont déjà retentés par la session (urllib3) ;
    un corps qui n'est pas du JSON est retenté ici. Une erreur 4xx (URL changée, accès
    refusé) reste une vraie erreur : elle doit faire échouer le workflow.
    """
    session = session or build_session()
    delays = (*INVALID_BODY_RETRY_DELAYS_S, None)
    for attempt, delay in enumerate(delays, start=1):
        try:
            response = session.get(url, timeout=HTTP_TIMEOUT_S)
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.RetryError) as exc:
            raise SourceUnavailable(f"{url} injoignable : {type(exc).__name__}") from exc
        response.raise_for_status()
        try:
            return response.json()
        except ValueError:
            body = response.text[:80]
            log.warning(
                "Réponse non JSON (tentative %s/%s) : HTTP %s, %s, %s octets, début %r",
                attempt,
                len(delays),
                response.status_code,
                response.headers.get("Content-Type", "type inconnu"),
                len(response.content),
                body,
            )
            if delay is None:
                raise SourceUnavailable(f"{url} : réponse non JSON après {attempt} tentatives") from None
            sleep(delay)
    raise AssertionError("inaccessible")  # pragma: no cover


def report_unavailable(logger: logging.Logger, exc: SourceUnavailable) -> None:
    """Signale une collecte sautée : avertissement dans les logs et annotation dans GitHub Actions."""
    logger.warning("Source indisponible, collecte sautée : %s", exc)
    if os.getenv("GITHUB_ACTIONS") == "true":
        # Commande de workflow : % et retours à la ligne doivent être échappés.
        message = str(exc).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::warning title=Source indisponible::{message}", flush=True)
