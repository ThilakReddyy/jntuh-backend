import json

from config.redisConnection import redisConnection
from config.settings import RESULT_NOT_FOUND_EXPIRY_TIME

RESULT_NOT_FOUND = {"status": "failure", "message": "Result Not found"}


def mark_result_not_found(roll_number: str):
    """Store "Result Not found" as the academic result, so the roll number is
    not queued again until the mark expires."""
    if redisConnection.client:
        redisConnection.client.set(
            f"{roll_number}Results",
            json.dumps(RESULT_NOT_FOUND),
            ex=RESULT_NOT_FOUND_EXPIRY_TIME,
        )


def is_result_not_found(data) -> bool:
    return isinstance(data, dict) and data.get("message") == RESULT_NOT_FOUND["message"]


def invalidate_all_cache(roll_number: str):
    roll_credits_checker_key = f"{roll_number}RequiredCredits"
    roll_backlogs_key = f"{roll_number}Backlogs"
    roll_all_key = f"{roll_number}ALL"
    roll_results_key = f"{roll_number}Results"

    if redisConnection.client:
        redisConnection.client.delete(roll_credits_checker_key)
        redisConnection.client.delete(roll_backlogs_key)
        redisConnection.client.delete(roll_all_key)
        redisConnection.client.delete(roll_results_key)
