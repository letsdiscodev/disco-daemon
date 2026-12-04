from __future__ import annotations

import asyncio
import logging
import os
import random
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import Awaitable, Callable, Mapping, Sequence

from disco.models import (
    Deployment,
    DeploymentEnvironmentVariable,
    Project,
    ProjectDomain,
)
from disco.models.db import ReadSession, Session
from disco.utils import (
    caddy,
    commandoutputs,
    docker,
    github,
    keyvalues,
    pendingfiles,
    staticsites,
)
from disco.utils.deployments import (
    DEPLOYMENT_STATUS,
    get_deployment_by_id,
    get_deployment_in_progress,
    get_deployments_with_status,
    get_live_deployment,
    get_superseding_deployment,
    set_deployment_commit_hash,
    set_deployment_disco_file,
    set_deployment_status,
    set_deployment_task_id,
)
from disco.utils.discofile import DiscoFile, ServiceType, get_disco_file_from_str
from disco.utils.encryption import decrypt
from disco.utils.filesystem import (
    copy_static_site_src_to_deployment_folder,
    create_static_site_deployment_directory,
    project_folder_exists,
    read_disco_file,
    remove_old_static_site_deployments,
    static_site_deployment_path,
    static_site_src_public_path,
)
from disco.utils.projects import (
    get_project_by_id,
    volume_name_for_project,
)
from disco.utils.worker import worker

log = logging.getLogger(__name__)


class DiscoBuildException(Exception):
    pass


@dataclass
class DeploymentInfo:
    id: str
    number: int
    status: str
    commit_hash: str | None
    deployment_type: str
    disco_file: DiscoFile | None
    project_id: str
    project_name: str
    github_repo_full_name: str | None
    branch: str | None
    registry: str | None
    host_home: str
    disco_host: str
    env_variables: list[tuple[str, str]]
    scale: Mapping[str, int]

    @staticmethod
    async def from_deployment(
        deployment: Deployment,
        host_home: str,
        disco_host: str,
        scale: Mapping[str, int],
    ) -> DeploymentInfo:
        env_variables: Sequence[
            DeploymentEnvironmentVariable
        ] = await deployment.awaitable_attrs.env_variables
        return DeploymentInfo(
            id=deployment.id,
            number=deployment.number,
            status=deployment.status,
            commit_hash=deployment.commit_hash,
            deployment_type=deployment.deployment_type,
            project_id=deployment.project_id,
            project_name=deployment.project_name,
            github_repo_full_name=deployment.github_repo_full_name,
            branch=deployment.branch,
            registry=deployment.docker_registry,
            host_home=host_home,
            disco_host=disco_host,
            disco_file=get_disco_file_from_str(deployment.disco_file)
            if deployment.disco_file is not None
            else None,
            env_variables=[
                (env_var.name, decrypt(env_var.value)) for env_var in env_variables
            ],
            scale=scale,
        )


async def enqueue_next_deployment(project_id: str) -> None:
    """Have the worker run the next deployment of the project, if any.

    It is safe to call it more often than needed.

    """
    log.info("Enqueueing next deployment of project %s", project_id)
    task_id = uuid.uuid4().hex

    async def task() -> None:
        await process_next_deployment(project_id, task_id)

    await worker.enqueue(task, task_id=task_id)


async def process_next_deployment(project_id: str, task_id: str) -> None:
    deployment_id = await start_next_deployment(project_id, task_id)
    if deployment_id is None:
        return
    try:
        await process_deployment(deployment_id)
    finally:
        await enqueue_next_deployment(project_id)


async def start_next_deployment(project_id: str, task_id: str) -> str | None:
    """Mark the next deployment of the project as PREPARING and return its id.

    Returns None when a deployment is already in progress or when nothing is queued.

    The next one is the oldest queued deployment that is not superseded
    by a newer queued one.

    Superseded deployments are skipped on the way.

    """
    async with Session.begin() as dbsession:
        project = await get_project_by_id(dbsession, project_id)
        if project is None:
            log.warning(
                "Project %s not found, not processing next deployment", project_id
            )
            return None
        queued_deployments = await get_deployments_with_status(
            dbsession, project, "QUEUED"
        )
        if len(queued_deployments) == 0:
            log.info(
                "No more queued deployments for project %s, done for now.",
                project.log(),
            )
            return None
        deployment_in_progress = await get_deployment_in_progress(dbsession, project)
        if deployment_in_progress is not None:
            log.info(
                "Deployment %s in progress, not starting another one for project %s",
                deployment_in_progress.log(),
                project.log(),
            )
            return None
        for deployment in queued_deployments:
            superseding = await get_superseding_deployment(dbsession, deployment)
            if superseding is None:
                await set_deployment_status(deployment, "PREPARING")
                set_deployment_task_id(deployment, task_id)
                return deployment.id
            output_source = commandoutputs.deployment_source(deployment.id)
            await commandoutputs.store_output(
                output_source,
                f"Deployment {superseding.number} is latest, "
                f"skipping deployment {deployment.number}.\n",
            )
            await set_deployment_status(deployment, "SKIPPED")
            if deployment.deployment_type == "FILES":
                await pendingfiles.remove(project.name, deployment.number)
            await commandoutputs.terminate(output_source)
        # the newest queued deployment is never superseded
        raise AssertionError("No deployment to start")


