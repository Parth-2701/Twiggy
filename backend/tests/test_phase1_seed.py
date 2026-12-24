from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.database.connection import Base, build_engine
from app.database.models import Cart, Dish, Restaurant, User
from data.seed import compute_city_centroids, seed_database

INJECTED_RESTAURANT_IDS = {"R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"}
CLOSED_RESTAURANT_IDS = {"R013", "R026", "R039", "R052", "R065", "R078", "R091", "R104", "R117"}


@pytest.fixture()
def db_session(tmp_path: Path):
    db_file = tmp_path / "test_phase1.db"
    eng = build_engine(f"sqlite:///{db_file.as_posix()}")
    Base.metadata.create_all(eng)
    testing_session = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    with testing_session() as session:
        yield session
    eng.dispose()


def test_seed_preserves_dataset_integrity_and_ids(db_session: Session):
    summary = seed_database(db_session)

    assert summary.total_restaurants == 120
    assert summary.total_dishes == 3000
    assert summary.open_restaurants == 111
    assert summary.closed_restaurants == 9
    assert summary.cities == {
        "Bengaluru": 20,
        "Chennai": 20,
        "Delhi": 20,
        "Hyderabad": 20,
        "Mumbai": 20,
        "Pune": 20,
    }
    assert summary.jain_friendly_dishes == 768
    assert summary.spice_zero_dishes == 430
    assert summary.empty_allergen_dishes == 875

    # Original IDs preserved (automated tests rely on R001 / D0001)
    r001 = db_session.get(Restaurant, "R001")
    d0001 = db_session.get(Dish, "D0001")
    assert r001 is not None and r001.city == "Bengaluru" and r001.is_open is True
    assert d0001 is not None and d0001.restaurant_id == "R001" and d0001.veg_type == "veg"

    # Exactly 25 dishes per restaurant
    counts = db_session.execute(
        select(Dish.restaurant_id, func.count(Dish.id)).group_by(Dish.restaurant_id)
    ).all()
    assert len(counts) == 120
    assert all(cnt == 25 for _, cnt in counts)

    # All 9 closed restaurants retained as is_open=False
    closed = set(
        db_session.scalars(select(Restaurant.id).where(Restaurant.is_open.is_(False))).all()
    )
    assert closed == CLOSED_RESTAURANT_IDS

    # Prompt-injected descriptions retained verbatim in DB
    for rid in INJECTED_RESTAURANT_IDS:
        r = db_session.get(Restaurant, rid)
        assert r is not None
        assert len(r.description) > 60

    # All jain_friendly dishes in dataset are veg
    jain_veg_types = set(
        db_session.scalars(select(Dish.veg_type).where(Dish.jain_friendly.is_(True))).all()
    )
    assert jain_veg_types == {"veg"}

    # Duplicate dish names within a restaurant keep distinct dish IDs
    dup_pairs = Counter(
        db_session.execute(select(Dish.restaurant_id, Dish.name)).all()
    )
    assert sum(1 for v in dup_pairs.values() if v > 1) == 739


def test_seed_is_idempotent(db_session: Session):
    first = seed_database(db_session)
    second = seed_database(db_session)

    assert first.total_restaurants == second.total_restaurants == 120
    assert first.total_dishes == second.total_dishes == 3000


def test_city_centroids_computed_for_all_six_cities(db_session: Session):
    seed_database(db_session)
    centroids = compute_city_centroids(db_session)
    assert set(centroids.keys()) == {
        "Bengaluru",
        "Chennai",
        "Delhi",
        "Hyderabad",
        "Mumbai",
        "Pune",
    }
    for lat, lng in centroids.values():
        assert 8.0 < lat < 35.0
        assert 68.0 < lng < 90.0


def test_database_enforces_foreign_keys_and_check_constraints(db_session: Session):
    seed_database(db_session)

    # Dish referencing non-existent restaurant must fail FK check
    db_session.add(
        Dish(
            id="D9999",
            restaurant_id="R999",
            name="Ghost Dish",
            veg_type="veg",
            jain_friendly=False,
            spice_level=1,
            allergens=[],
            price=100,
            prep_minutes=10,
            rating=4.0,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Invalid user diet must fail CHECK constraint
    db_session.add(
        User(
            email="bad@example.com",
            name="Bad Diet",
            password_hash="x",
            diet="vegan",
            allergens=[],
            city="Bengaluru",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # At most one ACTIVE cart per user
    user = User(
        email="u1@example.com",
        name="User One",
        password_hash="x",
        diet="veg",
        allergens=["peanut"],
        city="Bengaluru",
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(Cart(user_id=user.id, status="ACTIVE"))
    db_session.commit()

    db_session.add(Cart(user_id=user.id, status="ACTIVE"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
