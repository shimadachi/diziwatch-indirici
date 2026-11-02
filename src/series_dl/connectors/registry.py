from __future__ import annotations

from series_dl.connectors.base import SeriesConnector
from series_dl.connectors.diziwatch import DiziwatchConnector
from series_dl.connectors.ytdlp_connector import YtDlpConnector
from series_dl.models import Settings

CONNECTORS: dict[str, type[SeriesConnector]] = {
    DiziwatchConnector.name: DiziwatchConnector,
    YtDlpConnector.name: YtDlpConnector,
}


def register_connector(cls: type[SeriesConnector]) -> type[SeriesConnector]:
    CONNECTORS[cls.name] = cls
    return cls


def get_connector(name: str, settings: Settings | None = None) -> SeriesConnector:
    try:
        cls = CONNECTORS[name]
    except KeyError as exc:
        available = ", ".join(sorted(CONNECTORS)) or "none"
        raise ValueError(f"Unknown connector '{name}'. Available: {available}") from exc
    return cls(settings)
