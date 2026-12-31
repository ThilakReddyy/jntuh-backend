"""Academic result: a failed subject shows its real credits, and the semester and
total credits include them. SGPA, CGPA, grade points and backlogs do not change."""

import asyncio
import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from database import operations
from database.models import calculateGPA, studentResultsModel
from service import getResultsService
from service.getResultsService import fill_failed_subject_credits


def mark(semester, code, grade, credits):
    return SimpleNamespace(
        semesterCode=semester,
        subjectId=f"id-{code}",
        subject=SimpleNamespace(subjectCode=code, subjectName=code),
        internalMarks=20,
        externalMarks=30,
        totalMarks=50,
        grades=grade,
        credits=credits,
    )


# Like 18E51A0473's 2-2: two subjects failed and stored with 0 credits.
WITH_BACKLOGS: Any = [
    mark("1-1", "151AA", "C", 4.0),
    mark("1-1", "151AD", "B", 3.0),
    mark("2-2", "154AC", "B", 4.0),
    mark("2-2", "154AV", "F", 0.0),
    mark("2-2", "154BG", "Ab", 0.0),
    mark("2-2", "154XX", "-", 0.0),
]
# Like 18E51A0479: nothing failed.
ALL_PASSED: Any = [
    mark("1-1", "151AA", "C", 4.0),
    mark("2-2", "154AV", "C", 3.0),
    mark("2-2", "15428", "A+", 0.0),  # a 0-credit course that was passed
]
# What passing students have for each subject. Nobody has passed 154XX.
PASSED_CREDITS = {"154AV": 3.0, "154BG": 4.0}


def passed_credits(subject_ids):
    return {c: PASSED_CREDITS[c] for c in subject_ids if c in PASSED_CREDITS}


def filled(marks, lookup=None):
    results = studentResultsModel(marks)
    before = copy.deepcopy(results)
    lookup = lookup or AsyncMock(side_effect=passed_credits)
    with patch.object(getResultsService, "get_subject_credits", lookup):
        asyncio.run(fill_failed_subject_credits(results, marks))
    return before, results, lookup


def semester(results, name):
    return next(s for s in results["semesters"] if s["semester"] == name)


def credits_of(results, code):
    return next(
        sub["credits"]
        for s in results["semesters"]
        for sub in s["subjects"]
        if sub["subjectCode"] == code
    )


def test_failed_subjects_get_the_credits_of_a_passing_student():
    _, after, lookup = filled(WITH_BACKLOGS)
    assert credits_of(after, "154AV") == 3.0  # F
    assert credits_of(after, "154BG") == 4.0  # Ab
    lookup.assert_awaited_once_with(
        {"154AV": "id-154AV", "154BG": "id-154BG", "154XX": "id-154XX"}
    )


def test_a_subject_nobody_passed_stays_at_zero():
    _, after, _ = filled(WITH_BACKLOGS)
    assert credits_of(after, "154XX") == 0.0  # "-"


def test_semester_and_total_credits_include_the_filled_in_credits():
    before, after, _ = filled(WITH_BACKLOGS)
    assert semester(before, "2-2")["semesterCredits"] == 4.0
    assert semester(after, "2-2")["semesterCredits"] == 11.0
    assert semester(after, "1-1") == semester(before, "1-1")
    assert after["credits"] == before["credits"] + 7.0


def test_sgpa_cgpa_grades_and_backlogs_do_not_change():
    before, after, _ = filled(WITH_BACKLOGS)
    for key in ("CGPA", "backlogs", "grades"):
        assert after[key] == before[key]
    for b, a in zip(before["semesters"], after["semesters"]):
        for key in ("semesterSGPA", "semesterGrades", "backlogs", "failed"):
            assert a[key] == b[key]


def test_gpa_with_backlogs_is_added_with_the_filled_in_credits():
    before, after, _ = filled(WITH_BACKLOGS)
    assert after["CGPAWithBacklogs"] == calculateGPA(after["grades"], after["credits"])
    two_two = semester(after, "2-2")
    assert two_two["SGPAWithBacklogs"] == calculateGPA(two_two["semesterGrades"], 11.0)
    # Only semesters with backlogs get it.
    assert "SGPAWithBacklogs" not in semester(after, "1-1")


def test_nobody_passed_any_failed_subject_leaves_the_result_unchanged():
    before, after, _ = filled(WITH_BACKLOGS, AsyncMock(return_value={}))
    assert after == before


