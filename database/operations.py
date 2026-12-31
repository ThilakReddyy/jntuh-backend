import asyncio
from datetime import datetime, timedelta
import json

from collections import defaultdict

from prisma.types import GraceMarksProofWhereInput, examcodesWhereInput
from prisma.errors import UniqueViolationError
from config.connection import prismaConnection
from config.redisConnection import redisConnection
from config.settings import RESULTS
from database.models import (
    APNSDeviceRegistrationPayload,
    PushSub,
    ResultDeviceSubscriptionPayload,
)
from utils.helpers import format_date
from utils.logger import database_logger


_apns_device_registration_lock = asyncio.Lock()


async def save_details(details):
    try:
        await prismaConnection.prisma.student.upsert(
            where={"rollNumber": details["rollNo"]},
            data={
                "create": {
                    "rollNumber": details["rollNo"],
                    "name": details["name"],
                    "collegeCode": details["collegeCode"],
                    "fatherName": details["fatherName"],
                },
                "update": {
                    "lastUpdated": datetime.now(),
                },
            },
        )

    except Exception as e:
        database_logger.error(f"Database error while inserting student data: {e}")


async def save_subject_and_marks(rollNumber, result, graceMarks=False):
    inserted_count = 0
    try:
        student = await prismaConnection.prisma.student.find_unique(
            where={"rollNumber": rollNumber},
        )
        if not student:
            database_logger.error(
                f"Database error while inserting student data: {rollNumber}"
            )
            return inserted_count

        student_id = student.id
        exam_code = result["examCode"]
        semester_code = result["semesterCode"]
        rcrv = result["rcrv"]
        subjects = result["subjects"]

        for subject in subjects:
            subject_record = await prismaConnection.prisma.subject.upsert(
                where={"subjectCode": subject["subjectCode"]},
                data={
                    "create": {
                        "subjectCode": subject["subjectCode"],
                        "subjectName": subject["subjectName"],
                    },
                    "update": {},
                },
            )
            await prismaConnection.prisma.subject.update_many(
                where={
                    "subjectCode": subject["subjectCode"],
                    "subjectName": "",
                },
                data={
                    "subjectName": subject["subjectName"],
                },
            )
            subject_id = subject_record.id
            mark_key = {
                "studentId": student_id,
                "semesterCode": semester_code,
                "examCode": exam_code,
                "subjectId": subject_id,
                "rcrv": rcrv,
                "graceMarks": graceMarks,
            }
            existing_mark = await prismaConnection.prisma.mark.find_unique(
                where={
                    "studentId_semesterCode_examCode_subjectId_rcrv_graceMarks": mark_key
                }
            )
            await prismaConnection.prisma.mark.upsert(
                where={
                    "studentId_semesterCode_examCode_subjectId_rcrv_graceMarks": mark_key
                },
                data={
                    "create": {
                        "studentId": student_id,
                        "subjectId": subject_id,
                        "semesterCode": semester_code,
                        "examCode": exam_code,
                        "internalMarks": subject["subjectInternal"],
                        "externalMarks": subject["subjectExternal"],
                        "totalMarks": subject["subjectTotal"],
                        "grades": subject["subjectGrade"],
                        "credits": float(subject["subjectCredits"]),
                        "rcrv": rcrv,
                    },
                    "update": {},
                },
            )
            if existing_mark is None:
                inserted_count += 1

    except Exception as e:
        database_logger.error(
            f"Database error while inserting student marks: {rollNumber}:{e}"
        )
    return inserted_count


async def save_exam_codes(results):
    try:
        exam_pairs = [
            (result["rcrv"], result["examCode"], result["date"]) for result in results
        ]
        existing_exams = await prismaConnection.prisma.examcodes.find_many(
            where={
                "OR": [
                    {"rcrv": pair[0], "examCode": pair[1], "date": pair[2]}
                    for pair in exam_pairs
                ]
            },
        )

        existing_pairs = {
            (exam.rcrv, exam.examCode, exam.date) for exam in existing_exams
        }

        new_exams = [
            exam
            for exam in results
            if (exam["rcrv"], exam["examCode"], exam["date"]) not in existing_pairs
        ]
        if new_exams:
            # Bulk insert only new records
            inserted_records = await prismaConnection.prisma.examcodes.create_many(
                data=new_exams
            )
            database_logger.info(f"Inserted {inserted_records} new records")
        else:
            database_logger.info("No new records to insert")
        return new_exams
    except Exception as e:
        database_logger.error(f"Database error while inserting exam_codes: {e}")


