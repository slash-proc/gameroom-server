import logging

from aiohttp import web

from .config import Config
from .http import create_app


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = Config.from_env()
    web.run_app(create_app(config.public_key, config=config), host="0.0.0.0", port=config.port,
                access_log=None, shutdown_timeout=5)


if __name__ == "__main__":
    main()
