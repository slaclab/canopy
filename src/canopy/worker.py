"""Arq worker entrypoint - the ``canopy-worker`` process.

Same image as ``canopy-api``, different command::

    arq canopy.worker.WorkerSettings

Runs long operations (snapshot create/restore) off the request path. Each
persistent module contributes its task functions; ``on_startup`` builds the
process-wide resources a task needs - the EPICS connector - and stashes them in
the Arq context so every job reuses one connection set rather than rebuilding it.
"""

import logging

from arq import cron
from arq.connections import RedisSettings

from canopy.core.db import dispose_engine
from canopy.core.config import Settings, get_settings
from canopy.core.logging import configure_logging
from canopy.epics.config import get_epics_config
from canopy.epics.gateway import build_connector
from canopy.squirrel.prune import prune_snapshots
from canopy.squirrel.tasks import (
    deliver_outbox_task,
    create_snapshot_task,
    restore_snapshot_task,
)
from canopy.converter.tasks import warm_service, convert_batch
from canopy.squirrel.config import get_squirrel_config
from canopy.squirrel.pv_cache import PVCacheMonitor
from canopy.core.forwarding.client import forwardable_arms
from canopy.squirrel.restore_hooks import get_restore_hooks, publish_worker_status
from canopy.core.replication.config import get_prune_config
from canopy.squirrel.outbox.delivery import RUN_BUDGET_S

configure_logging()
logger = logging.getLogger(__name__)


async def ping(ctx: dict) -> str:
    """Liveness task — enqueue and poll it to confirm the worker is processing jobs."""
    return "pong"


async def on_startup(ctx: dict) -> None:
    """Build process-wide resources once when the worker starts.

    Also builds the restore hooks, so configuration warnings are logged at startup
    rather than at the first restore, and publishes which ones this process resolved,
    since restores run here and not in the API; ``GET /squirrel/v1/health/restore-hooks``
    reads it back. Builds the converter's batch service for the same reason: its
    color scheme is flattened, and a rejected file logged, at startup.

    Parameters
    ----------
    ctx : dict
        Arq's worker context; ``ctx["redis"]`` is its Redis connection.

    Returns
    -------
    None
    """
    connector = build_connector(get_epics_config())
    await connector.start()
    ctx["epics"] = connector
    get_restore_hooks()
    await publish_worker_status(ctx["redis"])
    warm_service()
    cache_cfg = get_squirrel_config().pv_cache
    if cache_cfg.enabled:
        # Every worker competes for the cache's leader lease; one monitors, the rest stand by.
        monitor = PVCacheMonitor(connector, ctx["redis"], cache_cfg)
        monitor.start()
        ctx["pv_cache_monitor"] = monitor
    logger.info(
        "canopy-worker startup complete: EPICS connector ready, PV cache %s",
        "enabled" if cache_cfg.enabled else "disabled",
    )


async def on_shutdown(ctx: dict) -> None:
    monitor = ctx.get("pv_cache_monitor")
    if monitor is not None:
        await monitor.stop()
    connector = ctx.get("epics")
    if connector is not None:
        await connector.close()
    await dispose_engine()
    logger.info("canopy-worker shutdown complete")


# Task functions registered with Arq. Each module appends its tasks here.
FUNCTIONS = [ping, convert_batch, create_snapshot_task, restore_snapshot_task, deliver_outbox_task]
# Tasks that write to the machine, registered only with CANOPY_MACHINE_ACCESS=write.
MACHINE_FUNCTIONS = [restore_snapshot_task]


def worker_functions(settings: Settings) -> list:
    """The task functions a worker registers: every one, less the machine writes without machine access.

    A capture only reads EPICS, so every worker registers it. A restore that reaches a
    queue whose worker has no machine access fails as an unknown task rather than run;
    the API refuses or forwards it before it is queued. That is also why each instance
    needs its own Redis (or database number).
    """
    if settings.machine_writes:
        return FUNCTIONS
    return [function for function in FUNCTIONS if function not in MACHINE_FUNCTIONS]


def worker_cron_jobs(role: str) -> list:
    """Scheduled tasks for an instance ``role``: pruning on a primary (an arm), outbox delivery on a head.

    ``unique`` makes one worker run each tick when several share the queue. The prune
    job itself does nothing unless ``CANOPY_PRUNE__ENABLED``; a mirror (a head) never
    registers it, since it holds the history its arms prune, and its own rows too. A
    head that forwards to arms delivers their queued snapshots every
    ``CANOPY_SQUIRREL__OUTBOX__INTERVAL_S`` seconds past each minute.
    """
    if role != "primary":
        if not forwardable_arms():
            return []
        interval = get_squirrel_config().outbox.interval_s
        # One run stops starting sends after RUN_BUDGET_S, so it ends within the timeout.
        return [
            cron(
                deliver_outbox_task,
                second=set(range(0, 60, interval)),
                unique=True,
                run_at_startup=True,
                timeout=RUN_BUDGET_S + 120,
                keep_result=600,
            )
        ]
    # A run may delete hundreds of full-machine snapshots, well past job_timeout; its
    # outcome is kept a day for anyone checking on it.
    return [
        cron(
            prune_snapshots,
            hour={get_prune_config().hour},
            minute={7},
            unique=True,
            run_at_startup=False,
            timeout=3600,
            keep_result=86400,
        )
    ]


class WorkerSettings:
    functions = worker_functions(get_settings())
    cron_jobs = worker_cron_jobs(get_settings().role)
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 10
    job_timeout = 600  # 10 min — large snapshot create/restore
    keep_result = 3600  # keep results 1h so clients can poll after completion
    max_tries = 3
