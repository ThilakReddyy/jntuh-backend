"""Academic result: a failed subject shows its real credits, and the semester and
total credits include them. SGPA, CGPA, grade points and backlogs do not change."""

import asyncio
import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from database.models import studentResultsModel
from service import getResultsService
from service.getResultsService import fill_failed_subject_credits


def mark(semester, code, grade, credits):
    return SimpleNamespace(
        semesterCode=semester,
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


def filled(marks):
    results = studentResultsModel(marks)
    before = copy.deepcopy(results)
    lookup = AsyncMock(
        side_effect=lambda codes: {c: PASSED_CREDITS[c] for c in codes if c in PASSED_CREDITS}
    )
    with patch.object(getResultsService, "get_subject_credits", lookup):
        asyncio.run(fill_failed_subject_credits(results))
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
    lookup.assert_awaited_once_with(["154AV", "154BG", "154XX"])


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
