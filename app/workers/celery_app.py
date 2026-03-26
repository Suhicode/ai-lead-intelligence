import os
import logging
from celery import Celery
from celery.signals import setup_logging

log = logging.getLogger(__name__)

# Load broker URL from environment, defaulting to local Redis
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# Setup Celery App
celery_app = Celery(
    "agent_workers",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=["app.workers.agent_tasks", "app.workers.knowledge_tasks"]
)

# Production Configuration
celery_app.conf.update(
    # Serialize tasks safely
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,

    # Pre-fetching & Queues
    # Prevent a single slow worker from hoarding jobs when scaling to thousands of messages
    worker_prefetch_multiplier=1,

    # Acknowledgment behavior
    # Late ack means the task isn't acknowledged until it finishes, returning it
    # to the queue if the worker crashes (critical for agent chains)
    task_acks_late=True,
    task_reject_on_worker_lost=True,

    # Routing Configuration for specialized queues
    task_routes={
        "app.workers.agent_tasks.run_lead_pipeline":    {"queue": "orchestrator_queue"},
        "app.workers.agent_tasks.run_website_intel":    {"queue": "io_scraping"},
        "app.workers.agent_tasks.run_decision_maker":   {"queue": "io_scraping"},
    },

    # Result configurations
    result_expires=86400,  # Keep results for 24h

    # Broker connection resilience — stop hammering Redis if it's down
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=3,          # Only retry 3x on startup
    broker_transport_options={
        "max_retries": 3,
        "interval_start": 0,
        "interval_step": 0.5,
        "interval_max": 2,
    },
    # Redis result backend: don't hang the worker if result store is unreachable
    result_backend_transport_options={
        "max_retries": 3,
    },
)


# Custom Logging Config Setup for Workers
@setup_logging.connect
def config_loggers(*args, **kwargs):
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] p%(process)s {%(pathname)s:%(lineno)d} %(levelname)s - %(message)s",
    )
