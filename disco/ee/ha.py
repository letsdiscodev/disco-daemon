"""High availability: what the rest of Disco calls when it runs on dqlite."""

import logging
import socket

from disco.ee import dqlite
from disco.ee.license import InvalidLicense, require_license
from disco.models.db import ReadSession
from disco.utils import docker, keyvalues
from disco.utils.nodes import name_unnamed_nodes
from disco.utils.randomname import generate_random_name

log = logging.getLogger(__name__)

FEATURE = "ha"
LICENSE_KEY = "LICENSE_KEY"


async def start_first_node(node_id: str) -> None:
    """Start the dqlite cluster on the node being installed."""
    node_name = await generate_random_name()
    await docker.set_node_label(node_id=node_id, key="disco-name", value=node_name)
    await docker.create_network(dqlite.DQLITE_OVERLAY_NETWORK)
    await docker.add_network_to_container(
        socket.gethostname(), dqlite.DQLITE_OVERLAY_NETWORK
    )
    print("Starting dqlite")
    await dqlite.bootstrap_first_node(node_name)


def daemon_network_args() -> list[str]:
    return ["--network", dqlite.DQLITE_OVERLAY_NETWORK]


async def cron_minute() -> None:
    nodes = await name_unnamed_nodes()
    async with ReadSession.begin() as dbsession:
        license_key = await keyvalues.get_value(dbsession, LICENSE_KEY)
    try:
        require_license(license_key, FEATURE)
    except InvalidLicense as e:
        # what runs keeps running, nodes that join get no dqlite member
        log.warning("Not starting dqlite on new nodes: %s", e)
    else:
        node_names = []
        for node in nodes:
            if node.state == "ready" and node.availability == "active":
                node_names.append(node.labels["disco-name"])
        await dqlite.create_missing_dqlite_services(node_names)
    await dqlite.ensure_dqlite_roles()


async def remove_node(node_name: str) -> None:
    await dqlite.remove_cluster_member(node_name)


async def remove_node_service(node_name: str) -> None:
    await dqlite.remove_dqlite_service(node_name)
