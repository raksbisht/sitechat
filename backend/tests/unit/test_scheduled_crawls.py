"""
Crawls started by "Crawl Now" and by a schedule.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

import pytest

from app.database.mongodb import MongoDB
from app.routes import schedule
from app.services.scheduler import SchedulerService, cron_trigger
from app.services.site_crawl import run_crawl_job

CRAWL = {
    "site_url": "https://a.example", "site_id": "site-a", "max_pages": 7,
    "include_patterns": ["/blog"], "exclude_patterns": ["/tag"],
}


@pytest.fixture
def db():
    return SimpleNamespace(
        create_scheduled_crawl_job=AsyncMock(return_value="job"),
        update_crawl_schedule=AsyncMock(),
        get_running_crawl_job=AsyncMock(return_value=None),
    )


@pytest.fixture
def run_crawl(db):
    # autospec: a call that the real function would refuse fails here too
    with patch("app.routes.schedule.get_mongodb", AsyncMock(return_value=db)), \
         patch("app.routes.schedule.run_crawl_job", create_autospec(run_crawl_job)) as run:
        yield run


def assert_crawled(run_crawl, db):
    run_crawl.assert_awaited_once_with(
        "job", "https://a.example", 7, include_patterns=["/blog"], exclude_patterns=["/tag"]
    )
    times = [call.args[1].get("last_crawl_at") for call in db.update_crawl_schedule.await_args_list]
    assert any(times)


async def test_crawl_now_runs_the_crawl(run_crawl, db):
    await schedule._run_crawl_background(job_id="job", **CRAWL)
    assert_crawled(run_crawl, db)


async def test_a_schedule_runs_the_crawl(run_crawl, db):
    scheduler = object.__new__(SchedulerService)
    scheduler._db, scheduler._crawl_function = db, schedule._execute_crawl_job
    scheduler.get_next_run = lambda site_id: None
    await scheduler._execute_scheduled_crawl(**CRAWL)
    assert_crawled(run_crawl, db)
    assert db.create_scheduled_crawl_job.await_args.kwargs["trigger"] == "scheduled"


@pytest.mark.parametrize("frequency,cron,expected", [
    ("daily", None, datetime(2026, 1, 2, 2, 0)),
    ("weekly", None, datetime(2026, 1, 4, 2, 0)),  # a Sunday
    ("monthly", None, datetime(2026, 2, 1, 2, 0)),
    ("custom", "30 5 * * *", datetime(2026, 1, 2, 5, 30)),
])
def test_schedules_run_at_the_time_the_dashboard_shows(frequency, cron, expected):
    trigger = object.__new__(SchedulerService)._get_trigger(frequency, cron)
    after = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert trigger.get_next_fire_time(None, after) == expected.replace(tzinfo=timezone.utc)


@pytest.fixture
def mongodb():
    provider = MongoDB()
    provider.db = SimpleNamespace(
        sites=SimpleNamespace(
            update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)),
            find_one=AsyncMock(return_value={"url": "https://a.example"}),
        ),
        crawl_jobs=SimpleNamespace(update_one=AsyncMock(), find_one=AsyncMock(return_value=None)),
    )
    return provider


async def test_recording_a_crawl_time_keeps_the_schedule_switched_on(mongodb):
    await mongodb.update_crawl_schedule("site-a", {"next_crawl_at": None})
    changes = mongodb.db.sites.update_one.await_args.args[1]["$set"]
    assert changes["crawl_schedule.next_crawl_at"] is None
    assert "crawl_schedule" not in changes and "crawl_schedule.enabled" not in changes


@pytest.mark.parametrize("status,finished", [("completed", True), ("failed", True), ("running", False), (None, False)])
async def test_a_finished_job_records_when_it_ended(mongodb, status, finished):
    await mongodb.update_crawl_job("0" * 24, status=status)
    assert ("completed_at" in mongodb.db.crawl_jobs.update_one.await_args.args[1]["$set"]) is finished


async def test_a_job_cut_off_by_a_restart_does_not_block_new_crawls(mongodb):
    await mongodb.get_running_crawl_job("site-a")
    query = mongodb.db.crawl_jobs.find_one.await_args.args[0]
    assert query["updated_at"]["$gt"] > datetime.utcnow() - timedelta(hours=1)


@pytest.mark.parametrize("weekday,days", [
    ("0", "Sun"), ("7", "Sun"), ("1", "Mon"), ("6", "Sat"), ("sun", "Sun"),
    ("1-5", "Mon Tue Wed Thu Fri"), ("0-2", "Mon Tue Sun"), ("5-7", "Fri Sat Sun"), ("fri-mon", "Mon Fri Sat Sun"),
    ("0,3", "Wed Sun"), ("*/2", "Tue Thu Sat Sun"), ("*", "Mon Tue Wed Thu Fri Sat Sun"),
])
def test_cron_weekdays_count_from_sunday(weekday, days):
    trigger = cron_trigger(f"30 2 * * {weekday}")
    monday = datetime(2026, 1, 5, tzinfo=timezone.utc)
    runs = [trigger.get_next_fire_time(None, monday + timedelta(days=i)) for i in range(7)]
    found = [run.strftime("%a") for i, run in enumerate(runs) if run.date() == (monday + timedelta(days=i)).date()]
    assert " ".join(found) == days
    assert all((run.hour, run.minute) == (2, 30) for run in runs)


@pytest.mark.parametrize("expression", ["", "banana", "0 2 * *", "0 25 * * *", "0 2 * * 9", "0 2 * * x"])
def test_invalid_cron_is_refused(expression):
    with pytest.raises(ValueError):
        cron_trigger(expression)
