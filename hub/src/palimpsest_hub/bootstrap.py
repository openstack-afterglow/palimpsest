from __future__ import annotations

import argparse
import asyncio

from palimpsest_hub.config import get_settings
from palimpsest_hub.database import check_volume_downgrade, close_db, create_schema, init_db


async def main(*, volume_downgrade: bool = False) -> None:
    settings = get_settings()
    init_db(
        settings.database_url,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        connect_timeout=settings.database_connect_timeout,
        read_timeout=settings.database_read_timeout,
        pool_timeout=settings.database_pool_timeout,
        unhealthy_seconds=settings.database_unhealthy_seconds,
    )
    try:
        if volume_downgrade:
            await check_volume_downgrade(policy_enabled=settings.palimpsest_hub_devcontainer_volume_policy_enabled)
        else:
            await create_schema()
    finally:
        await close_db()


def run() -> None:
    parser = argparse.ArgumentParser(description="Offline Hub schema maintenance; drain all writers and back up first.")
    parser.add_argument(
        "--check-volume-downgrade", action="store_true", help="check rollback safety without changing SQL"
    )
    asyncio.run(main(volume_downgrade=parser.parse_args().check_volume_downgrade))


if __name__ == "__main__":
    run()
