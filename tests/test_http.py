"""Tests du client HTTP face aux pannes réelles de data.grandlyon.com (sans réseau)."""

from __future__ import annotations

import logging

import pytest
import requests

from pipeline import http
from pipeline.export import snapshot
from pipeline.ingest import velov

URL = "https://download.data.grandlyon.com/files/rdata/jcd_jcdecaux.jcdvelov/gbfs.json"


def response(body: bytes, status: int = 200, content_type: str = "application/json") -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = body
    r.headers["Content-Type"] = content_type
    r.url = URL
    return r


class FakeSession:
    """Renvoie les réponses (ou lève les exceptions) dans l'ordre."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_valid_json_is_returned():
    assert http.fetch_json(URL, FakeSession(response(b'{"version": "3.0"}'))) == {"version": "3.0"}


def test_empty_body_is_retried_then_succeeds(caplog):
    # Cas réel : HTTP 200 avec un corps vide (« Expecting value: line 1 column 1 (char 0) »).
    pauses = []
    session = FakeSession(
        response(b""),
        response(b"<html>maintenance</html>", content_type="text/html"),
        response(b'{"ok": true}'),
    )
    with caplog.at_level(logging.WARNING, logger="http"):
        assert http.fetch_json(URL, session, sleep=pauses.append) == {"ok": True}
    assert session.calls == 3
    assert pauses == list(http.INVALID_BODY_RETRY_DELAYS_S)
    assert "text/html" in caplog.text and "maintenance" in caplog.text


def test_body_never_json_raises_source_unavailable():
    session = FakeSession(response(b""), response(b""), response(b""))
    with pytest.raises(http.SourceUnavailable, match="non JSON après 3 tentatives"):
        http.fetch_json(URL, session, sleep=lambda s: None)


def test_connect_timeout_raises_source_unavailable():
    # Cas réel : « ConnectTimeout … Max retries exceeded » après les 5 essais d'urllib3.
    session = FakeSession(requests.exceptions.ConnectTimeout("Max retries exceeded"))
    with pytest.raises(http.SourceUnavailable, match="injoignable : ConnectTimeout"):
        http.fetch_json(URL, session)
    assert session.calls == 1  # urllib3 a déjà retenté : pas de nouvelle boucle


def test_server_errors_after_retries_raise_source_unavailable():
    session = FakeSession(requests.exceptions.RetryError("too many 503 error responses"))
    with pytest.raises(http.SourceUnavailable, match="RetryError"):
        http.fetch_json(URL, session)


def test_client_error_stays_a_real_failure():
    # Une 404 signale une URL changée : le workflow doit échouer, pas sauter la collecte.
    with pytest.raises(requests.HTTPError):
        http.fetch_json(URL, FakeSession(response(b"Not found", status=404)))


def test_report_unavailable_writes_a_github_annotation(monkeypatch, capsys, caplog):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with caplog.at_level(logging.WARNING):
        http.report_unavailable(logging.getLogger("velov"), http.SourceUnavailable("panne à 100 %\nfin"))
    assert capsys.readouterr().out == "::warning title=Source indisponible::panne à 100 %25%0Afin\n"
    assert "collecte sautée" in caplog.text


def test_report_unavailable_prints_nothing_outside_github(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    http.report_unavailable(logging.getLogger("velov"), http.SourceUnavailable("panne"))
    assert capsys.readouterr().out == ""


def unavailable(*args, **kwargs):
    raise http.SourceUnavailable("download.data.grandlyon.com injoignable : ConnectTimeout")


def test_velov_collection_is_skipped_without_failing(monkeypatch):
    monkeypatch.setattr(velov, "collect", unavailable)
    assert velov.main(["status", "--local"]) == 0


def test_snapshot_is_skipped_without_failing(monkeypatch):
    monkeypatch.setattr(snapshot, "export", unavailable)
    assert snapshot.main(["--local"]) == 0


def test_other_errors_still_fail(monkeypatch):
    def broken(*args, **kwargs):
        raise KeyError("station_status")  # flux GBFS changé : vrai problème

    monkeypatch.setattr(velov, "collect", broken)
    with pytest.raises(KeyError):
        velov.main(["status", "--local"])
