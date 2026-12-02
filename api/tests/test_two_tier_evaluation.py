from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.database as database
import app.seed as seed_module
from app.database import Base
from app.main import app
from app.models import LaptopModel, SourceEvidence
from app.rules import evaluate
from app.schemas import CheckRequest, SetupRequest
from app.seed import ACCESSORIES, LAPTOPS


@pytest.fixture(autouse=True)
def initialize_test_catalogue(tmp_path, monkeypatch):
    """Initialize an isolated SQLite schema and seed its catalogue for each test."""
    test_engine = create_engine(
        f"sqlite:///{tmp_path / 'catalogue.db'}",
        connect_args={"check_same_thread": False},
    )
    test_sessions = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", test_sessions)
    monkeypatch.setattr(seed_module, "SessionLocal", test_sessions)
    Base.metadata.create_all(bind=test_engine)
    seed_module.seed()
    yield
    test_engine.dispose()


def test_reseeding_preserves_admin_changes_and_restores_only_missing_devices():
    edited_id, missing_id = LAPTOPS[0]["id"], LAPTOPS[1]["id"]
    with seed_module.SessionLocal() as session:
        edited = session.get(LaptopModel, edited_id)
        edited.name = "Admin edit"
        edited.review_status = "needs_review"
        edited.evidence[0].review_status = "needs_review"
        kept_evidence_id = edited.evidence[0].id
        removed_evidence_id = edited.evidence[1].id
        session.delete(edited.evidence[1])
        session.add(
            SourceEvidence(
                id="admin-evidence",
                laptop_id=edited_id,
                capability_key="operating_system",
                source_title="Admin source",
                source_url="https://example.com/admin",
                excerpt="Added by an administrator.",
                checked_on=date(2026, 12, 1),
                review_status="verified",
            )
        )
        session.delete(session.get(LaptopModel, missing_id))
        session.commit()

    assert seed_module.seed() == 1

    with seed_module.SessionLocal() as session:
        edited = session.get(LaptopModel, edited_id)
        assert (edited.name, edited.review_status) == ("Admin edit", "needs_review")
        assert session.get(SourceEvidence, kept_evidence_id).review_status == "needs_review"
        assert session.get(SourceEvidence, removed_evidence_id) is None
        assert session.get(SourceEvidence, "admin-evidence") is not None
        restored = session.get(LaptopModel, missing_id)
        assert len(restored.evidence) == len(LAPTOPS[1]["evidence"])
    assert seed_module.seed() == 0


def test_verified_device_returns_verified_tier():
    client = TestClient(app)
    response = client.post(
        "/checks",
        json={
            "laptop_id": "lenovo-ideapad-slim-3-14irh10r",
            "accessory_id": "anker-nano-hub-7in1-a83d2",
            "setup": {
                "external_displays": 1,
                "resolution": "1920x1080",
                "refresh_rate_hz": 60,
                "laptop_charging": True,
            },
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["verdict"] == "compatible"
    assert data["evaluation_tier"] == "verified"
    assert "supported by the available specifications" in data["summary"]


def test_standard_protocol_profiles_return_theoretical_tier():
    client = TestClient(app)
    response = client.post(
        "/checks",
        json={
            "laptop_id": "protocol-thunderbolt-4-host",
            "accessory_id": "protocol-thunderbolt-4-dock",
            "setup": {
                "external_displays": 2,
                "resolution": "3840x2160",
                "refresh_rate_hz": 60,
                "laptop_charging": True,
            },
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["verdict"] in {"compatible", "compatible_with_limits"}
    assert data["evaluation_tier"] == "theoretical"
    assert "theoretically supported" in data["summary"]


def test_standard_protocol_macos_mst_evaluates_with_constraints():
    client = TestClient(app)
    response = client.post(
        "/checks",
        json={
            "laptop_id": "protocol-apple-silicon-base",
            "accessory_id": "protocol-usbc-dual-mst-dock",
            "setup": {
                "external_displays": 2,
                "resolution": "1920x1080",
                "refresh_rate_hz": 60,
                "laptop_charging": True,
                "display_topology": "extended",
            },
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["verdict"] == "incompatible"
    assert data["evaluation_tier"] == "theoretical"
    mst_check = next(c for c in data["requirements"] if c["name"] == "Display topology (MST)")
    assert mst_check["status"] == "failed"
    assert "macOS does not support DisplayPort Multi-Stream Transport" in mst_check["detail"]


def test_rule_evaluates_explicit_request_tier():
    laptop = next(e for e in LAPTOPS if e["id"] == "lenovo-ideapad-slim-3-14irh10r")
    accessory = next(e for e in ACCESSORIES if e["id"] == "anker-nano-hub-7in1-a83d2")

    from app.main import accessory_rule_record, laptop_rule_record
    from app.models import AccessoryModel, LaptopModel

    l_model = LaptopModel(
        **{
            k: v
            for k, v in laptop.items()
            if k not in {"source_title", "source_url", "excerpt", "evidence", "evidence_excerpts"}
        }
    )
    a_model = AccessoryModel(
        **{
            k: v
            for k, v in accessory.items()
            if k not in {"source_title", "source_url", "excerpt", "evidence", "evidence_excerpts"}
        }
    )

    req = CheckRequest(
        laptop_id=laptop["id"],
        accessory_id=accessory["id"],
        setup=SetupRequest(
            external_displays=1, resolution="1920x1080", refresh_rate_hz=60, laptop_charging=True
        ),
        evaluation_tier="theoretical",
    )
    result = evaluate(req, laptop_rule_record(l_model), accessory_rule_record(a_model))
    assert result["evaluation_tier"] == "theoretical"
    assert "theoretically supported" in result["summary"]
