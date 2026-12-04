import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from disco import config
from disco.endpoints import (
    apikeyinvites,
    apikeys,
    cgi,
    corsorigins,
    deployments,
    envvariables,
    events,
    githubapps,
    logs,
    meta,
    nodes,
    projectdomains,
    projectkeyvalues,
    projects,
    registries,
    run,
    scale,
    syslog,
    tunnels,
    volumes,
)
from disco.middleware import load_cors, middleware
from disco.models.db import build_engines, wait_for_database
from disco.utils.deployments import (
    cleanup_deployments_on_disco_boot,
    enqueue_deployments_on_disco_boot,
)
from disco.utils.logs import log_listener
from disco.utils.pendingfiles import clean_up_pending_files_on_disco_boot
from disco.utils.syslog import reconcile_syslog_services_on_disco_boot
from disco.utils.worker import worker

logging.basicConfig(level=logging.INFO)

log = logging.getLogger(__name__)

log.info("Initializing Disco daemon")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await build_engines()
    if config.is_ha():
        await wait_for_database()
    loop = asyncio.get_running_loop()
    worker.set_loop(loop)
    worker_task = loop.create_task(worker.work())
    await load_cors()
    await cleanup_deployments_on_disco_boot()
    await clean_up_pending_files_on_disco_boot()
    await enqueue_deployments_on_disco_boot()
    reconcile_task = loop.create_task(reconcile_syslog_services_on_disco_boot())
    await log_listener.start()
    yield
    reconcile_task.cancel()
    worker.stop()
    await worker_task
    await log_listener.stop()


app = FastAPI(lifespan=lifespan, middleware=middleware)

app.include_router(apikeyinvites.router)
app.include_router(apikeys.router)
app.include_router(cgi.router)
app.include_router(corsorigins.router)
app.include_router(deployments.router)
app.include_router(envvariables.router)
app.include_router(events.router)
app.include_router(githubapps.router)
app.include_router(logs.router)
app.include_router(meta.router)
app.include_router(nodes.router)
app.include_router(projectdomains.router)
app.include_router(projectkeyvalues.router)
app.include_router(projects.router)
app.include_router(registries.router)
app.include_router(run.router)
app.include_router(scale.router)
app.include_router(syslog.router)
app.include_router(tunnels.router)
app.include_router(volumes.router)

try:
    from disco.ee import endpoints as ee_endpoints
except ImportError:
    # the enterprise folder is not part of this build
    pass
else:
    app.include_router(ee_endpoints.router)


@app.get("/")
def root_get():
    return {"disco": True}


log.info("Ready to disco")
