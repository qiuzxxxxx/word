import logging
import time
from contextlib import contextmanager
from datetime import timedelta
from urllib.error import HTTPError, URLError

from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import ApiCallEvent, DesktopSession, LoginEvent


logger = logging.getLogger(__name__)
API_RETENTION = timedelta(days=7)
LOGIN_RETENTION = timedelta(days=30)
DESKTOP_SESSION_LIFETIME = timedelta(days=7)
ONLINE_WINDOW = timedelta(minutes=5)
PRESENCE_WRITE_INTERVAL = timedelta(minutes=1)


def online_account_count(accounts, now):
    cutoff = now - ONLINE_WINDOW
    desktop_accounts = DesktopSession.objects.filter(
        created_at__gt=now - DESKTOP_SESSION_LIFETIME,
        last_used_at__gt=cutoff,
        revoked_at__isnull=True,
    ).values('account_id')
    return accounts.filter(user__is_active=True).filter(
        (Q(web_last_seen_at__gt=cutoff) & ~Q(login_id='')) | Q(pk__in=desktop_accounts),
    ).count()


class SharedQuotaExceeded(HTTPError):
    pass


class ModelUnavailable(URLError):
    pass


def prune_activity(now=None):
    now = now or timezone.now()
    ApiCallEvent.objects.filter(created_at__lt=now - API_RETENTION).delete()
    LoginEvent.objects.filter(created_at__lt=now - LOGIN_RETENTION).delete()
    DesktopSession.objects.filter(created_at__lt=now - DESKTOP_SESSION_LIFETIME).delete()


def record_event(model, **fields):
    try:
        with transaction.atomic():
            model.objects.create(**fields)
    except DatabaseError:
        logger.warning('Could not write %s', model.__name__)
        return
    if cache.add('accounts:prune_activity', True, timeout=900):
        try:
            with transaction.atomic():
                prune_activity()
        except DatabaseError:
            cache.delete('accounts:prune_activity')
            logger.warning('Could not prune expired activity records')


@contextmanager
def observe_api_call(source, model_label='', *, account_id=None):
    start = time.monotonic()
    status = None
    result = ApiCallEvent.Result.ERROR

    def set_http_status(response):
        nonlocal status
        code = getattr(response, 'status', None)
        if isinstance(code, int):
            status = code

    try:
        yield set_http_status
        result = ApiCallEvent.Result.SUCCESS
    except SharedQuotaExceeded:
        result = ApiCallEvent.Result.LIMITED
        raise
    except ModelUnavailable:
        result = ApiCallEvent.Result.UNAVAILABLE
        raise
    except HTTPError as error:
        status = error.code
        result = ApiCallEvent.Result.HTTP_ERROR
        raise
    except TimeoutError:
        result = ApiCallEvent.Result.TIMEOUT
        raise
    except URLError as error:
        result = ApiCallEvent.Result.TIMEOUT if isinstance(error.reason, TimeoutError) else ApiCallEvent.Result.NETWORK
        raise
    except OSError:
        result = ApiCallEvent.Result.NETWORK
        raise
    finally:
        record_event(
            ApiCallEvent, account_id=account_id, source=source, model_label=str(model_label or '')[:100],
            result=result, http_status=status, duration_ms=round((time.monotonic() - start) * 1000),
        )