async def get_exam_codes_from_database(roll_number, rcrv=False):
    student = await prismaConnection.prisma.student.find_unique(
        where={"rollNumber": roll_number}
    )

    if not student:
        return set()

    # Fetch only the examCode field instead of all mark data
    marks = await prismaConnection.prisma.mark.find_many(
        where={"studentId": student.id, "rcrv": rcrv},
    )

    # Use a set comprehension for better performance
    return {mark.examCode for mark in marks}


async def save_to_database(results):
    details = results["details"]
    rollNo = details["rollNo"]
    results = results["results"]
    await save_details(details)
    inserted_count = 0
    for result in results:
        inserted_count += await save_subject_and_marks(rollNo, result)
    database_logger.info(f"Exam data and marks saved for student {rollNo}")
    return inserted_count


async def get_student_by_roll_number(roll_number: str):
    return await prismaConnection.prisma.student.find_unique(
        where={"rollNumber": roll_number}
    )


async def get_details(roll_number: str):
    student = await get_student_by_roll_number(roll_number)
    if student:
        marks = await prismaConnection.prisma.mark.find_many(
            where={"studentId": student.id},
            include={"subject": True},
            order=[
                {"semesterCode": "asc"},
                {"examCode": "asc"},
                {"rcrv": "asc"},
                {"graceMarks": "asc"},
            ],
        )
        return [student, marks]
    return None


# Grades that mean a subject was not passed. JNTUH stores 0 credits for them.
FAILED_GRADES = ["Ab", "-", "F"]
# A subject's credits never change, so they are cached for a week. "Nobody has
# passed it yet" is cached for an hour, because someone may pass it soon.
SUBJECT_CREDITS_EXPIRY = 7 * 24 * 60 * 60
NO_SUBJECT_CREDITS_EXPIRY = 60 * 60


async def get_subject_credits(subject_ids: dict[str, str]) -> dict[str, float]:
    """Credits of each subject (code -> subject id), from any student who passed it.

    Per subject, Redis key `subjectCredits:<code>` first, else one indexed query
    (mark_subjectId_idx):
        SELECT credits FROM mark WHERE "subjectId" = $1
          AND grades NOT IN ('Ab', '-', 'F') AND credits > 0 LIMIT 1
    Subjects are looked up one after another so this uses one pool connection.
    A subject nobody has passed is left out.
    """
    found: dict[str, float] = {}
    client = redisConnection.client
    for code, subject_id in sorted(subject_ids.items()):
        key = f"subjectCredits:{code}"
        if client:
            cached = client.get(key)
            if cached is not None:
                cached_credits = float(str(cached if not isinstance(cached, bytes) else cached.decode()))
                if cached_credits > 0:
                    found[code] = cached_credits
                continue
        passed = await prismaConnection.prisma.mark.find_first(
            where={
                "subjectId": subject_id,
                "grades": {"not_in": FAILED_GRADES},
                "credits": {"gt": 0},
            },
        )
        credits = float(passed.credits) if passed and passed.credits else 0.0
        if credits > 0:
            found[code] = credits
        if client:
            client.set(
                key,
                str(credits),
                ex=SUBJECT_CREDITS_EXPIRY if credits > 0 else NO_SUBJECT_CREDITS_EXPIRY,
            )
    return found


async def get_students_details(rollNumber: str, roll_number2: str):
    students = await prismaConnection.prisma.student.find_many(
        where={
            "OR": [
                {"rollNumber": {"startswith": rollNumber}},
                {"rollNumber": {"startswith": roll_number2}},
            ]
        },
        order=[{"rollNumber": "asc"}],
    )

    if not students:
        return None

    student_ids = [s.id for s in students]

    marks = await prismaConnection.prisma.mark.find_many(
        where={"studentId": {"in": student_ids}},
        order=[
            {"studentId": "asc"},
            {"semesterCode": "asc"},
            {"examCode": "asc"},
            {"rcrv": "asc"},
            {"graceMarks": "asc"},
        ],
        include={"subject": True},
    )

    marks_by_student = defaultdict(list)
    for mark in marks:
        marks_by_student[mark.studentId].append(mark)

    for student in students:
        student.marks = marks_by_student.get(student.id, [])

    return students


async def get_subscription_roll_number(roll_number: str):
    record = await prismaConnection.prisma.anonpushsubscription.find_first(
        where={"rollNumber": roll_number},
        order=[{"createdAt": "desc"}],
    )
    return record


async def get_all_subscriptions():
    record = await prismaConnection.prisma.anonpushsubscription.find_many()
    return record