async def process_deployment(deployment_id: str) -> None:
    async def log_output(output: str) -> None:
        await commandoutputs.store_output(
            commandoutputs.deployment_source(deployment_id), output
        )

    async def log_output_terminate():
        await commandoutputs.terminate(commandoutputs.deployment_source(deployment_id))

    async def set_current_deployment_status(status: DEPLOYMENT_STATUS) -> None:
        async with Session.begin() as dbsession:
            deployment = await get_deployment_by_id(dbsession, deployment_id)
            assert deployment is not None
            await set_deployment_status(deployment, status)

    prev_deployment_id: str | None = None
    prev_deployment_number: int | None = None
    scale: Mapping[str, int] = defaultdict(lambda: 1)
    rollback_needed = False
    try:
        await log_output("Starting deployment\n")
        async with Session.begin() as dbsession:
            log.info("Getting data from database for deployment %s", deployment_id)
            deployment = await get_deployment_by_id(dbsession, deployment_id)
            assert deployment is not None
            assert deployment.status == "PREPARING"
            project: Project = await deployment.awaitable_attrs.project
            assert project is not None
            project_name = project.name
            prev_deployment = await get_live_deployment(dbsession, project)
            if prev_deployment is not None:
                prev_deployment_id = prev_deployment.id
                prev_deployment_number = prev_deployment.number
            if (
                deployment.deployment_type == "ENV_VAR"
                and prev_deployment is not None
                and prev_deployment.commit_hash is not None
            ):
                set_deployment_commit_hash(deployment, prev_deployment.commit_hash)
        if prev_deployment_number is not None:
            scale = defaultdict(
                lambda: 1,
                [
                    (service.name, service.replicas)
                    for service in await docker.list_services_for_deployment(
                        project_name=project_name,
                        deployment_number=prev_deployment_number,
                    )
                ],
            )
        rollback_needed = True
        await prepare_deployment(
            new_deployment_id=deployment_id,
            prev_deployment_id=prev_deployment_id,
            scale=scale,
            log_output=log_output,
        )
        await set_current_deployment_status("REPLACING")
        await run_hook_deploy_start_before(
            new_deployment_id=deployment_id,
            prev_deployment_id=prev_deployment_id,
            scale=scale,
            log_output=log_output,
        )
        await replace_deployment(
            new_deployment_id=deployment_id,
            prev_deployment_id=prev_deployment_id,
            recovery=False,
            scale=scale,
            log_output=log_output,
        )
        await run_hook_deploy_start_after(
            new_deployment_id=deployment_id,
            prev_deployment_id=prev_deployment_id,
            scale=scale,
            log_output=log_output,
        )
        await log_output(f"Deployment complete {random.choice(['🪩', '🕺', '💃'])}\n")
        await set_current_deployment_status("COMPLETE")
    except asyncio.CancelledError:
        await log_output("Cancelling\n")
        await set_current_deployment_status("CANCELLING")
        if rollback_needed:
            await replace_deployment(
                new_deployment_id=prev_deployment_id,
                prev_deployment_id=deployment_id,
                recovery=True,
                scale=scale,
                log_output=log_output,
            )
        await log_output("Cancelled\n")
        await set_current_deployment_status("CANCELLED")
    except Exception as ex:
        await set_current_deployment_status("FAILED")
        if isinstance(ex, DiscoBuildException):
            await log_output(f"{str(ex)}\n")
        else:
            log.exception("Exception while deploying")
        await log_output("Deployment failed\n")
        if rollback_needed:
            await log_output("Restoring previous deployment\n")
            await replace_deployment(
                new_deployment_id=prev_deployment_id,
                prev_deployment_id=deployment_id,
                recovery=True,
                scale=scale,
                log_output=log_output,
            )
    finally:
        log.info("Finished processing build %s", deployment_id)
        await log_output_terminate()

    async with ReadSession.begin() as dbsession:
        deployment = await get_deployment_by_id(dbsession, deployment_id)
        assert deployment is not None
        project_name = deployment.project_name
        if deployment.status == "COMPLETE":
            if prev_deployment_number is not None:
                await pendingfiles.remove(project_name, prev_deployment_number)
            try:
                if deployment.docker_registry is not None:
                    await staticsites.remove_old_deployments_on_all_nodes(
                        host_home=await keyvalues.get_value_str(dbsession, "HOST_HOME"),
                        project_name=project_name,
                        live_deployment_number=deployment.number,
                    )
                else:
                    await remove_old_static_site_deployments(
                        project_name, deployment.number
                    )
            except Exception:
                log.exception("Failed to remove old static site deployments")
        else:
            if prev_deployment_number is not None:
                try:
                    await pendingfiles.set_current(project_name, prev_deployment_number)
                except pendingfiles.PendingFilesNotFound:
                    pass
            if deployment.deployment_type == "FILES":
                await pendingfiles.remove(project_name, deployment.number)


