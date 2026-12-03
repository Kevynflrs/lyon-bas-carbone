"""Compaction quotidienne : fusionne les ~96 petits fichiers d'une journée en un seul.

Pourquoi : collecter toutes les 15 min produit ~35 000 fichiers par an. Hugging Face
recommande de rester bien en dessous de 100 000 fichiers par dépôt, et les moteurs
analytiques (DuckDB) lisent beaucoup plus vite peu de gros fichiers que beaucoup de
petits (« small files problem »).

La compaction est idempotente : relancée sur un jour déjà compacté, elle fusionne
le fichier compacté avec d'éventuels retardataires et dédoublonne.

Elle mesure aussi la couverture de la journée : la part des 96 collectes attendues
réellement présentes. Une couverture faible signale des trous dans l'historique. Sous
CRITICAL_COVERAGE (ou sans aucune donnée), la commande échoue : c'est la seule alerte
quotidienne quand la collecte est vraiment cassée, les pannes passagères de la source
étant sautées sans faire échouer les collectes.

Usage :
    python -m pipeline.ingest.compact                 # compacte la veille (UTC)
    python -m pipeline.ingest.compact --date 2026-11-02
    python -m pipeline.ingest.compact --date 2026-12-03 --min-coverage 0   # journée en cours (staging)
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from pipeline.config import hub_settings
from pipeline.ingest.velov import STATUS_PREFIX
from pipeline.storage import to_parquet_bytes

log = logging.getLogger("compact")

COMPACTED_NAME = "compacted.parquet"

# Une collecte toutes les 15 minutes : 96 instantanés attendus par jour.
EXPECTED_SNAPSHOTS_PER_DAY = 96
# En dessous, la journée est signalée comme incomplète (trous dans l'historique).
MIN_COVERAGE = 0.9
# En dessous, la collecte est considérée comme cassée : la compaction échoue (un mail par jour).
CRITICAL_COVERAGE = 0.75


@dataclass(frozen=True)
class Compaction:
    target: str | None  # None : aucune donnée pour ce jour
    coverage: float


def merge_parts(parts: list[pd.DataFrame]) -> pd.DataFrame:
    """Concatène, dédoublonne (station, instant de collecte) et trie."""
    if not parts:
        raise ValueError("Aucun fichier à fusionner")
    merged = pd.concat(parts, ignore_index=True)
    merged = merged.drop_duplicates(subset=["station_id", "collected_at"], keep="last")
    return merged.sort_values(["collected_at", "station_id"]).reset_index(drop=True)


def daily_coverage(merged: pd.DataFrame) -> float:
    """Part des 96 collectes attendues effectivement présentes dans la journée (0 à 1)."""
    return min(1.0, merged["collected_at"].nunique() / EXPECTED_SNAPSHOTS_PER_DAY)


def compact_day(day: date, prefix: str = STATUS_PREFIX) -> Compaction | None:
    """Compacte un jour. None si déjà compacté ; Compaction(None, 0.0) s'il n'y a aucune donnée."""
    from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi, hf_hub_download
    from huggingface_hub.errors import EntryNotFoundError

    hub = hub_settings()
    if not hub.enabled:
        raise SystemExit("HF_TOKEN et HF_DATASET_REPO sont requis pour la compaction")
    api = HfApi(token=hub.token)
    folder = f"{prefix}/date={day:%Y-%m-%d}"

    try:
        files = [
            entry.path
            for entry in api.list_repo_tree(hub.repo_id, path_in_repo=folder, repo_type="dataset")
            if entry.path.endswith(".parquet")
        ]
    except EntryNotFoundError:
        log.warning("Aucune donnée pour %s", day)
        return Compaction(None, 0.0)

    small_files = [f for f in files if not f.endswith(COMPACTED_NAME)]
    if not small_files:
        log.info("%s déjà compacté (%s fichier)", day, len(files))
        return None

    parts = [
        pd.read_parquet(hf_hub_download(hub.repo_id, f, repo_type="dataset", token=hub.token)) for f in files
    ]
    merged = merge_parts(parts)
    target = f"{folder}/{COMPACTED_NAME}"
    coverage = daily_coverage(merged)
    if coverage < MIN_COVERAGE:
        log.warning(
            "Qualité : %s collectes sur %s attendues pour %s (couverture %.0f %%)",
            merged["collected_at"].nunique(),
            EXPECTED_SNAPSHOTS_PER_DAY,
            day,
            coverage * 100,
        )

    operations = [CommitOperationAdd(path_in_repo=target, path_or_fileobj=to_parquet_bytes(merged))]
    operations += [CommitOperationDelete(path_in_repo=f) for f in small_files]
    api.create_commit(
        hub.repo_id,
        operations=operations,
        commit_message=f"compaction {folder} ({len(small_files)} fichiers -> 1, couverture {coverage:.0%})",
        repo_type="dataset",
    )
    log.info(
        "%s : %s fichiers -> %s (%s lignes, couverture %.0f %%)",
        day,
        len(files),
        target,
        len(merged),
        coverage * 100,
    )
    return Compaction(target, coverage)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="AAAA-MM-JJ (défaut : veille UTC)"
    )
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=CRITICAL_COVERAGE,
        help=f"couverture sous laquelle la commande échoue, de 0 à 1 (défaut : {CRITICAL_COVERAGE}) ; "
        "0 pour une journée en cours, comme sur le staging",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    day = args.date or (pd.Timestamp.now(tz="UTC").date() - timedelta(days=1))
    result = compact_day(day)
    if result is not None and result.coverage < args.min_coverage:
        log.error(
            "Couverture de %.0f %% pour %s (seuil %.0f %%) : la collecte est probablement cassée",
            result.coverage * 100,
            day,
            args.min_coverage * 100,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
