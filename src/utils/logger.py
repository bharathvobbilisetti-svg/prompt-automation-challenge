"""Structured logging with automatic secret masking."""

from __future__ import annotations

import logging
import sys
from typing import Any

from src.security import mask_secrets


def _mask_log_arg(arg: Any) -> Any:
    """Mask secret values inside log formatting arguments without altering numeric types."""
    if isinstance(arg, str):
        return mask_secrets(arg)
    if isinstance(arg, BaseException):
        return mask_secrets(str(arg))
    if isinstance(arg, dict):
        return {k: _mask_log_arg(v) for k, v in arg.items()}
    if isinstance(arg, tuple):
        return tuple(_mask_log_arg(item) for item in arg)
    if isinstance(arg, list):
        return [_mask_log_arg(item) for item in arg]
    return arg


class SecretMaskingFilter(logging.Filter):
    """Logging filter that masks API keys and secrets in log messages and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(_mask_log_arg(arg) for arg in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: _mask_log_arg(v) for k, v in record.args.items()}
        if isinstance(record.exc_text, str):
            record.exc_text = mask_secrets(record.exc_text)
        return True


def configure_logging(level: str = "INFO") -> logging.Logger:
    """Configure and return the application root logger with secret redaction."""
    logger = logging.getLogger("anits_automation")
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        handler.addFilter(SecretMaskingFilter())
        logger.addHandler(handler)
    else:
        for existing_handler in logger.handlers:
            if not any(isinstance(f, SecretMaskingFilter) for f in existing_handler.filters):
                existing_handler.addFilter(SecretMaskingFilter())

    logger.propagate = False
    return logger