async def prepare_deployment(
    new_deployment_id: str | None,
    prev_deployment_id: str | None,
    scale: Mapping[str, int],
    log_output: Callable[[str], Awaitable[None]],
):
    log.info("Preparing deployment %s", new_deployment_id)
    new_deployment_info, prev_deployment_info = await get_deployment_info(
        new_deployment_id=new_deployment_id,
        prev_deployment_id=prev_deployment_id,
        scale=scale,
    )
    assert new_deployment_info is not None
    live_deployment_number = (
        prev_deployment_info.number if prev_deployment_info is not None else None
    )
    if new_deployment_info.deployment_type == "GITHUB":
        await checkout_commit(new_deployment_info, live_deployment_number, log_output)
    elif new_deployment_info.deployment_type == "FILES":
        await set_pending_files_as_current(
            new_deployment_info, live_deployment_number, log_output
        )
    elif new_deployment_info.deployment_type == "ENV_VAR":
        if new_deployment_info.commit_hash is not None:
            if new_deployment_info.github_repo_full_name is None:
                raise DiscoBuildException(
                    f"Can't check out commit {new_deployment_info.commit_hash}: "
                    "the project has no GitHub repository anymore"
                )
            await checkout_commit(
                new_deployment_info, live_deployment_number, log_output
            )
        elif not await project_folder_exists(new_deployment_info.project_name):
            raise DiscoBuildException(
                "Nothing to build: no files were deployed for this project"
            )
    else:
        raise NotImplementedError(
            f"Deployment type {new_deployment_info.deployment_type}"
        )
    if new_deployment_info.disco_file is None:
        new_deployment_info.disco_file = await read_disco_file_for_deployment(
            new_deployment_info, log_output
        )
    assert new_deployment_info.disco_file is not None
    images = await build_images(
        new_deployment_info=new_deployment_info,
        log_output=log_output,
    )
    if new_deployment_info.registry is not None:
        await push_images(images, log_output)
    if "web" in new_deployment_info.disco_file.services:
        if new_deployment_info.disco_file.services["web"].type == ServiceType.static:
            await prepare_static_site(new_deployment_info, log_output)
        elif (
            new_deployment_info.disco_file.services["web"].type == ServiceType.generator
        ):
            await prepare_generator_site(new_deployment_info, log_output)


async def run_hook_deploy_start_before(
    new_deployment_id: str | None,
    prev_deployment_id: str | None,
    scale: Mapping[str, int],
    log_output: Callable[[str], Awaitable[None]],
):
    new_deployment_info, _ = await get_deployment_info(
        new_deployment_id=new_deployment_id,
        prev_deployment_id=prev_deployment_id,
        scale=scale,
    )
    assert new_deployment_info is not None
    assert new_deployment_info.disco_file is not None
    if (
        "hook:deploy:start:before" in new_deployment_info.disco_file.services
        and new_deployment_info.disco_file.services["hook:deploy:start:before"].type
        == ServiceType.command
    ):
        await log_output("Runnning hook:deploy:start:before command\n")
        service_name = "hook:deploy:start:before"
        service = new_deployment_info.disco_file.services[service_name]
        image = docker.get_image_name_for_service(
            disco_file=new_deployment_info.disco_file,
            service_name=service_name,
            registry=new_deployment_info.registry,
            project_name=new_deployment_info.project_name,
            deployment_number=new_deployment_info.number,
        )
        env_variables = new_deployment_info.env_variables + [
            ("DISCO_PROJECT_NAME", new_deployment_info.project_name),
            ("DISCO_SERVICE_NAME", service_name),
            ("DISCO_HOST", new_deployment_info.disco_host),
            ("DISCO_DEPLOYMENT_NUMBER", str(new_deployment_info.number)),
        ]
        if new_deployment_info.commit_hash is not None:
            env_variables += [
                ("DISCO_COMMIT", new_deployment_info.commit_hash),
            ]
        volumes = [
            (
                "volume",
                volume_name_for_project(v.name, new_deployment_info.project_id),
                v.destination_path,
            )
            for v in new_deployment_info.disco_file.services[service_name].volumes
        ]
        await docker.run(
            image=image,
            project_name=new_deployment_info.project_name,
            name=f"{new_deployment_info.project_name}-hook-deploy-start-before.{new_deployment_info.number}",
            env_variables=env_variables,
            volumes=volumes,
            networks=["disco-main"],
            command=service.command,
            timeout=service.timeout,
            stdout=log_output,
            stderr=log_output,
        )


