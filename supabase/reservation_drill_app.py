"""Celery app for supabase/reservation_drill.py only: the real app with a 20 s Redis visibility timeout.

Production keeps kombu's default (3600 s). The drill shortens it so a task held by a killed worker is
handed out again within the drill instead of an hour later. Nothing else differs from config.celery.
"""

from config.celery import app

app.conf.broker_transport_options = {"visibility_timeout": 20}
