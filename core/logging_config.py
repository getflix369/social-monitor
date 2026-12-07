"""Structured logging configuration for Al-Marsad Al-Qadai."""

import logging
import os
import sys


def get_logger(name: str = "al_marsad") -> logging.Logger:
    """Return a configured logger with consistent formatting."""
    logger = logging.getLogger(name)
    if not logging.getLogger().handlers:
        level_name = os.environ.get("MARSAD_LOG_LEVEL", "INFO").upper()
        level = getattr(logging, level_name, logging.INFO)
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        root_logger = logging.getLogger()
        root_logger.setLevel(level)
        root_logger.addHandler(handler)
    return logger
