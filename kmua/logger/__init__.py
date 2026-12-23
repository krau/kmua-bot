import logging
import pickle
import sys
from datetime import timedelta

from loguru import logger
from loguru._recattrs import RecordException

from kmua.config import app_config


def _picklable_exc_type(
    exc_type: type[BaseException] | None,
) -> type[BaseException] | None:
    if exc_type is None:
        return None
    try:
        pickle.dumps(exc_type)
        return exc_type
    except Exception:
        for base in getattr(exc_type, "__mro__", ())[1:]:
            try:
                pickle.dumps(base)
                return base
            except Exception:
                continue
        return Exception


def _safe_record_exception_reduce(self: RecordException):
    # Loguru's built-in __reduce__ guards `self.value` against PicklingError
    # when enqueue=True puts records through multiprocessing.SimpleQueue, but
    # passes `self.type` through unchecked. Dynamically generated exception
    # subclasses (such as pydantic_ai's _CategorizedHTTPError variants) fail
    # `pickle.dumps(self.type)` and break every enqueued handler.
    exc_type = _picklable_exc_type(self.type)
    try:
        pickled_value = pickle.dumps(self.value)
    except Exception:
        return (RecordException, (exc_type, None, None))
    return (RecordException._from_pickled_value, (exc_type, pickled_value, None))


RecordException.__reduce__ = _safe_record_exception_reduce  # type: ignore[method-assign]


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
