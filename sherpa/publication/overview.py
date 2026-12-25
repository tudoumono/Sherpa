"""登録フォルダの概要に、公開状態と取り込み先を表示する。"""
import logging

from sherpa.ingest import world_neo4j

from . import binding, models, state


def _graph_mismatch(world, slot):
    from neo4j import GraphDatabase, Query

    class Probe:
        def run(self, query, **params):
            return session.run(Query(query, timeout=3), **params)

    env = world_neo4j._env()
    try:
        with binding.bind(world, slot), GraphDatabase.driver(
                env["uri"], auth=(env["user"], env["pw"]), connection_timeout=2,
                connection_acquisition_timeout=3, max_transaction_retry_time=0) as driver:
            with driver.session() as session:
                world_neo4j.check_schema_era(Probe(), world)
    except world_neo4j.GraphSchemaEraError:
        return True
    except Exception as exc:
        logging.getLogger(__name__).warning("Graph overview: %s", type(exc).__name__)
        return None
    return False


def summary(world):
    data = state.read(world)
    if not data:
        saved = models.existing(world, preview=True)
        target = {"provider": saved.get("provider"), "model": saved.get("model"),
                  "endpoint": models.display_endpoint(saved)} if saved else None
        return dict(world=world, mode="important", busy=False, live=None, embedding=target)
    slot = data["live"]
    live = {key: slot.get(key) for key in ("slot", "id", "status")}
    live["endpoint"] = models.display_endpoint(slot["settings"])
    live.update({k: slot["settings"].get(k) for k in ("provider", "model", "dimensions")})
    if not data["busy"] and slot["status"] == "ready":
        if slot.get("graph_pending"):
            live["graph_pending"] = True
        live["graph_format_mismatch"] = _graph_mismatch(world, slot)
    return dict(world=world, mode=data["mode"], busy=data["busy"], live=live)