def test_a_student_with_no_backlogs_is_not_changed_at_all():
    before, after, lookup = filled(ALL_PASSED)
    assert after == before
    lookup.assert_not_awaited()


def test_only_the_academic_result_fills_in_credits():
    import inspect

    from service import (
        getAllResultService,
        getBacklogsService,
        getClassResults,
        getRequiredCreditsService,
        getResultContrastService,
    )

    for module in (
        getAllResultService,
        getBacklogsService,
        getClassResults,
        getRequiredCreditsService,
        getResultContrastService,
    ):
        assert "fill_failed_subject_credits" not in inspect.getsource(module)


def test_a_slow_lookup_leaves_the_result_unchanged():
    async def slow(_subject_ids):
        await asyncio.sleep(5)
        return PASSED_CREDITS

    with patch.object(getResultsService, "FILL_CREDITS_TIMEOUT", 0.05):
        before, after, _ = filled(WITH_BACKLOGS, AsyncMock(side_effect=slow))
    assert after == before


def test_a_slow_lookup_is_not_cancelled():
    # Cancelling a Prisma query halfway can leave the client stuck, so a slow
    # lookup keeps running after the request has stopped waiting for it.
    finished = []

    async def slow(_subject_ids):
        await asyncio.sleep(0.2)
        finished.append(True)
        return PASSED_CREDITS

    async def scenario():
        results = studentResultsModel(WITH_BACKLOGS)
        before = copy.deepcopy(results)
        with (
            patch.object(getResultsService, "FILL_CREDITS_TIMEOUT", 0.05),
            patch.object(getResultsService, "get_subject_credits", AsyncMock(side_effect=slow)),
        ):
            await fill_failed_subject_credits(results, WITH_BACKLOGS)
            assert results == before
            await asyncio.sleep(0.3)
        return results, before

    results, before = asyncio.run(scenario())
    assert finished == [True]
    assert results == before  # the late answer is not applied to an old response


def test_a_failing_lookup_leaves_the_result_unchanged():
    error = AsyncMock(side_effect=RuntimeError("pool timeout"))
    before, after, _ = filled(WITH_BACKLOGS, error)
    assert after == before


class FakeRedis:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.expiry: dict[str, int | None] = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self.data[key] = value
        self.expiry[key] = ex


def run_lookup(subject_ids, redis, rows):
    """rows: subject id -> credits of a passing student (missing = nobody passed)."""
    queried = []

    async def find_first(where):
        queried.append(where)
        credits = rows.get(where["subjectId"])
        return SimpleNamespace(credits=credits) if credits else None

    prisma = SimpleNamespace(mark=SimpleNamespace(find_first=find_first))
    with (
        patch.object(operations.prismaConnection, "prisma", prisma),
        patch.object(operations.redisConnection, "client", redis),
    ):
        found = asyncio.run(operations.get_subject_credits(subject_ids))
    return found, queried


def test_lookup_queries_by_subject_id_and_caches_the_credits():
    redis = FakeRedis()
    found, queried = run_lookup(
        {"154AV": "id-154AV", "154XX": "id-154XX"}, redis, {"id-154AV": 3.0}
    )
    assert found == {"154AV": 3.0}
    assert queried[0] == {
        "subjectId": "id-154AV",
        "grades": {"not_in": ["Ab", "-", "F"]},
        "credits": {"gt": 0},
    }
    assert redis.data == {"subjectCredits:154AV": "3.0", "subjectCredits:154XX": "0.0"}
    assert redis.expiry["subjectCredits:154AV"] == operations.SUBJECT_CREDITS_EXPIRY
    assert redis.expiry["subjectCredits:154XX"] == operations.NO_SUBJECT_CREDITS_EXPIRY


def test_cached_credits_skip_the_database():
    redis = FakeRedis({"subjectCredits:154AV": "3.0", "subjectCredits:154XX": "0.0"})
    found, queried = run_lookup(
        {"154AV": "id-154AV", "154XX": "id-154XX"}, redis, {"id-154AV": 9.0}
    )
    assert found == {"154AV": 3.0}
    assert queried == []


def test_schema_keeps_the_subject_index():
    # The container runs `prisma db push` on start, which drops indexes that are
    # not in the schema. mark_subjectId_idx was built by hand in production.
    from pathlib import Path

    schema = Path(__file__).resolve().parents[1] / "prisma" / "schema.prisma"
    mark_model = schema.read_text().split("model mark {")[1].split("}")[0]
    assert "@@index([subjectId])" in mark_model