async def get_notifications(
    page: int, regulation: str = "", degree: str = "", year: str = "", title: str = ""
):
    page_size = 10  # Adjust as needed
    skip = (page - 1) * page_size
    where_clause: examcodesWhereInput = {}
    if regulation:
        where_clause["regulation"] = regulation
    if degree:
        where_clause["degree"] = degree
    if year:
        where_clause["releaseDate"] = {
            "contains": str(year),  # Equivalent to SQL's LIKE '%year%'
            "mode": "insensitive",  # Optional: Makes it case-insensitive
        }
    if title:
        where_clause["title"] = {
            "contains": str(title),  # Equivalent to SQL's LIKE '%year%'
            "mode": "insensitive",  # Optional: Makes it case-insensitive
        }

    notifications = await prismaConnection.prisma.examcodes.find_many(
        where=where_clause,
        skip=skip,
        take=page_size,
        order={"releaseDate": "desc"},
    )
    results = []
    for notification in notifications:
        results.append(
            {
                "title": notification.title,
                "releaseDate": notification.releaseDate,
                "date": notification.date,
                "link": notification.link,
                "category": RESULTS,
            }
        )

    return results


async def get_exam_codes(degree, regulation):
    examCodesFromDb = await prismaConnection.prisma.examcodes.find_many(
        where={"degree": degree, "regulation": regulation},
        order=[{"semesterCode": "asc"}, {"examCode": "asc"}],
    )
    examCodes = {}
    for examcode in examCodesFromDb:
        if examcode.semesterCode not in examCodes:
            examCodes[examcode.semesterCode] = set()
        examCodes[examcode.semesterCode].add(examcode.examCode)

    for examCode in examCodes:
        examCodes[examCode] = list(examCodes[examCode])
        examCodes[examCode].sort()

    return examCodes


async def check_4_2_semester(rollNumber: str):
    student = await prismaConnection.prisma.student.find_unique(
        where={"rollNumber": rollNumber},
    )
    if student:
        marks = await prismaConnection.prisma.mark.find_first(
            where={"studentId": student.id, "semesterCode": "4-2"},
            include={"subject": True},
        )

        return marks
    return None


async def get_subscription_by_anon_key(anon_key: str):
    existing = await prismaConnection.prisma.anonpushsubscription.find_unique(
        where={"anonId": anon_key}
    )
    return existing


async def save_subscription_details(data: PushSub):
    subscription_str = json.dumps(data.subscription)

    return await prismaConnection.prisma.anonpushsubscription.upsert(
        where={"anonId": data.anon_id},
        data={
            "update": {
                "rollNumber": data.roll_number,
                "subscription": subscription_str,
            },
            "create": {
                "anonId": data.anon_id,
                "rollNumber": data.roll_number,
                "subscription": subscription_str,
            },
        },
    )


async def save_result_device_subscription(data: ResultDeviceSubscriptionPayload):
    return await prismaConnection.prisma.resultdevicesubscription.upsert(
        where={
            "deviceId_rollNumber": {
                "deviceId": data.deviceId,
                "rollNumber": data.rollNumber,
            }
        },
        data={
            "update": {
                "deviceToken": data.deviceToken,
                "platform": data.platform,
                "environment": data.environment,
            },
            "create": {
                "deviceId": data.deviceId,
                "deviceToken": data.deviceToken,
                "rollNumber": data.rollNumber,
                "platform": data.platform,
                "environment": data.environment,
            },
        },
    )


async def get_result_device_subscriptions(
    roll_number: str, platform: str | None = None
):
    where = {"rollNumber": roll_number}
    if platform:
        where["platform"] = platform
    return await prismaConnection.prisma.resultdevicesubscription.find_many(where=where)


async def delete_result_device_subscriptions(ids: list[str]):
    if not ids:
        return None
    return await prismaConnection.prisma.resultdevicesubscription.delete_many(
        where={"id": {"in": ids}}
    )


async def delete_result_device_subscriptions_for_device(device_id: str):
    return await prismaConnection.prisma.resultdevicesubscription.delete_many(
        where={"deviceId": device_id}
    )


