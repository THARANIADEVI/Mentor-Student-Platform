from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from .config import settings

class Base(DeclarativeBase): pass
database_url = settings.database_url
if database_url.startswith("postgresql://"):
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {"prepare_threshold": None} if database_url.startswith("postgresql+psycopg://") else {}
engine = create_engine(database_url, pool_pre_ping=True, connect_args=connect_args)
DBSession = sessionmaker(bind=engine, expire_on_commit=False)
def get_db():
    db = DBSession()
    try: yield db
    finally: db.close()
