"""Celery app for background jobs and the periodic schedule (beat)."""

from celery import Celery
from celery.schedules import crontab

from app.config import get_settings

settings = get_settings()

celery_app = Celery(
    "gold",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.workers.tasks"],
)
celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    result_expires=3600,
    beat_schedule={
        # FRED publishes daily series in the US evening.
        "fred-daily": {"task": "data.sync_fred", "schedule": crontab(hour=23, minute=0)},
        "calendar-6h": {"task": "data.sync_calendar", "schedule": crontab(minute=5, hour="*/6")},
        "news-5m": {"task": "data.sync_news", "schedule": 300.0},
        "watchdog-30s": {"task": "data.watchdog", "schedule": 30.0},
        "signals-expire-1m": {"task": "signals.expire", "schedule": 60.0},
        # AI layer (P6): news sentiment, and the daily report check (sent once per local day).
        "ai-sentiment-10m": {"task": "ai.sentiment", "schedule": 600.0},
        "ai-daily-report-10m": {"task": "ai.daily_report", "schedule": 600.0},
        # What the AI strategy's results teach (app.ai.learning): Sunday 06:00 UTC.
        "ai-learning-weekly": {
            "task": "ai.learning_report",
            "schedule": crontab(day_of_week="sun", hour=6, minute=0),
        },
    },
)


@celery_app.task(name="system.ping")  # type: ignore[untyped-decorator]
def ping() -> str:
    return "pong"