async def save_apns_device(data: APNSDeviceRegistrationPayload):
    # APNs may deliver the same token callback more than once, and multiple app
    # sync triggers can consequently reach this endpoint together. Serialize
    # registrations in this process and retry a database-level race so the PUT
    # remains idempotent even when another worker inserts the token first.
    async with _apns_device_registration_lock:
        last_conflict = None
        for _ in range(3):
            token_owner = await prismaConnection.prisma.pushdevice.find_unique(
                where={"deviceToken": data.deviceToken}
            )
            if token_owner and token_owner.deviceId != data.deviceId:
                await delete_result_device_subscriptions_for_device(
                    token_owner.deviceId
                )
                await prismaConnection.prisma.pushdevice.delete_many(
                    where={"id": token_owner.id}
                )
            try:
                return await prismaConnection.prisma.pushdevice.upsert(
                    where={"deviceId": data.deviceId},
                    data={
                        "update": {
                            "deviceToken": data.deviceToken,
                            "environment": data.environment,
                        },
                        "create": {
                            "deviceId": data.deviceId,
                            "deviceToken": data.deviceToken,
                            "environment": data.environment,
                        },
                    },
                )
            except UniqueViolationError as error:
                last_conflict = error
        if last_conflict is not None:
            raise last_conflict
        raise RuntimeError("APNs device registration failed without a database result")


async def get_apns_devices():
    return await prismaConnection.prisma.pushdevice.find_many()


async def delete_apns_devices(ids: list[str]):
    if not ids:
        return None
    return await prismaConnection.prisma.pushdevice.delete_many(
        where={"id": {"in": ids}}
    )


async def delete_apns_device_for_device(device_id: str):
    return await prismaConnection.prisma.pushdevice.delete_many(
        where={"deviceId": device_id}
    )


async def save_grace_marks_proof(
    roll_number: str,
    s3_key: str,
    s3_url: str,
    filename: str,
    content_type: str,
    size: int,
):
    return await prismaConnection.prisma.gracemarksproof.create(
        data={
            "rollNumber": roll_number,
            "s3Key": s3_key,
            "s3Url": s3_url,
            "originalFilename": filename,
            "contentType": content_type,
            "fileSize": size,
        }
    )


async def get_latest_mark_for_subject(student_id: str, subject_id: str):
    return await prismaConnection.prisma.mark.find_first(
        where={"studentId": student_id, "subjectId": subject_id},
        order=[{"examCode": "desc"}],
    )


async def upsert_grace_mark(
    *,
    student_id: str,
    subject_id: str,
    semester_code: str,
    exam_code: str,
    internal_marks: str,
    external_marks: str,
    total_marks: str,
    grades: str,
    credits: float,
):
    return await prismaConnection.prisma.mark.upsert(
        where={
            "studentId_semesterCode_examCode_subjectId_rcrv_graceMarks": {
                "studentId": student_id,
                "semesterCode": semester_code,
                "examCode": exam_code,
                "subjectId": subject_id,
                "rcrv": False,
                "graceMarks": True,
            }
        },
        data={
            "create": {
                "studentId": student_id,
                "subjectId": subject_id,
                "semesterCode": semester_code,
                "examCode": exam_code,
                "internalMarks": internal_marks,
                "externalMarks": external_marks,
                "totalMarks": total_marks,
                "grades": grades,
                "credits": credits,
                "rcrv": False,
                "graceMarks": True,
            },
            "update": {
                "internalMarks": internal_marks,
                "externalMarks": external_marks,
                "totalMarks": total_marks,
                "grades": grades,
                "credits": credits,
            },
        },
    )


async def get_pending_grace_marks_proofs():
    where: GraceMarksProofWhereInput = {"status": "pending"}
    return await prismaConnection.prisma.gracemarksproof.find_many(
        where=where,
        order=[{"uploadedAt": "asc"}],
        take=10,
    )


async def list_grace_marks_proofs(limit: int, offset: int, status: str | None):
    where: GraceMarksProofWhereInput = {}
    if status:
        where["status"] = status

    rows = await prismaConnection.prisma.gracemarksproof.find_many(
        where=where,
        order=[{"uploadedAt": "desc"}],
        skip=offset,
        take=limit,
    )
    total = await prismaConnection.prisma.gracemarksproof.count(where=where)
    return rows, total


async def get_grace_marks_proof_by_id(proof_id: str):
    return await prismaConnection.prisma.gracemarksproof.find_unique(
        where={"id": proof_id},
    )


async def update_grace_marks_proof_status(proof_id: str, new_status: str):
    return await prismaConnection.prisma.gracemarksproof.update(
        where={"id": proof_id},
        data={"status": new_status},
    )


async def get_latest_notifications():
    today = datetime.utcnow()
    one_weeks_ago = today - timedelta(days=7)

    exams = await prismaConnection.prisma.examcodes.find_many(
        where={
            "releaseDate": {
                "gte": format_date(one_weeks_ago),
                "lte": format_date(today),
            }
        },
        order={"releaseDate": "desc"},
    )
    results = []
    for notification in exams:
        results.append(
            {
                "title": notification.title,
                "releaseDate": notification.releaseDate,
                "date": notification.date,
                "link": notification.link,
                "category": "result",
            }
        )
    return results
