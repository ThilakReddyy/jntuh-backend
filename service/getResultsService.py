import asyncio
import json
from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from config.redisConnection import redisConnection
from scrapers.serverChecker import check_valid_url_in_redis
from utils.helpers import isbpharmacyr22
from utils.caching import RESULT_NOT_FOUND, is_result_not_found
from utils.logger import database_logger, redis_logger
from config.settings import EXPIRY_TIME
from database.models import (
    calculateGPA,
    studentDetailsModel,
    studentResultsModel,
)
from database.operations import FAILED_GRADES, get_details, get_subject_credits
from messaging.publisher import publish_message


# The credits lookup must never slow down or break the academic result.
FILL_CREDITS_TIMEOUT = 1.0
# Lookups still running after the timeout. They are never cancelled: cancelling a
# Prisma query halfway can leave the client stuck for every later query. They
# finish in the background (and fill the Redis cache for the next request).
_running_lookups: set[asyncio.Task] = set()


def _lookup_finished(task: asyncio.Task) -> None:
    _running_lookups.discard(task)
    if not task.cancelled() and task.exception() is not None:
        database_logger.warning(
            f"Failed-subject credits lookup failed: {type(task.exception()).__name__}"
        )


async def fill_failed_subject_credits(results: dict, marks: list) -> None:
    """A failed subject ("F", "Ab", "-") is stored with 0 credits. Add the
    credits each subject is worth, failed or not, without changing any existing
    field, because the Android and iOS apps read `credits` as credits earned:

    - `maxCredits` on every subject: its credits, or for a failed subject the
      credits of a student who passed it.
    - `semesterMaxCredits` on every semester and `totalMaxCredits` on the
      result: the sums of `maxCredits`.
    - For a student with backlogs, `SGPAWithBacklogs` on each semester with
      backlogs and `CGPAWithBacklogs` on the result. A failed subject earns 0
      grade points, so these are grade points / max credits.

    `credits`, `semesterCredits`, semesterSGPA, CGPA, grade points and backlogs
    stay as they are. Only the academic result uses this.

    If the lookup fails or takes longer than FILL_CREDITS_TIMEOUT, or nobody has
    passed any of the failed subjects, the max credits equal the credits and
    there is no GPA with backlogs.
    """
    for semester in results["semesters"]:
        for subject in semester["subjects"]:
            subject["maxCredits"] = subject["credits"]
    filled = False
    if results["backlogs"]:
        failed = [
            subject
            for semester in results["semesters"]
            for subject in semester["subjects"]
            if str(subject["grades"]).strip() in FAILED_GRADES and not subject["credits"]
        ]
        filled = not failed or await _fill_credits(failed, marks)

    for semester in results["semesters"]:
        semester["semesterMaxCredits"] = float(
            sum(s["maxCredits"] for s in semester["subjects"])
        )
    results["totalMaxCredits"] = float(
        sum(s["semesterMaxCredits"] for s in results["semesters"])
    )
    if not filled:
        return

    for semester in results["semesters"]:
        if semester["failed"]:
            semester["SGPAWithBacklogs"] = calculateGPA(
                semester["semesterGrades"], semester["semesterMaxCredits"]
            )
    results["CGPAWithBacklogs"] = calculateGPA(
        results["grades"], results["totalMaxCredits"]
    )


async def _fill_credits(failed: list[dict], marks: list) -> bool:
    """Put the real credits into the failed subjects' maxCredits. False if
    nothing was filled."""
    failed_codes = {s["subjectCode"] for s in failed}
    subject_ids = {
        m.subject.subjectCode: m.subjectId
        for m in marks
        if m.subject and m.subject.subjectCode in failed_codes
    }
    lookup = asyncio.ensure_future(get_subject_credits(subject_ids))
    _running_lookups.add(lookup)
    lookup.add_done_callback(_lookup_finished)
    try:
        # shield: on timeout stop waiting, but let the query finish.
        credits = await asyncio.wait_for(
            asyncio.shield(lookup), timeout=FILL_CREDITS_TIMEOUT
        )
    except Exception as error:  # timeout, database or Redis error
        database_logger.warning(
            f"Failed-subject credits lookup skipped: {type(error).__name__}"
        )
        return False
    if not credits:
        return False
    for subject in failed:
        subject["maxCredits"] = credits.get(subject["subjectCode"], subject["credits"])
    return True


async def fetch_results(app: FastAPI, roll_number: str):
    """Return the CONSOLIDATED final mark sheet for a single student.

    For each subject the highest grade across all attempts (regular, supplementary,
    RCRV, Grace) is kept — so if a student failed the regular and cleared the
    supplementary, the supply grade wins. From that best-attempt set the response
    computes per-semester SGPA, semester credits, semester backlog count, an
    overall CGPA, total credits, and total backlogs. This is the right call for
    `What is this student's effective academic standing?`.

    For the raw per-attempt history use `fetch_all_results`; for only the still-
    failing subjects use `fetch_backlogs`. See `processResults` /
    `studentResultsModel` in database/models.py for the exact response shape.

    Caching: Redis key `<rollNo>Results` for `EXPIRY_TIME` seconds. The cached
    payload is augmented with a live `serverStatus` flag derived from
    `check_valid_url_in_redis` before returning. Falls back to a queued scrape
    via `publish_message` on cache+DB miss.
    """

    roll_results_key = f"{roll_number}Results"

    url = "."
    if redisConnection.client:
        cached_data = redisConnection.client.get(roll_results_key)
        url = check_valid_url_in_redis()

        if cached_data:
            data = json.loads(cached_data)
            if is_result_not_found(data):
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND, content=RESULT_NOT_FOUND
                )
            data["serverStatus"] = url != "."
            return data

    response = await get_details(roll_number)
    if response:
        student, marks = response
        results = studentResultsModel(marks, isbpharmacyr22(roll_number))
        await fill_failed_subject_credits(results, marks)
        result = {
            "details": studentDetailsModel(student),
            "results": results,
        }
        if redisConnection.client:
            redisConnection.client.set(
                roll_results_key, json.dumps(result), ex=EXPIRY_TIME
            )
        else:
            redis_logger.warning(f"Unable to connect to redis {roll_number}")

        result["serverStatus"] = url != "."

        await publish_message(app, roll_number)

        return JSONResponse(status_code=status.HTTP_200_OK, content=result)

    return await publish_message(app, roll_number)
