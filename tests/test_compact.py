"""Compaction testée avec un faux Hugging Face (aucun appel réseau)."""

import io
from datetime import date
from types import SimpleNamespace

import huggingface_hub
import pandas as pd
from conftest import STATUS_V2

from pipeline.config import HubSettings
from pipeline.ingest import compact
from pipeline.ingest.gbfs import parse_station_status

FOLDER = "raw/velov/station_status/date=2026-10-28"


class FakeApi:
    def __init__(self, files):
        self.files = files
        self.commits = []

    def list_repo_tree(self, repo_id, path_in_repo, repo_type):
        return [SimpleNamespace(path=p) for p in self.files if p.startswith(path_in_repo)]

    def create_commit(self, repo_id, operations, commit_message, repo_type):
        self.commits.append(operations)


def fake_hub(monkeypatch, api, local_files=None):
    monkeypatch.setattr(compact, "hub_settings", lambda: HubSettings("token", "user/dataset"))
    monkeypatch.setattr(huggingface_hub, "HfApi", lambda token: api)
    if local_files is not None:
        monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda repo, f, **kw: local_files[f])


def test_compact_day_merges_and_deletes_small_files(tmp_path, monkeypatch):
    local_files = {}
    for i in range(3):
        ts = pd.Timestamp("2026-10-28T10:00:00Z") + pd.Timedelta(minutes=15 * i)
        path = tmp_path / f"{i}.parquet"
        parse_station_status(STATUS_V2, ts).to_parquet(path)
        local_files[f"{FOLDER}/status_{ts:%Y%m%dT%H%M%SZ}.parquet"] = path

    api = FakeApi(list(local_files))
    fake_hub(monkeypatch, api, local_files)

    result = compact.compact_day(date(2026, 10, 28))

    assert result == compact.Compaction(f"{FOLDER}/compacted.parquet", 3 / 96)
    (operations,) = api.commits
    added = [op for op in operations if isinstance(op, huggingface_hub.CommitOperationAdd)]
    deleted = {op.path_in_repo for op in operations if isinstance(op, huggingface_hub.CommitOperationDelete)}
    assert deleted == set(local_files)
    merged = pd.read_parquet(io.BytesIO(added[0].path_or_fileobj))
    assert len(merged) == 9  # 3 stations x 3 collectes


def test_compact_day_skips_already_compacted(monkeypatch):
    api = FakeApi([f"{FOLDER}/compacted.parquet"])
    fake_hub(monkeypatch, api)
    assert compact.compact_day(date(2026, 10, 28)) is None
    assert api.commits == []


def test_compact_day_without_data_does_not_crash(monkeypatch):
    """Un jour sans données (dossier absent sur le Hub) ne doit pas faire planter la compaction."""
    from huggingface_hub.errors import RemoteEntryNotFoundError

    class EmptyApi(FakeApi):
        def list_repo_tree(self, repo_id, path_in_repo, repo_type):
            # Instance créée sans __init__ : le constructeur exige une vraie réponse HTTP.
            raise RemoteEntryNotFoundError.__new__(RemoteEntryNotFoundError)

    api = EmptyApi([])
    fake_hub(monkeypatch, api)
    assert compact.compact_day(date(2026, 10, 28)) == compact.Compaction(None, 0.0)
    assert api.commits == []


def test_daily_coverage_counts_distinct_snapshots():
    one_snapshot = parse_station_status(STATUS_V2, pd.Timestamp("2026-10-28T10:00:00Z"))
    four_snapshots = pd.concat(
        [
            parse_station_status(STATUS_V2, pd.Timestamp("2026-10-28T10:00:00Z") + pd.Timedelta(hours=h))
            for h in range(4)
        ]
    )
    assert compact.daily_coverage(one_snapshot) == 1 / 96
    assert compact.daily_coverage(four_snapshots) == 4 / 96  # cas réel observé en novembre 2026
    full_day = pd.DataFrame({"collected_at": pd.date_range("2026-10-28", periods=100, freq="15min")})
    assert compact.daily_coverage(full_day) == 1.0  # plafonnée à 100 %


def test_main_fails_only_when_coverage_is_critical(monkeypatch):
    """Une alerte par jour au plus : la compaction échoue seulement si la collecte est cassée."""
    results = {
        "complete": compact.Compaction("x/compacted.parquet", 1.0),
        "pannes_passageres": compact.Compaction("x/compacted.parquet", 90 / 96),  # cas réel, ~2-3 pannes
        "cassee": compact.Compaction("x/compacted.parquet", 40 / 96),
        "aucune_donnee": compact.Compaction(None, 0.0),
        "deja_compacte": None,
    }
    for name, expected in [
        ("complete", 0),
        ("pannes_passageres", 0),
        ("cassee", 1),
        ("aucune_donnee", 1),
        ("deja_compacte", 0),
    ]:
        monkeypatch.setattr(compact, "compact_day", lambda day, r=results[name]: r)
        assert compact.main(["--date", "2026-12-02"]) == expected, name


def test_min_coverage_zero_for_a_day_in_progress(monkeypatch):
    """Sur le staging, la compaction porte sur la journée en cours : quelques collectes seulement."""
    monkeypatch.setattr(compact, "compact_day", lambda day: compact.Compaction("x/compacted.parquet", 2 / 96))
    assert compact.main(["--date", "2026-12-03"]) == 1  # seuil par défaut (75 %) : échec
    assert compact.main(["--date", "2026-12-03", "--min-coverage", "0"]) == 0
