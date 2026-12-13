from fastapi import HTTPException, status

from database.models import StudentDetails, studentDetailsModel
from database.operations import get_student_by_roll_number


async def verify_roll_number(roll_number: str) -> StudentDetails:
    student = await get_student_by_roll_number(roll_number)
    if student is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Student not found"
        )

    return studentDetailsModel(student)