async def run_hook_deploy_start_after(
    new_deployment_id: str | None,
    prev_deployment_id: str | None,
    scale: Mapping[str, int],
    log_output: Callable[[str], Awaitable[None]],
):
    new_deployment_info, _ = await get_deployment_info(
        new_deployment_id=new_deployment_id,
        prev_deployment_id=prev_deployment_id,
        scale=scale,
    )
    assert new_deployment_info is not None
    assert new_deployment_info.disco_file is not None
    if (
        "hook:deploy:start:after" in new_deployment_info.disco_file.services
        and new_deployment_info.disco_file.services["hook:deploy:start:after"].type
        == ServiceType.command
    ):
        await log_output("Runnning hook:deploy:start:after command\n")
        service_name = "hook:deploy:start:after"
        service = new_deployment_info.disco_file.services[service_name]
        image = docker.get_image_name_for_service(
            disco_file=new_deployment_info.disco_file,
            service_name=service_name,
            registry=new_deployment_info.registry,
            project_name=new_deployment_info.project_name,
            deployment_number=new_deployment_info.number,
        )
        env_variables = new_deployment_info.env_variables + [
            ("DISCO_PROJECT_NAME", new_deployment_info.project_name),
            ("DISCO_SERVICE_NAME", service_name),
            ("DISCO_HOST", new_deployment_info.disco_host),
            ("DISCO_DEPLOYMENT_NUMBER", str(new_deployment_info.number)),
        ]
        if new_deployment_info.commit_hash is not None:
            env_variables += [
                ("DISCO_COMMIT", new_deployment_info.commit_hash),
            ]
        volumes = [
            (
                "volume",
                volume_name_for_project(v.name, new_deployment_info.project_id),
                v.destination_path,
            )
            for v in new_deployment_info.disco_file.services[service_name].volumes
        ]
        await docker.run(
            image=image,
            project_name=new_deployment_info.project_name,
            name=f"{new_deployment_info.project_name}-hook-deploy-start-after.{new_deployment_info.number}",
            env_variables=env_variables,
            volumes=volumes,
            networks=["disco-main"],
            command=service.command,
            timeout=service.timeout,
            stdout=log_output,
            stderr=log_output,
        )


async def replace_deployment(
    new_deployment_id: str | None,
    prev_deployment_id: str | None,
    recovery: bool,
    scale: Mapping[str, int],
    log_output: Callable[[str], Awaitable[None]],
):
    log.info(
        "Starting replacement process of deployment %s with %s (recovery: %s)",
        prev_deployment_id,
        new_deployment_id,
        str(recovery),
    )
    new_deployment_info, prev_deployment_info = await get_deployment_info(
        new_deployment_id=new_deployment_id,
        prev_deployment_id=prev_deployment_id,
        scale=scale,
    )
    if prev_deployment_info is not None:
        worker.pause_project_crons(prev_deployment_info.project_name)
    if new_deployment_info is not None:
        assert new_deployment_info.disco_file is not None
        await create_network(new_deployment_info, recovery)
        await stop_conflicting_port_services(
            new_deployment_info, prev_deployment_info, recovery, log_output
        )
        await start_services(
            new_deployment_info=new_deployment_info,
            recovery=recovery,
            scale=scale,
            log_output=log_output,
        )
        if "web" in new_deployment_info.disco_file.services:
            async with ReadSession.begin() as dbsession:
                project = await get_project_by_id(
                    dbsession, new_deployment_info.project_id
                )
                assert project is not None
                domains: Sequence[ProjectDomain] = await project.awaitable_attrs.domains
                has_domains = len(domains) > 0
            if has_domains:
                await serve_new_deployment(new_deployment_info, recovery, log_output)
        await worker.reload_and_resume_project_crons(
            prev_project_name=prev_deployment_info.project_name
            if prev_deployment_info is not None
            else None,
            project_name=new_deployment_info.project_name,
            deployment_number=new_deployment_info.number,
        )
    await stop_prev_services(
        new_deployment_info, prev_deployment_info, recovery, log_output
    )


