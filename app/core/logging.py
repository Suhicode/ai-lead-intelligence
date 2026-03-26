import logging
import json
import traceback
from datetime import datetime

class JSONFormatter(logging.Formatter):
    """
    Structured JSON log formatter for Datadog / ELK stack ingestion.
    Captures tenant_id, lead_id, correlation_id automatically from extra kwargs.
    """
    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "line_no": record.lineno,
            "process_id": record.process,
            "thread_id": record.thread
        }

        # Automatically extract these context IDs if available
        for key in ["tenant_id", "lead_id", "correlation_id", "task_id"]:
            if hasattr(record, key):
                log_entry[key] = getattr(record, key)

        if record.exc_info:
            log_entry["exception"] = "".join(traceback.format_exception(*record.exc_info))

        return json.dumps(log_entry)

def setup_production_logging() -> None:
    """Configures structured JSON logging globally."""
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    # Silence noisy loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("celery.worker.strategy").setLevel(logging.WARNING)
