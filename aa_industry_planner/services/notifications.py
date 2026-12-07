import re
from datetime import UTC
from itertools import islice

from django.conf import settings
from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from aa_industry_planner.models import (
    IndustryJob,
    JobAllocation,
    Notification,
    NotificationPreferences,
    PlannerConfiguration,
)

from .inventory import authorized_sources
from .jobs import active_past_finish, installer_names


def emit(user, kind, event_key, title, message):
    preferences, _ = NotificationPreferences.objects.get_or_create(user=user)
    if not getattr(preferences, kind, False):
        return None
    notification, created = Notification.objects.get_or_create(
        user=user, event_key=event_key, defaults={"kind": kind, "title": title, "message": message}
    )
    if created and preferences.discord_dm:
        from aa_industry_planner.tasks import deliver_notification

        transaction.on_commit(lambda: deliver_notification.delay(notification.pk), robust=True)
    return notification


def job_finished_key(job):
    return f"job:{job.job_id}:finished"


def notify_job_finished(job):
    if job.finished:
        title = "Industry job finished"
        message = f"Job #{job.job_id} has finished ({job.runs:,} runs)."
        if job.status == "ready":
            message += " Deliver it in EVE to collect its output."
    else:
        title = "Industry job delivery reminder"
        finish = job.end_date.astimezone(UTC).strftime("%d %b %Y at %H:%M UTC")
        message = (
            f"Job #{job.job_id} ({job.runs:,} runs) was scheduled to finish on {finish}. "
            "Check Industry in EVE and deliver the job when ready."
        )
    message += f"\nInstaller: {installer_names([job.installer_id])[job.installer_id]}"
    return emit(job.user, "job_finished", job_finished_key(job), title, message)


def remind_overdue_jobs(*, user=None, now=None):
    """Use the latest known active status even when no fresh ESI response is available."""
    jobs = (
        IndustryJob.objects.filter(
            active_past_finish(now or timezone.now()),
            source__enabled=True,
            user__is_active=True,
        )
        .exclude(user__notificationpreferences__job_finished=False)
        .select_related("user")
    )
    if user is not None:
        jobs = jobs.filter(user=user)
    allowed = {}
    rows = jobs.iterator(chunk_size=400)
    while batch := list(islice(rows, 400)):
        # Bind literal keys so MySQL compares them using the event_key column's collation.
        existing = set(
            Notification.objects.filter(
                user_id__in={job.user_id for job in batch},
                event_key__in={job_finished_key(job) for job in batch},
            ).values_list("user_id", "event_key")
        )
        for job in batch:
            if (job.user_id, job_finished_key(job)) in existing:
                continue
            if job.user_id not in allowed:
                allowed[job.user_id] = (
                    set(authorized_sources(job.user).values_list("pk", flat=True))
                    if job.user.has_perm("aa_industry_planner.access_planner")
                    else set()
                )
            if job.source_id in allowed[job.user_id]:
                notify_job_finished(job)


def _job_notification_path(notification):
    match = re.fullmatch(r"job:([0-9]+):finished", notification.event_key)
    if match:
        plan_id = (
            JobAllocation.objects.filter(
                job__user_id=notification.user_id,
                job__job_id=int(match[1]),
                step__plan__user_id=notification.user_id,
            )
            .values_list("step__plan_id", flat=True)
            .first()
        )
        if plan_id is not None:
            return reverse("aa_industry_planner:plan", args=[plan_id])
    return reverse("aa_industry_planner:production_queue")


def discord_embed(notification):
    site_url = getattr(settings, "SITE_URL", "").rstrip("/")
    description = notification.message
    if notification.kind == "job_finished":
        body, label, installer = description.rpartition("\nInstaller: ")
        if label and installer:
            installer = re.sub(r"([\\`*_~|\[\]<>])", r"\\\1", installer)
            description = f"{body}{label}**{installer}**"
    embed = {
        "title": notification.title[:256],
        "description": description[:4096],
        "color": {
            "job_finished": 0x32D6A0,
            "inventory_low": 0xF4BC61,
            "capacity_low": 0xF4BC61,
            "sync_failed": 0xED6D72,
        }.get(notification.kind, 0x63A8FF),
        "timestamp": notification.created_at.isoformat(),
        "author": {"name": "Industry Planner"},
        "footer": {"text": "Alliance Auth • Industrial operations"},
    }
    if site_url:
        path = (
            _job_notification_path(notification)
            if notification.kind == "job_finished"
            else reverse("aa_industry_planner:notifications")
        )
        embed["url"] = site_url + path
    return embed


def send_discord(notification, session=None):
    """Resolve through Multiverse's configured guild, then send an opt-in embed DM."""
    import requests

    preferences, _ = NotificationPreferences.objects.get_or_create(user=notification.user)
    if not preferences.discord_dm or not getattr(preferences, notification.kind, False):
        return
    if not notification.user.is_active or not notification.user.has_perm(
        "aa_industry_planner.access_planner"
    ):
        return
    from aadiscordmultiverse.app_settings import DISCORD_BOT_TOKEN
    from aadiscordmultiverse.models import DiscordManagedServer, MultiDiscordUser

    config = PlannerConfiguration.objects.filter(pk=1).first()
    if not config or not config.discord_guild_id:
        raise ValueError("An administrator must configure the Discord Multiverse guild ID.")
    if not DiscordManagedServer.user_can_access_guild(notification.user, config.discord_guild_id):
        raise ValueError("User no longer has access to the configured Multiverse guild.")
    account = MultiDiscordUser.objects.filter(
        user=notification.user, guild_id=config.discord_guild_id, activated__isnull=False
    ).first()
    if not account:
        raise ValueError("No activated Discord Multiverse account is linked for this guild.")
    http = session or requests.Session()
    headers = {
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "User-Agent": "AllianceAuth Industry Planner/0.1",
    }
    response = http.post(
        "https://discord.com/api/v10/users/@me/channels",
        headers=headers,
        json={"recipient_id": str(account.uid)},
        timeout=20,
    )
    response.raise_for_status()
    channel_id = response.json()["id"]
    # A stable nonce reduces duplicate delivery if a worker retries after a timeout.
    response = http.post(
        f"https://discord.com/api/v10/channels/{channel_id}/messages",
        headers=headers,
        json={
            "embeds": [discord_embed(notification)],
            "allowed_mentions": {"parse": []},
            "nonce": str(notification.pk),
            "enforce_nonce": True,
        },
        timeout=20,
    )
    response.raise_for_status()
    sent_at = timezone.now()
    Notification.objects.filter(pk=notification.pk).update(
        discord_sent_at=sent_at, discord_error="", read_at=Coalesce("read_at", Value(sent_at))
    )
