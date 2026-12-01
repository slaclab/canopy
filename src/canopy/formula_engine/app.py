import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from canopy.mole import gateway as mole_gateway
from canopy.vole import gateway as vole_gateway
from canopy.core.clock import SystemClock
from canopy.core.errors import register_canopy_error_handler
from canopy.vole.errors import IngestUnavailable
from canopy.core.modules import tag_module
from canopy.vole.adapter import VoleDataSource
from canopy.formula_engine import gateway
from canopy.formula_engine.config import warn_legacy_env, get_formula_engine_config
from canopy.formula_engine.runtime import mark_started
from canopy.formula_engine.api.v1.router import router as v1_router
from canopy.formula_engine.services.parser import Parser
from canopy.formula_engine.services.table_store import TablePort
from canopy.formula_engine.services.formula_service import FormulaService
from canopy.formula_engine.services.subscription_manager import SubscriptionManager

logger = logging.getLogger(__name__)


def _is_live_fed(name: str) -> bool:
    """True while Vole's ingest is subscribed to ``name`` (derived per call, never cached)."""
    try:
        return vole_gateway.get_ingest().is_subscribed(name)
    except IngestUnavailable:
        return False


async def _enum_choices(name: str) -> list[str] | None:
    """The enum strings of ``name`` from Vole's ingest; None without one."""
    try:
        return await vole_gateway.enum_choices(name)
    except IngestUnavailable:
        return None


@asynccontextmanager
async def formula_engine_lifespan():
    """Startup: build the parser, construct the service, bind to the gateway.

    Composed by the parent app's lifespan in ``canopy.main`` — mounted sub-apps
    don't run their own lifespan automatically behind ``app.mount()``.
    """
    warn_legacy_env()
    config = get_formula_engine_config()
    data_source = VoleDataSource(
        vole_gateway.get_service(),
        fetch_window=mole_gateway.fetch_window,
        fetch_binned=mole_gateway.fetch_binned,
        subscribe_live=vole_gateway.subscribe_live,
        clock=SystemClock(),
        is_live_fed=_is_live_fed,
        enum_choices=_enum_choices,
    )
    parser = Parser(max_expression_len=config.max_expression_len)
    service = FormulaService(data_source, parser, config)
    gateway.bind(service)

    table_port = TablePort(
        last_at_or_before=data_source.last_at_or_before,
        samples_since=data_source.samples_since,
        ring_slice=data_source.ring_slice,
        now_ns=SystemClock().now_ns,
        watermark=vole_gateway.watermark_ns,
        fetch_window_budgeted=mole_gateway.fetch_window_budgeted,
        fetch_last_before=mole_gateway.fetch_last_before,
        event_faithful=mole_gateway.event_faithful,
        pin=vole_gateway.pin,
        unpin=vole_gateway.unpin,
        ensure_capacity=vole_gateway.ensure_capacity,
    )
    sub_manager = SubscriptionManager(
        formula_service=service,
        on_change_fn=vole_gateway.on_change,
        subscribe_live_fn=vole_gateway.subscribe_live,
        subscribe_latest_fn=vole_gateway.subscribe_latest,
        min_interval_ms=config.min_interval_ms,
        max_subscriptions_per_client=config.max_subscriptions_per_client,
        input_wait_notify_s=config.input_wait_notify_s,
        table_port=table_port,
    )
    gateway.bind_subscription_manager(sub_manager)

    mark_started()
    logger.info(
        "Formula Engine started: eval_timeout=%dms, max_output_points=%d",
        config.eval_timeout_ms,
        config.max_output_points,
    )
    try:
        yield
    finally:
        await sub_manager.shutdown()
        gateway.bind_subscription_manager(None)
        gateway.bind(None)
        logger.info("Formula Engine shutdown complete")


app = FastAPI(
    title="Canopy / Formula Engine",
    description="Formula engine — expression evaluation over PV samples.",
)

register_canopy_error_handler(app)
tag_module(app, "formula-engine")
app.include_router(v1_router)
