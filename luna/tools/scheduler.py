"""Luna's scheduler: brief, journal, maintenance, overnight queue, weekly review, watchdog.

  python -m luna.tools.scheduler

Times come from core.config.SCHEDULE (America/Chicago). Every job is wrapped so
one failure is logged and the next run still happens. Health("luna") heartbeats
every job tick so the external watchdog can see Luna herself is alive.
"""
from __future__ import annotations

import os
import sys

from ..core.config import SCHEDULE, TZ_LOCAL
from ..core.logging import Health, get_logger
from ..skills import backup, bills, brief, calendar, email, evals, handoff, journal, maintenance, model_doc, overnight, personal, redteam_chat, upkeep, weekly
from . import notify

log = get_logger("luna")
health = Health("luna")


def _hm(s: str) -> tuple[int, int]:
    """'06:45' or 'SUN 08:00' -> (hour, minute)."""
    h, m = s.split()[-1].split(":")
    return int(h), int(m)


def _job(name, fn, deliver: bool = False):
    def run():
        try:
            out = fn()
            health.ok(last_job=name)
            if deliver and out:
                notify.send(out if isinstance(out, str) else str(out))
            log.info(f"job {name} ok")
        except Exception as e:  # noqa: BLE001
            log.exception(f"job {name} failed")
            health.fail(f"{name}: {e}", last_job=name)
    run.__name__ = name
    return run


def _watchdog_alert():
    return maintenance.watchdog_alert()


def _maintenance_report():
    r = maintenance.self_maintenance()
    return r["summary"] + (("; fixed: " + "; ".join(r["fixed"])) if r["fixed"] else "")


def build():
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    s = BlockingScheduler(timezone=TZ_LOCAL)
    h, m = _hm(SCHEDULE.daily_brief)
    s.add_job(_job("daily_brief", brief.daily_brief, deliver=True), CronTrigger(day_of_week="mon-fri", hour=h, minute=m), name="daily_brief")
    h, m = _hm(SCHEDULE.journal)
    s.add_job(_job("nightly_journal", journal.nightly_journal), CronTrigger(hour=h, minute=m), name="nightly_journal")
    s.add_job(_job("self_maintenance", _maintenance_report), CronTrigger(minute=7), name="self_maintenance")
    s.add_job(_job("offline_evals", evals.eval_run), CronTrigger(hour=1, minute=30), name="offline_evals")
    s.add_job(_job("run_queue", overnight.run_queue), CronTrigger(hour=2, minute=0), name="run_queue")
    h, m = _hm(SCHEDULE.weekly_letter)
    s.add_job(_job("weekly_review", weekly.weekly_review, deliver=True), CronTrigger(day_of_week="sun", hour=h, minute=m), name="weekly_review")
    s.add_job(_job("watchdog", _watchdog_alert, deliver=True), CronTrigger(minute="*/30"), name="watchdog")
    s.add_job(_job("reminders", lambda: personal.due_reminders(notify.send) and ""), "interval", minutes=1, name="reminders")
    s.add_job(_job("heartbeat", health.heartbeat), CronTrigger(minute="*/15"), name="heartbeat")
    # ---- Jarvis layer (2026-10-29). Each is a no-op without its data or key and says so in its result.
    s.add_job(_job("email_triage", email.email_triage), CronTrigger(hour="6,16", minute=40), name="email_triage")
    s.add_job(_job("email_followups", email.email_followups), CronTrigger(hour=16, minute=10), name="email_followups")
    s.add_job(_job("syllabus_deadlines", calendar.syllabus_deadlines), CronTrigger(day_of_week="sun", hour=7, minute=30), name="syllabus_deadlines")
    s.add_job(_job("bills_import", bills.import_statements), CronTrigger(hour=22, minute=10), name="bills_import")
    s.add_job(_job("upkeep_due", lambda: upkeep.due_upkeep(30)), CronTrigger(day_of_week="mon", hour=7, minute=0), name="upkeep_due")
    # On the Linux host systemd's luna-backup.timer owns the backup; two writers at 03:30 would share
    # one .part file. LUNA_BACKUP_BY_SYSTEMD=1 is set in luna.service's Environment=.
    if os.environ.get("LUNA_BACKUP_BY_SYSTEMD") != "1":
        s.add_job(_job("backup", backup.run_backup), CronTrigger(hour=3, minute=30), name="backup")
    s.add_job(_job("redteam_chat", redteam_chat.run), CronTrigger(day_of_week="sun", hour=7, minute=45), name="redteam_chat")
    s.add_job(_job("weekly_handoff", handoff.weekly_handoff, deliver=True), CronTrigger(day_of_week="sun", hour=8, minute=40), name="weekly_handoff")
    s.add_job(_job("operator_manual", lambda: handoff.operator_manual() and ""), CronTrigger(day_of_week="sun", hour=8, minute=50), name="operator_manual")
    s.add_job(_job("model_doc", model_doc.write_model_doc), CronTrigger(day_of_week="sun", hour=8, minute=20), name="model_doc")
    return s


def main() -> int:
    health.ok(last_job="start")
    s = build()
    log.info("scheduler started: " + ", ".join(j.name for j in s.get_jobs()))
    try:
        s.start()
    except (KeyboardInterrupt, SystemExit):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