async def get_deployment_info(
    new_deployment_id: str | None,
    prev_deployment_id: str | None,
    scale=Mapping[str, int],
) -> tuple[DeploymentInfo | None, DeploymentInfo | None]:
    async with ReadSession.begin() as dbsession:
        disco_host = await keyvalues.get_value(dbsession, "DISCO_HOST")
        host_home = await keyvalues.get_value(dbsession, "HOST_HOME")
        assert disco_host is not None
        assert host_home is not None
        if new_deployment_id is not None:
            new_deployment = await get_deployment_by_id(dbsession, new_deployment_id)
            if new_deployment is not None:
                new_deployment_info = await DeploymentInfo.from_deployment(
                    deployment=new_deployment,
                    host_home=host_home,
                    disco_host=disco_host,
                    scale=scale,
                )
        else:
            new_deployment_info = None
        if prev_deployment_id is not None:
            prev_deployment = await get_deployment_by_id(dbsession, prev_deployment_id)
            assert prev_deployment is not None
            prev_deployment_info = await DeploymentInfo.from_deployment(
                prev_deployment,
                host_home=host_home,
                disco_host=disco_host,
                scale=scale,
            )
        else:
            prev_deployment_info = None
    return new_deployment_info, prev_deployment_info


async def checkout_commit(
    new_deployment_info: DeploymentInfo,
    live_deployment_number: int | None,
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    assert new_deployment_info.commit_hash is not None
    assert new_deployment_info.github_repo_full_name is not None
    if await project_folder_exists(
        new_deployment_info.project_name
    ) and not await github.is_repo(new_deployment_info.project_name):
        await log_output("Replacing the deployed files (not a git repo)\n")
        await pendingfiles.set_current_as_pending(
            new_deployment_info.project_name, live_deployment_number
        )
    if not await project_folder_exists(new_deployment_info.project_name):
        await log_output(
            f"Cloning github.com/{new_deployment_info.github_repo_full_name}\n"
        )
        try:
            await github.clone(
                project_name=new_deployment_info.project_name,
                repo_full_name=new_deployment_info.github_repo_full_name,
            )
        except github.GithubException:
            await log_output(
                "Failed to clone repository. Is the repository accessible?\n"
            )
            raise
    else:
        await log_output(
            f"Fetching from github.com/{new_deployment_info.github_repo_full_name}\n"
        )
        try:
            await github.fetch(
                project_name=new_deployment_info.project_name,
                repo_full_name=new_deployment_info.github_repo_full_name,
            )
        except github.GithubException:
            await log_output(
                "Failed to fetch repository. Is the repository accessible?\n"
            )
            raise
    if new_deployment_info.commit_hash == "_DEPLOY_LATEST_":
        await github.checkout_latest(
            project_name=new_deployment_info.project_name,
            branch=new_deployment_info.branch,
        )
    else:
        await github.checkout_commit(
            new_deployment_info.project_name,
            new_deployment_info.commit_hash,
        )
    commit_hash = await github.get_head_commit_hash(new_deployment_info.project_name)
    await log_output(f"Checked out commit {commit_hash}\n")
    if new_deployment_info.commit_hash != commit_hash:
        new_deployment_info.commit_hash = commit_hash
        async with Session.begin() as dbsession:
            deployment = await get_deployment_by_id(dbsession, new_deployment_info.id)
            assert deployment is not None
            set_deployment_commit_hash(deployment, commit_hash)


async def set_pending_files_as_current(
    new_deployment_info: DeploymentInfo,
    live_deployment_number: int | None,
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    """The pending files of a FILES deployment become the project directory."""
    project_name = new_deployment_info.project_name
    number = new_deployment_info.number
    await pendingfiles.set_current_as_pending(project_name, live_deployment_number)
    try:
        await pendingfiles.set_current(project_name, number)
    except pendingfiles.PendingFilesNotFound:
        raise DiscoBuildException("Couldn't find pending files")
    await log_output(f"Using the files received for deployment {number}\n")


async def read_disco_file_for_deployment(
    new_deployment_info: DeploymentInfo,
    log_output: Callable[[str], Awaitable[None]],
) -> DiscoFile | None:
    disco_json_path = dict(new_deployment_info.env_variables).get(
        "DISCO_JSON_PATH", "disco.json"
    )
    disco_file_str = await read_disco_file(
        project_name=new_deployment_info.project_name, disco_json_path=disco_json_path
    )
    if disco_file_str is None:
        if disco_json_path == "disco.json":
            exception_msg = "disco.json not found"
        else:
            exception_msg = f"disco.json ({disco_json_path}) not found"
        raise DiscoBuildException(exception_msg)
    async with Session.begin() as dbsession:
        deployment = await get_deployment_by_id(dbsession, new_deployment_info.id)
        assert deployment is not None
        set_deployment_disco_file(deployment, disco_file_str)
    return get_disco_file_from_str(disco_file_str)


async def build_images(
    new_deployment_info: DeploymentInfo,
    log_output: Callable[[str], Awaitable[None]],
) -> list[str]:
    assert new_deployment_info.disco_file is not None
    images = []
    env_variables = new_deployment_info.env_variables + [
        ("DISCO_PROJECT_NAME", new_deployment_info.project_name),
        ("DISCO_HOST", new_deployment_info.disco_host),
        ("DISCO_DEPLOYMENT_NUMBER", str(new_deployment_info.number)),
    ]
    if new_deployment_info.commit_hash is not None:
        env_variables += [
            ("DISCO_COMMIT", new_deployment_info.commit_hash),
        ]
    for service_name, service in new_deployment_info.disco_file.services.items():
        if service.build is None:
            continue
        if service.image is None:
            await log_output(
                "Cannot build image of service '%s', missing base 'image' attribute\n",
                service_name,
            )
            raise DiscoBuildException(
                "Discofile service contained 'build' without 'image'"
            )
        await log_output(f"Building image for {service_name}\n")
        internal_image_name = docker.internal_image_name(
            registry=new_deployment_info.registry,
            project_name=new_deployment_info.project_name,
            deployment_number=new_deployment_info.number,
            image_name=service_name,
        )
        images.append(internal_image_name)
        dockerfile_str = docker.easy_mode_dockerfile(service)
        await docker.build_image(
            image=internal_image_name,
            project_name=new_deployment_info.project_name,
            dockerfile_str=dockerfile_str,
            context=".",
            env_variables=env_variables,
            stdout=log_output,
            stderr=log_output,
        )
    for image_name, image in new_deployment_info.disco_file.images.items():
        await log_output(f"Building image {image_name}\n")
        internal_image_name = docker.internal_image_name(
            registry=new_deployment_info.registry,
            project_name=new_deployment_info.project_name,
            deployment_number=new_deployment_info.number,
            image_name=image_name,
        )
        images.append(internal_image_name)
        await docker.build_image(
            image=internal_image_name,
            project_name=new_deployment_info.project_name,
            dockerfile_path=image.dockerfile,
            context=image.context,
            env_variables=env_variables,
            stdout=log_output,
            stderr=log_output,
        )

    return images


async def push_images(
    images: list[str],
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    for image in images:
        await log_output(f"Pushing image to registry: {image}\n")
        await docker.push_image(image)


async def create_network(
    new_deployment_info: DeploymentInfo,
    recovery: bool,
) -> None:
    try:
        network_name = docker.deployment_network_name(
            new_deployment_info.project_name, new_deployment_info.number
        )
        if await docker.network_exists(network_name):
            log.info("Network %s existed, not creating", network_name)
            return
        await docker.create_network(
            network_name,
            project_name=new_deployment_info.project_name,
            deployment_number=new_deployment_info.number,
        )
    except Exception:
        if recovery:
            log.error("Failed to create network %s", network_name)
        else:
            raise


async def start_services(
    new_deployment_info: DeploymentInfo,
    recovery: bool,
    scale: Mapping[str, int],
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    assert new_deployment_info.disco_file is not None
    for service_name, service in new_deployment_info.disco_file.services.items():
        if service.type != ServiceType.container:
            continue
        internal_service_name = docker.service_name(
            new_deployment_info.project_name, service_name, new_deployment_info.number
        )
        networks: list[tuple[str, str]] = [
            (
                docker.deployment_network_name(
                    new_deployment_info.project_name, new_deployment_info.number
                ),
                service_name,
            ),
            (
                "disco-main",
                f"{new_deployment_info.project_name}-{service_name}"
                if service.exposed_internally
                else internal_service_name,
            ),
        ]
        env_variables = new_deployment_info.env_variables + [
            ("DISCO_PROJECT_NAME", new_deployment_info.project_name),
            ("DISCO_SERVICE_NAME", service_name),
            ("DISCO_HOST", new_deployment_info.disco_host),
            ("DISCO_DEPLOYMENT_NUMBER", str(new_deployment_info.number)),
        ]
        if new_deployment_info.commit_hash is not None:
            env_variables += [
                ("DISCO_COMMIT", new_deployment_info.commit_hash),
            ]

        image = docker.get_image_name_for_service(
            disco_file=new_deployment_info.disco_file,
            service_name=service_name,
            registry=new_deployment_info.registry,
            project_name=new_deployment_info.project_name,
            deployment_number=new_deployment_info.number,
        )
        try:
            if not recovery or not await docker.service_exists(internal_service_name):
                await log_output(f"Starting service {internal_service_name}\n")
                await docker.start_project_service(
                    image=image,
                    name=internal_service_name,
                    project_name=new_deployment_info.project_name,
                    project_service_name=service_name,
                    deployment_number=new_deployment_info.number,
                    env_variables=env_variables,
                    volumes=[
                        (
                            "volume",
                            volume_name_for_project(
                                v.name, new_deployment_info.project_id
                            ),
                            v.destination_path,
                        )
                        for v in service.volumes
                    ],
                    published_ports=[
                        (p.published_as, p.from_container_port, p.protocol)
                        for p in service.published_ports
                    ],
                    networks=networks,
                    replicas=scale[service_name],
                    command=service.command,
                    health_command=service.health.command
                    if service.health is not None
                    else None,
                    extra_params=[
                        param.strip()
                        for param in service.extra_swarm_params.split(" ")
                        if len(param.strip()) > 0
                    ]
                    if service.extra_swarm_params is not None
                    else [],
                )
        except Exception:
            await log_output(f"Failed to start service {internal_service_name}\n")
            try:
                service_log = await docker.get_log_for_service(
                    service_name=internal_service_name
                )
                await log_output(service_log)
            except Exception:
                pass
            if not recovery:
                raise


async def stop_conflicting_port_services(
    new_deployment_info: DeploymentInfo,
    prev_deployment_info: DeploymentInfo | None,
    recovery: bool,
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    if prev_deployment_info is None:
        return
    if prev_deployment_info.disco_file is None:
        # cancelled or failed before its disco file was read: nothing started
        assert recovery
        return
    assert new_deployment_info.disco_file is not None
    new_ports = set()
    for service in new_deployment_info.disco_file.services.values():
        if service.type != ServiceType.container:
            continue
        for port in service.published_ports:
            new_ports.add(port.published_as)

    for service_name, service in prev_deployment_info.disco_file.services.items():
        if service.type != ServiceType.container:
            continue
        conflicts = any(
            [port.published_as in new_ports for port in service.published_ports]
        )
        if not conflicts:
            continue
        internal_service_name = docker.service_name(
            prev_deployment_info.project_name,
            service_name,
            prev_deployment_info.number,
        )
        await log_output(
            f"Stopping service {internal_service_name} "
            f"(published port would conflict with replacement service)\n"
        )
        try:
            if not recovery or await docker.service_exists(internal_service_name):
                await docker.rm_service(internal_service_name)
        except Exception:
            await log_output(f"Failed to stop service {internal_service_name}\n")
            if not recovery:
                raise


async def serve_new_deployment(
    new_deployment_info: DeploymentInfo,
    recovery: bool,
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    assert new_deployment_info.disco_file is not None
    if (
        "web" in new_deployment_info.disco_file.services
        and new_deployment_info.disco_file.services["web"].type == ServiceType.container
    ):
        internal_service_name = docker.service_name(
            new_deployment_info.project_name, "web", new_deployment_info.number
        )
        port = new_deployment_info.disco_file.services["web"].port or 8000
        await log_output(f"Waiting for port {port} on {internal_service_name}\n")
        try:
            await wait_for_dns_and_port(
                service_name=internal_service_name,
                port=port,
                timeout=300,
            )
        except TimeoutError:
            await log_output(f"Could not open port {port} on {internal_service_name}\n")
            if not recovery:
                raise
        try:
            if (
                not recovery
                or await caddy.get_served_service_for_project(
                    new_deployment_info.project_name
                )
                != internal_service_name
            ):
                await log_output(f"Sending HTTP traffic to {internal_service_name}\n")
                await caddy.serve_service(
                    new_deployment_info.project_name,
                    internal_service_name,
                    port=port,
                )
        except Exception:
            await log_output(
                f"Failed to update reverse proxy to serve "
                f"deployment {new_deployment_info.number}\n"
            )
            if not recovery:
                raise
    elif new_deployment_info.disco_file.services["web"].type in [
        ServiceType.static,
        ServiceType.generator,
    ]:
        try:
            await caddy.serve_static_site(
                new_deployment_info.project_name, new_deployment_info.number
            )
        except Exception:
            await log_output(
                f"Failed to update server to serve "
                f"deployment {new_deployment_info.number}\n"
            )
            if not recovery:
                raise
    else:
        raise NotImplementedError(
            f"Deployment type not handled {new_deployment_info.disco_file.services['web'].type}"
        )


async def stop_prev_services(
    new_deployment_info: DeploymentInfo | None,
    prev_deployment_info: DeploymentInfo | None,
    recovery: bool,
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    if prev_deployment_info is None:
        return
    try:
        if new_deployment_info is None:
            assert recovery
            # just stop everything
            all_services = set(
                await docker.list_services_for_project(
                    prev_deployment_info.project_name
                )
            )
            current_services = set()
        else:
            all_services = set(
                await docker.list_services_for_project(new_deployment_info.project_name)
            )
            if prev_deployment_info.project_name != new_deployment_info.project_name:
                all_services |= set(
                    await docker.list_services_for_project(
                        prev_deployment_info.project_name
                    )
                )
            current_services = set(
                [
                    docker.service_name(
                        new_deployment_info.project_name,
                        service.name,
                        new_deployment_info.number,
                    )
                    for service in await docker.list_services_for_deployment(
                        new_deployment_info.project_name, new_deployment_info.number
                    )
                ]
            )
    except Exception:
        log_output("Failed to retrieve list of services to stop\n")
        if not recovery:
            raise

    for service in all_services - current_services:
        try:
            await log_output(f"Stopping service {service}\n")
            await docker.rm_service(service)
        except Exception:
            await log_output(f"Failed to stop service {service}\n")
            if not recovery:
                raise


async def prepare_static_site(
    new_deployment_info: DeploymentInfo,
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    assert new_deployment_info.disco_file is not None
    assert (
        "web" in new_deployment_info.disco_file.services
        and new_deployment_info.disco_file.services["web"].type == ServiceType.static
    )
    assert new_deployment_info.disco_file.services["web"].public_path is not None
    public_path = new_deployment_info.disco_file.services["web"].public_path
    if new_deployment_info.registry is not None:
        await prepare_static_site_on_all_nodes(
            new_deployment_info=new_deployment_info,
            log_output=log_output,
            dockerfile_str=staticsites.dockerfile(src="."),
            context=static_site_src_public_path(
                new_deployment_info.project_name, public_path
            ),
        )
        return
    await log_output("Copying static files\n")
    await copy_static_site_src_to_deployment_folder(
        project_name=new_deployment_info.project_name,
        public_path=public_path,
        deployment_number=new_deployment_info.number,
    )


async def prepare_static_site_on_all_nodes(
    new_deployment_info: DeploymentInfo,
    log_output: Callable[[str], Awaitable[None]],
    dockerfile_str: str,
    context: str,
) -> None:
    image = docker.internal_image_name(
        registry=new_deployment_info.registry,
        project_name=new_deployment_info.project_name,
        deployment_number=new_deployment_info.number,
        image_name=staticsites.IMAGE_NAME,
    )
    await log_output("Building image of static files\n")
    await docker.build_image(
        image=image,
        project_name=new_deployment_info.project_name,
        dockerfile_str=dockerfile_str,
        context=context,
        env_variables=[],
        stdout=log_output,
        stderr=log_output,
    )
    await push_images([image], log_output)
    await log_output("Copying static files to all nodes\n")
    await staticsites.extract_on_all_nodes(
        image=image,
        host_home=new_deployment_info.host_home,
        project_name=new_deployment_info.project_name,
        deployment_number=new_deployment_info.number,
    )


async def prepare_generator_site(
    new_deployment_info: DeploymentInfo,
    log_output: Callable[[str], Awaitable[None]],
) -> None:
    assert new_deployment_info.disco_file is not None
    assert (
        "web" in new_deployment_info.disco_file.services
        and new_deployment_info.disco_file.services["web"].type == ServiceType.generator
    )
    assert new_deployment_info.disco_file.services["web"].public_path is not None
    image = docker.get_image_name_for_service(
        disco_file=new_deployment_info.disco_file,
        service_name="web",
        registry=new_deployment_info.registry,
        project_name=new_deployment_info.project_name,
        deployment_number=new_deployment_info.number,
    )
    src = new_deployment_info.disco_file.services["web"].public_path
    if not src.startswith("/"):
        workdir = await docker.get_image_workdir(image)
        src = os.path.join(workdir, src)
    if new_deployment_info.registry is not None:
        await prepare_static_site_on_all_nodes(
            new_deployment_info=new_deployment_info,
            log_output=log_output,
            dockerfile_str=staticsites.dockerfile(src=src, from_image=image),
            context=".",
        )
        return
    dst = static_site_deployment_path(
        project_name=new_deployment_info.project_name,
        deployment_number=new_deployment_info.number,
    )
    await create_static_site_deployment_directory(
        host_home=new_deployment_info.host_home,
        project_name=new_deployment_info.project_name,
        deployment_number=new_deployment_info.number,
    )
    await log_output(f"Copying static files from Docker image {src}\n")
    await docker.copy_files_from_image(
        image=image,
        src=src,
        dst=dst,
    )


async def wait_for_dns_and_port(
    service_name: str,
    port: int,
    timeout: int,
):
    """Check that the service is reachable.

    Connect to the service through the Caddy container.
    There was a strange delay resolving DNS and connecting to the port,
    causing a 502 error from Caddy for the first request.

    By doing it through the Caddy container, it triggers the DNS
    resolution and ensures that the service is reachable by Caddy.

    """
    start_time = time.time()
    time_left = float(timeout)
    while time_left > 0:
        try:
            ready = await asyncio.wait_for(
                docker.caddy_nc(service_name, port), time_left
            )
        except asyncio.TimeoutError:
            ready = False
        if ready:
            return
        await asyncio.sleep(2)
        time_left = (start_time + timeout) - time.time()
    raise TimeoutError(
        f"{service_name} not available on port {port} within {timeout} seconds."
    )
