from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "review_worker",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.tasks.review"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    broker_connection_retry_on_startup=True,
)
