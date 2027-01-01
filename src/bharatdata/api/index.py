"""``GET /``: the public catalogue and readiness surface.

One cheap, always-available answer to "what is this service, what does it publish, is the data real, where are the
docs and the health check". It reads only the dataset registry: no database, no Redis, no snapshot file, so it
answers even when every dependency is down (``/health`` is the place that probes them).

The data mode is derived, never hard-coded, so it cannot go stale in the optimistic direction:

* ``SAMPLE``      at least one published dataset still has an unverified (``TODO_VERIFY``) data.gov.in resource id.
                  The fetcher refuses to run such a dataset, so what is served for it is illustrative sample data.
* ``UNVERIFIED``  every published dataset's id is marked ``VERIFIED`` in the registry. That alone does not prove
                  that real data was ingested (this endpoint does not look at stored data), so it is deliberately
                  not called "real": the per-response ``data_notice`` / ``snapshot.is_sample`` and ``/health`` say.

Links are prefixed with the ASGI ``root_path``, so behind the reverse proxy that serves the API under ``/api``
they are the URLs a visitor can actually open.
"""

from __future__ import annotations

from collections.abc import Sequence

from fastapi import APIRouter, Depends, Request

from bharatdata import __version__
from bharatdata.api import models
from bharatdata.api.deps import get_registry, published_entries
from bharatdata.registry import DatasetEntry

SERVICE_NAME = "bharatdata-api"

SAMPLE_MODE_NOTICE = (
    "SAMPLE: at least one published dataset has a data.gov.in resource id that is still TODO_VERIFY, so real data has "
    "not been ingested for it. What this service serves is illustrative SAMPLE data, not data published by the "
    "Government of India, and it must not be used or cited as such. Every dataset response repeats this in "
    "data_notice and snapshot.is_sample."
)
UNVERIFIED_MODE_NOTICE = (
    "UNVERIFIED: every published dataset's resource id is marked VERIFIED in the registry, but this endpoint does not "
    "inspect stored data, so it does not say the data is real. Read data_notice and snapshot.is_sample on each dataset "
    "response, and data.sample_data on /health."
)

router = APIRouter(tags=["meta"])


def data_mode_of(entries: Sequence[DatasetEntry]) -> models.DataMode:
    """SAMPLE unless every published dataset has a verified resource id (see the module docstring)."""
    if entries and all(entry.resource_id_status == "VERIFIED" for entry in entries):
        return "UNVERIFIED"
    return "SAMPLE"


def dataset_endpoints(slug: str, prefix: str = "") -> models.DatasetEndpoints:
    return models.DatasetEndpoints(
        detail=f"{prefix}/v1/datasets/{slug}",
        rows=f"{prefix}/v1/datasets/{slug}/rows",
        snapshots=f"{prefix}/v1/datasets/{slug}/snapshots",
        page=f"{prefix}/datasets/{slug}",
        csv=f"{prefix}/datasets/{slug}.csv",
    )


def service_index(entries: Sequence[DatasetEntry], prefix: str = "") -> models.ServiceIndex:
    """The ``GET /`` body for ``entries`` (the published datasets, in slug order)."""
    mode = data_mode_of(entries)
    return models.ServiceIndex(
        **models.platform_provenance(),
        service=SERVICE_NAME,
        version=__version__,
        data_mode=mode,
        data_notice=SAMPLE_MODE_NOTICE if mode == "SAMPLE" else UNVERIFIED_MODE_NOTICE,
        count=len(entries),
        datasets=[
            models.CatalogueEntry(
                slug=e.slug, title=e.title, sector=e.sector, ministry=e.ministry,
                resource_id_verified=e.resource_id_status == "VERIFIED", endpoints=dataset_endpoints(e.slug, prefix),
            )
            for e in entries
        ],
        links=models.ServiceLinks(
            docs=f"{prefix}/docs", openapi=f"{prefix}/openapi.json", health=f"{prefix}/health",
            datasets=f"{prefix}/v1/datasets",
        ),
    )


@router.get(
    "/", response_model=models.ServiceIndex, summary="Service index: the published datasets and the data mode",
)
def index(request: Request, registry=Depends(get_registry)) -> models.ServiceIndex:
    """What this service is, the datasets it publishes (with their endpoints), and whether the data is real.

    `data_mode` is `SAMPLE` while any published dataset's data.gov.in resource id is unverified: the data is then
    illustrative SAMPLE data, not data published by the Government of India. Needs no database: it reads only the
    dataset registry. `/health` reports the status of the dependencies.
    """
    return service_index(published_entries(registry), request.scope.get("root_path", ""))
