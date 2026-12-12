"""
WSGI config for core project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.1/howto/deployment/wsgi/
"""

import logging
import os
import threading
import time

from django.core.wsgi import get_wsgi_application
from django.db import close_old_connections, connections

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')

application = get_wsgi_application()

logger = logging.getLogger(__name__)


def start_sms_worker():
    """Run the SMS queue in a supervised daemon thread.

    Render currently starts Gunicorn directly rather than through start.sh,
    so WSGI owns this worker. Keep it alive if PostgreSQL drops an idle SSL
    connection or a temporary provider/database error escapes the command.
    """
    while True:
        try:
            close_old_connections()
            from attendance.management.commands.process_sms_queue import Command

            print('SMS queue worker starting from WSGI.', flush=True)
            Command().handle()
            logger.error('SMS queue worker exited unexpectedly; restarting.')
        except Exception:
            logger.exception('SMS queue worker crashed; it will restart shortly.')
        finally:
            try:
                connections.close_all()
            except Exception:
                logger.exception('Could not close stale database connections after worker exit.')

        time.sleep(10)


if (
    os.environ.get('DEBUG', 'False').lower() not in ('true', '1', 'yes')
    and os.environ.get('SMS_QUEUE_WORKER_MANAGED') != '1'
):
    threading.Thread(target=start_sms_worker, name='sms-queue-worker', daemon=True).start()
