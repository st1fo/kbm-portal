from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from app.db import Base
from app.models import AttendanceType, Holiday
from app.init_data import init_reference

def test_reference_initialization(tmp_path):
    engine=create_engine('sqlite:///'+str(tmp_path/'seed.db'))
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine)
    with factory() as db:
        init_reference(db);db.commit();init_reference(db);db.commit()
        assert db.scalar(select(func.count(AttendanceType.id)))==10
        assert db.get(Holiday,__import__('datetime').date(2026,11,17)) is None
