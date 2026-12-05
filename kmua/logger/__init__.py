import logging
import sys
from datetime import timedelta

from loguru import logger

from kmua.config import app_config


class InterceptHandler(logging.Handler):
    def emit(self, record):
        if not app_config.debug and record.levelno < logging.INFO:
            return
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        logger.opt(depth=6, exception=record.exc_info).log(level, record.getMessage())


logger.remove()

logger.add(
    "logs/kmua.log",
    rotation="04:00",
    enqueue=True,
    encoding="utf-8",
    level="TRACE" if app_config.debug else app_config.log_level,
    retention=timedelta(days=app_config.log_retention_days),
)

logger.add(sys.stdout, level=app_config.log_level, enqueue=True)

_NOISY_STDLIB_LOGGERS = (
    "aiosqlite",
    "aiocache",
    "apscheduler",
    "asyncio",
    "fontTools",
    "graphviz",
    "httpcore",
    "httpx",
    "matplotlib",
    "multipart",
    "openai",
    "PIL",
    "pyrogram",
    "sqlalchemy.engine",
    "tzlocal",
    "urllib3",
)

logging.basicConfig(
    handlers=[InterceptHandler()],
    level=logging.DEBUG if app_config.debug else logging.INFO,
    force=True,
)
if not app_config.debug:
    for _name in _NOISY_STDLIB_LOGGERS:
        logging.getLogger(_name).setLevel(logging.WARNING)

__all__ = ["logger"]
