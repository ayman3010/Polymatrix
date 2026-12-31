"""Logging configuration for the application."""

import logging
import os
from logging.handlers import RotatingFileHandler
from datetime import datetime

# Create logs directory if it doesn't exist
LOGS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
os.makedirs(LOGS_DIR, exist_ok=True)

# Log file paths
APP_LOG_FILE = os.path.join(LOGS_DIR, "app.log")
ERROR_LOG_FILE = os.path.join(LOGS_DIR, "error.log")
WORKER_LOG_FILE = os.path.join(LOGS_DIR, "worker.log")
WORKER_ERROR_LOG_FILE = os.path.join(LOGS_DIR, "worker_error.log")

# Maximum log file size (10MB)
MAX_BYTES = 10 * 1024 * 1024
# Number of backup files to keep
BACKUP_COUNT = 5


def setup_logging(
    log_level=logging.INFO,
    log_to_file=True,
    log_to_console=True,
    worker_log=False
):
    """Configure logging for the application.
    
    Args:
        log_level: Logging level (default: INFO)
        log_to_file: Whether to log to file (default: True)
        log_to_console: Whether to log to console (default: True)
        worker_log: If True, use worker.log instead of app.log (default: False)
    """
    # Clear any existing handlers
    root_logger = logging.getLogger()
    root_logger.handlers = []
    
    # Set root logger level
    root_logger.setLevel(log_level)
    
    # Create formatter
    formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    
    # --- Log file writing disabled (no file handlers) ---
    # if log_to_file:
    #     if worker_log:
    #         # Worker-specific logging
    #         log_file = WORKER_LOG_FILE
    #         error_log_file = WORKER_ERROR_LOG_FILE
    #     else:
    #         # App logging
    #         log_file = APP_LOG_FILE
    #         error_log_file = ERROR_LOG_FILE
    #
    #     file_handler = RotatingFileHandler(
    #         log_file,
    #         maxBytes=MAX_BYTES,
    #         backupCount=BACKUP_COUNT,
    #         encoding='utf-8'
    #     )
    #     file_handler.setLevel(log_level)
    #     file_handler.setFormatter(formatter)
    #     root_logger.addHandler(file_handler)
    #
    #     # Separate error log file for ERROR and CRITICAL levels
    #     error_file_handler = RotatingFileHandler(
    #         error_log_file,
    #         maxBytes=MAX_BYTES,
    #         backupCount=BACKUP_COUNT,
    #         encoding='utf-8'
    #     )
    #     error_file_handler.setLevel(logging.ERROR)
    #     error_file_handler.setFormatter(formatter)
    #     root_logger.addHandler(error_file_handler)

    # Console handler
    if log_to_console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(log_level)
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)
    
    # Log startup message
    logger = logging.getLogger(__name__)


def get_logger(name: str) -> logging.Logger:
    """Get a logger instance for a module.
    
    Args:
        name: Logger name (typically __name__)
        
    Returns:
        Logger instance
    """
    return logging.getLogger(name)
