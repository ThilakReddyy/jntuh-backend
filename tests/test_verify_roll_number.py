from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from api import routes
from config import apiHeaderGuard
from database import operations


URL = "/api/verifyRollNumber"


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    monkeypatch.setattr(routes, "router", APIRouter())
    monkeypatch.setattr(apiHeaderGuard, "API_ACCESS_KEY", "secret")
    app.add_middleware(apiHeaderGuard.ApiKeyHeaderMiddleware)
    app.include_router(routes.create_routes(app))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def lookup(monkeypatch):
    find_unique = AsyncMock(return_value=None)
    prisma = SimpleNamespace(student=SimpleNamespace(find_unique=find_unique))
    monkeypatch.setattr(operations.prismaConnection, "prisma", prisma)
    return find_unique


def test_public_verification(client, lookup):
    lookup.return_value = SimpleNamespace(
        rollNumber="22XX1A0401",
        name="Test Student",
        fatherName="Test Parent",
        collegeCode="XX",
        id="internal",
    )
    response = client.get(URL, params={"rollNumber": "22xx1a0401"})
    assert response.status_code == 200
    assert response.json() == {
        "rollNumber": "22XX1A0401",
        "name": "Test Student",
        "fatherName": "Test Parent",
        "collegeCode": "XX",
        "branch": "Electronics & Communication Engineering",
    }
    lookup.assert_awaited_once_with(where={"rollNumber": "22XX1A0401"})


@pytest.mark.parametrize(
    "value", [None, "", "22XX1A040", "22XX1A04011", "22XX1A04@1", "22XX1A04 1"]
)
def test_invalid_roll_number(client, lookup, value):
    params = {} if value is None else {"rollNumber": value}
    assert client.get(URL, params=params).status_code == 422
    lookup.assert_not_awaited()


def test_missing_student(client, lookup):
    response = client.get(URL, params={"rollNumber": "22XX1A0401"})
    assert response.status_code == 404
    assert response.json() == {"detail": "Student not found"}


def test_api_key_exemption_is_scoped(client):
    assert client.get("/api/getAllResult").status_code == 403
    assert client.get(URL + "Other").status_code == 403
    assert client.post(URL).status_code == 403
    assert client.app.openapi()["paths"][URL]["get"]["security"] == []
