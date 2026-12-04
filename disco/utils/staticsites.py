"""Static site files on every node of the Swarm.

With a Docker registry, the files of a static or generator site are packaged
as an image, and extracted from it on every node.

"""

import json
import logging
import shlex

import disco
from disco.config import BUSYBOX_VERSION
from disco.utils import docker
from disco.utils.filesystem import static_site_deployments_path

log = logging.getLogger(__name__)

BASE_IMAGE = f"busybox:{BUSYBOX_VERSION}"
IMAGE_NAME = "static-site"


def dockerfile(src: str, from_image: str | None = None) -> str:
    """Dockerfile of the image holding the files of a site, in /site."""
    from_arg = f"--from={from_image} " if from_image is not None else ""
    if not src.endswith("/"):
        src += "/"
    return f"FROM {BASE_IMAGE}\nCOPY {from_arg}{json.dumps([src, '/site/'])}\n"


def _path_on_host(host_home: str, project_name: str) -> str:
    return shlex.quote(f"/host{host_home}{static_site_deployments_path(project_name)}")


async def extract_on_all_nodes(
    image: str, host_home: str, project_name: str, deployment_number: int
) -> None:
    log.info("Extracting static site files of %s on all nodes", image)
    path = _path_on_host(host_home, project_name)
    await docker.run_on_all_nodes(
        name=f"disco-static-site-{project_name}-{deployment_number}",
        image=image,
        script=(
            f"set -e; mkdir -p {path}; cd {path}; "
            f"rm -rf {deployment_number} {deployment_number}.tmp; "
            f"cp -a /site {deployment_number}.tmp; "
            f"mv {deployment_number}.tmp {deployment_number}"
        ),
    )


async def remove_old_deployments_on_all_nodes(
    host_home: str, project_name: str, live_deployment_number: int
) -> None:
    """Remove the directories of the deployments before the live one."""
    log.info("Removing old static site deployments of %s on all nodes", project_name)
    path = _path_on_host(host_home, project_name)
    await docker.run_on_all_nodes(
        name=f"disco-static-site-cleanup-{project_name}",
        image=disco.daemon_image(),
        script=(
            f"cd {path} 2>/dev/null || exit 0; "
            "for entry in *; do "
            'case "$entry" in *[!0-9]*) continue;; esac; '
            f'if [ "$entry" -lt {live_deployment_number} ]; then rm -rf "$entry"; fi; '
            "done"
        ),
    )
