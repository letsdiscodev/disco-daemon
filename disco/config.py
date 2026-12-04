import functools
import os

CADDY_VERSION = "2.9.1"
CLOUDFLARED_IMAGE = "cloudflare/cloudflared:latest"
DISCO_TUNNEL_VERSION = "1.0.1"
BUSYBOX_VERSION = "1.37.0"

SQLITE_PATH = "/disco/data/disco.sqlite3"
SQLALCHEMY_DATABASE_URL = f"sqlite+aiosqlite:///{SQLITE_PATH}"


@functools.cache
def is_ha() -> bool:
    return not os.path.exists(SQLITE_PATH)


def ha_network_args() -> list[str]:
    """Arguments giving a container of the daemon image access to the database."""
    if not is_ha():
        return []
    from disco.ee import ha

    return ha.daemon_network_args()


def get_database_url() -> str:
    if is_ha():
        from disco.ee import dqlite

        return dqlite.database_url()
    return SQLALCHEMY_DATABASE_URL
