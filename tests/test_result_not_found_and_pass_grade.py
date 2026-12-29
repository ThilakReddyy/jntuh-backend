import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.responses import JSONResponse

from config.redisConnection import redisConnection
from database.models import studentBacklogs, studentResultsModel
from messaging import consumer
from service import getResultsService
from utils import caching
from utils.helpers import getGradeValue, ismtech


def mark(semester, code, grade, credits):
    return SimpleNamespace(
        semesterCode=semester,
        subject=SimpleNamespace(subjectCode=code, subjectName=code),
        internalMarks=80,
        externalMarks=0,
        totalMarks=80,
        grades=grade,
        credits=credits,
    )


MTECH_MARKS: Any = [
    mark("1-1", "AUDIT1", "P", 0),
    mark("1-1", "CORE1", "A", 3),
    mark("1-2", "AUDIT2", "P", 0),
    mark("1-2", "CORE2", "O", 3),
]


# M.Tech grade P


def test_p_is_worth_5_points_only_for_mtech():
    assert getGradeValue("P", False, mtech=True) == 5
    assert getGradeValue("P", False) == 0
    assert getGradeValue("F", False, mtech=True) == 0
    assert ismtech("24QT1D0704")
    assert not ismtech("18E51A0479")


def test_passed_audit_courses_are_not_mtech_backlogs():
    results = studentResultsModel(MTECH_MARKS, False, mtech=True)

    assert results["backlogs"] == 0
    assert [s["backlogs"] for s in results["semesters"]] == [0, 0]
    assert results["CGPA"] == "9.00"  # (8*3 + 10*3) / 6; 0-credit P adds nothing
    assert studentBacklogs(MTECH_MARKS, False, mtech=True)["totalBacklogs"] == 0


def test_a_failed_mtech_subject_is_still_a_backlog():
    marks: Any = [*MTECH_MARKS, mark("1-2", "CORE3", "F", 3)]
    backlogs = studentBacklogs(marks, False, mtech=True)

    assert backlogs["totalBacklogs"] == 1
    assert [s["subjectCode"] for s in backlogs["semesters"][0]["subjects"]] == ["CORE3"]


def test_other_degrees_keep_their_grading():
    results = studentResultsModel(MTECH_MARKS, False)

    assert results["backlogs"] == 2
    assert results["CGPA"] == 0.0


# Result Not found


class FakeScraper:
    def __init__(self, not_found):
        self.not_found = not_found

    async def run(self):
        return None


def run_process_message(not_found, stored_student):
    with (
        patch.object(consumer, "check_url", return_value="http://results"),
        patch.object(consumer, "get_exam_codes_from_database", AsyncMock(return_value=[])),
        patch.object(consumer, "ResultScraper", lambda *args: FakeScraper(not_found)),
        patch.object(consumer, "get_details", AsyncMock(return_value=stored_student)),
        patch.object(consumer, "mark_result_not_found") as mark_not_found,
    ):
        found = asyncio.run(consumer.process_message("99XX1A0001"))
    return found, mark_not_found


def test_no_data_and_nothing_stored_marks_result_not_found():
    found, mark_not_found = run_process_message(not_found=True, stored_student=None)

    assert found is False
    mark_not_found.assert_called_once_with("99XX1A0001")


def test_a_failed_scrape_is_not_marked_not_found():
    _, mark_not_found = run_process_message(not_found=False, stored_student=None)

    mark_not_found.assert_not_called()


def test_a_stored_student_is_not_marked_not_found():
    _, mark_not_found = run_process_message(not_found=True, stored_student=["student", []])

    mark_not_found.assert_not_called()


def test_result_not_found_is_stored_for_an_hour():
    client = MagicMock()
    with patch.object(redisConnection, "client", client):
        caching.mark_result_not_found("99XX1A0001")

    client.set.assert_called_once_with(
        "99XX1A0001Results",
        json.dumps({"status": "failure", "message": "Result Not found"}),
        ex=3600,
    )


def test_academic_result_answers_404_while_marked_not_found():
    client = MagicMock()
    client.get.return_value = json.dumps(caching.RESULT_NOT_FOUND)
    with (
        patch.object(redisConnection, "client", client),
        patch.object(getResultsService, "check_valid_url_in_redis", return_value="http://results"),
        patch.object(getResultsService, "publish_message", AsyncMock()) as publish,
    ):
        response = cast(
            JSONResponse,
            asyncio.run(getResultsService.fetch_results(MagicMock(), "99XX1A0001")),
        )

    assert response.status_code == 404
    assert json.loads(bytes(response.body)) == {"status": "failure", "message": "Result Not found"}
    publish.assert_not_called()


def scraper_after_run(failed_codes):
    from scrapers.resultScraper import ResultScraper

    scraper = ResultScraper("99XX1A0001", [], [], "http://results")

    async def scrape(codes=None):
        scraper.failed_exam_codes = list(failed_codes)

    with patch.object(scraper, "scrape_all_results", scrape):
        result = asyncio.run(scraper.run())
    return scraper, result


def test_scraper_flags_not_found_only_when_jntuh_has_no_data():
    scraper, result = scraper_after_run(failed_codes=[])
    assert result is None and scraper.not_found is True

    scraper, result = scraper_after_run(failed_codes=["1234"])
    assert result is None and scraper.not_found is False
