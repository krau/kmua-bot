import sqlalchemy
from sqlalchemy import BigInteger, CheckConstraint, Integer, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm.attributes import flag_modified

from kmua.config import runtime_config
from kmua.logger import logger

from .db import engine, with_session, with_tx
from .models import Base, UserConfig, UserData
from .user import user_config_lock


def affection_bucket(x: int) -> int:
    """Strictly monotonic, mirror-symmetric bucketing identical in Python and PG.

    `0` occupies bucket `0` exclusively so `SUM(cnt)` equals total users (for
    panel stats) while active-user percentile queries simply exclude bucket `0`.
    """
    if x == 0:
        return 0
    sign = 1 if x > 0 else -1
    ax = abs(x)
    if ax < 200:
        mag = 1 + (ax - 1) // 2
    elif ax < 500:
        mag = 101 + (ax - 200) // 5
    elif ax < 1000:
        mag = 161 + (ax - 500) // 10
    elif ax < 2000:
        mag = 211 + (ax - 1000) // 20
    else:
        mag = 261 + (ax - 2000) // 50
    return sign * mag


class AffectionHistogram(Base):
    __tablename__ = "affection_histogram"

    bucket: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=False,
    )
    cnt: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
    )

    __table_args__ = (
        CheckConstraint("cnt >= 0", name="ck_affection_histogram_cnt_non_negative"),
    )

    def __repr__(self) -> str:
        return f"<AffectionHistogram(bucket={self.bucket}, cnt={self.cnt})>"


@with_session
async def _get_affection_percentile_fast(
    affection: int,
    session: AsyncSession | None = None,
) -> float:
    assert session is not None

    bucket = affection_bucket(affection)

    # Single scan over the tiny ~350-row histogram table, excluding bucket 0
    # (untouched 0-affection users) so active users aren't crushed to 0.1%/99.9%.
    row = (
        await session.execute(
            sqlalchemy.select(
                sqlalchemy.func.coalesce(
                    sqlalchemy.func.sum(
                        sqlalchemy.case(
                            (AffectionHistogram.bucket < bucket, AffectionHistogram.cnt),
                            else_=0,
                        )
                    ),
                    0,
                ),
                sqlalchemy.func.coalesce(
                    sqlalchemy.func.sum(
                        sqlalchemy.case(
                            (AffectionHistogram.bucket == bucket, AffectionHistogram.cnt),
                            else_=0,
                        )
                    ),
                    0,
                ),
                sqlalchemy.func.coalesce(sqlalchemy.func.sum(AffectionHistogram.cnt), 0),
            ).where(AffectionHistogram.bucket != 0)
        )
    ).one()
    sum_before, bucket_cnt, active_total = (
        int(row[0] or 0),
        int(row[1] or 0),
        int(row[2] or 0),
    )

    if active_total <= 0:
        return 0.5
    if bucket == 0:
        return min(1.0, max(0.0, float(sum_before) / active_total))

    return min(1.0, max(0.0, (float(sum_before) + bucket_cnt * 0.5) / active_total))


@with_session
async def _get_affection_percentile_fallback(
    affection: int,
    session: AsyncSession | None = None,
) -> float:
    assert session is not None

    if runtime_config.db_is_sqlite:
        stmt = text("""
            SELECT
                CAST(SUM(CASE WHEN COALESCE(CAST(json_extract(config, '$.affection') AS INTEGER), 0) < :affection THEN 1 ELSE 0 END) AS REAL)
                + 0.5 * CAST(SUM(CASE WHEN COALESCE(CAST(json_extract(config, '$.affection') AS INTEGER), 0) = :affection THEN 1 ELSE 0 END) AS REAL),
                COUNT(*)
            FROM user_data
            WHERE COALESCE(CAST(json_extract(config, '$.affection') AS INTEGER), 0) != 0
        """)
    elif runtime_config.db_is_mysql:
        stmt = text("""
            SELECT
                SUM(CASE WHEN COALESCE(CAST(JSON_EXTRACT(config, '$.affection') AS SIGNED), 0) < :affection THEN 1 ELSE 0 END)
                + 0.5 * SUM(CASE WHEN COALESCE(CAST(JSON_EXTRACT(config, '$.affection') AS SIGNED), 0) = :affection THEN 1 ELSE 0 END),
                COUNT(*)
            FROM user_data
            WHERE COALESCE(CAST(JSON_EXTRACT(config, '$.affection') AS SIGNED), 0) != 0
        """)
    else:
        stmt = text("""
            SELECT
                (COUNT(*) FILTER (WHERE COALESCE((config->>'affection')::int, 0) < :affection))::float
                + 0.5 * (COUNT(*) FILTER (WHERE COALESCE((config->>'affection')::int, 0) = :affection))::float,
                COUNT(*)
            FROM user_data
            WHERE COALESCE((config->>'affection')::int, 0) != 0
        """)

    row = (await session.execute(stmt, {"affection": affection})).one()
    weighted, active_total = float(row[0] or 0.0), int(row[1] or 0)
    if active_total <= 0:
        return 0.5
    return min(1.0, max(0.0, weighted / active_total))


@with_session
async def get_affection_percentile(
    affection: int,
    use_histogram: bool = True,
    session: AsyncSession | None = None,
) -> float:
    return (
        await _get_affection_percentile_fast(affection, session=session)
        if use_histogram
        else await _get_affection_percentile_fallback(affection, session=session)
    )


@with_tx
async def rebuild_histogram(session: AsyncSession | None = None) -> int:
    assert session is not None
    logger.info("Rebuilding affection histogram...")

    if runtime_config.db_is_postgres:
        await session.execute(
            text("ALTER TABLE user_data DISABLE TRIGGER trg_update_affection_histogram")
        )

    await session.execute(sqlalchemy.delete(AffectionHistogram))

    if runtime_config.db_is_postgres:
        # Aggregate directly in PostgreSQL instead of streaming millions of rows into Python.
        await session.execute(
            text("""
                INSERT INTO affection_histogram(bucket, cnt)
                SELECT affection_bucket(COALESCE((config->>'affection')::int, 0)), COUNT(*)
                FROM user_data
                GROUP BY 1
            """)
        )
        bucket_num = int(
            (
                await session.execute(
                    sqlalchemy.select(sqlalchemy.func.count()).select_from(
                        AffectionHistogram
                    )
                )
            ).scalar()
            or 0
        )
        await session.execute(
            text("ALTER TABLE user_data ENABLE TRIGGER trg_update_affection_histogram")
        )
        logger.info(f"Histogram rebuilt in PostgreSQL ({bucket_num} buckets)")
        return bucket_num

    result = await session.execute(sqlalchemy.select(UserData.config))

    bucket_counts: dict[int, int] = {}

    for (config,) in result:
        cfg = UserConfig.from_dict(config)
        b = affection_bucket(cfg.affection)
        bucket_counts[b] = bucket_counts.get(b, 0) + 1

    for bucket, cnt in bucket_counts.items():
        session.add(AffectionHistogram(bucket=bucket, cnt=cnt))

    logger.info("Histogram rebuilt")
    return len(bucket_counts)


async def install_postgres_trigger() -> None:
    if not runtime_config.db_is_postgres:
        return

    async with engine.begin() as conn:
        await conn.execute(
            text("""
        CREATE OR REPLACE FUNCTION affection_bucket(x INT)
        RETURNS INT IMMUTABLE AS $$
        DECLARE
            ax INT;
            mag INT;
        BEGIN
            IF x = 0 THEN RETURN 0; END IF;
            ax := ABS(x);
            IF ax < 200 THEN mag := 1 + (ax - 1) / 2;
            ELSIF ax < 500 THEN mag := 101 + (ax - 200) / 5;
            ELSIF ax < 1000 THEN mag := 161 + (ax - 500) / 10;
            ELSIF ax < 2000 THEN mag := 211 + (ax - 1000) / 20;
            ELSE mag := 261 + (ax - 2000) / 50;
            END IF;
            IF x < 0 THEN RETURN -mag; ELSE RETURN mag; END IF;
        END;
        $$ LANGUAGE plpgsql;
        """)
        )

        await conn.execute(
            text("""
CREATE OR REPLACE FUNCTION update_affection_histogram()
RETURNS trigger AS $$
DECLARE
    old_aff INT;
    new_aff INT;
    old_bucket INT;
    new_bucket INT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        new_aff := COALESCE((NEW.config->>'affection')::int, 0);
        new_bucket := affection_bucket(new_aff);

        INSERT INTO affection_histogram(bucket, cnt)
        VALUES (new_bucket, 1)
        ON CONFLICT (bucket)
        DO UPDATE SET cnt = affection_histogram.cnt + 1;

        RETURN NEW;
    END IF;

    IF TG_OP = 'DELETE' THEN
        old_aff := COALESCE((OLD.config->>'affection')::int, 0);
        old_bucket := affection_bucket(old_aff);

        UPDATE affection_histogram
        SET cnt = GREATEST(cnt - 1, 0)
        WHERE bucket = old_bucket;

        RETURN OLD;
    END IF;

    -- UPDATE
    old_aff := (OLD.config->>'affection')::int;
    new_aff := (NEW.config->>'affection')::int;

    -- affection 没变，直接跳过（关键）
    IF old_aff IS NOT DISTINCT FROM new_aff THEN
        RETURN NEW;
    END IF;

    old_bucket := affection_bucket(COALESCE(old_aff, 0));
    new_bucket := affection_bucket(COALESCE(new_aff, 0));

    UPDATE affection_histogram
    SET cnt = GREATEST(cnt - 1, 0)
    WHERE bucket = old_bucket;

    INSERT INTO affection_histogram(bucket, cnt)
    VALUES (new_bucket, 1)
    ON CONFLICT (bucket)
    DO UPDATE SET cnt = affection_histogram.cnt + 1;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
        """)
        )

        await conn.execute(
            text("DROP TRIGGER IF EXISTS trg_update_affection_histogram ON user_data;")
        )

        await conn.execute(
            text("""
CREATE TRIGGER trg_update_affection_histogram
AFTER INSERT OR DELETE OR UPDATE
ON user_data
FOR EACH ROW
EXECUTE FUNCTION update_affection_histogram();
            """)
        )

        logger.info("PostgreSQL affection histogram trigger installed")


@with_tx
async def _update_user_affection_tx(
    user_id: int,
    new_affection: int,
    session: AsyncSession | None = None,
):
    assert session is not None

    user = await session.get(UserData, user_id, with_for_update=True)
    if user is None:
        raise ValueError("User not found")

    old_affection = user.user_config.affection
    if old_affection == new_affection:
        return

    old_bucket = affection_bucket(old_affection)
    new_bucket = affection_bucket(new_affection)

    cfg = user.config.copy()
    cfg["affection"] = new_affection
    user.config = cfg
    flag_modified(user, "config")

    if runtime_config.db_is_postgres:
        return

    # 非 PG：手动维护
    if old_bucket != new_bucket:
        # CASE 而非 greatest(): SQLite 没有 greatest 函数, 用它会让
        # SQLite 上任何跨桶的好感度变更直接抛 OperationalError.
        decremented = sqlalchemy.case(
            (AffectionHistogram.cnt - 1 < 0, 0),
            else_=AffectionHistogram.cnt - 1,
        )
        await session.execute(
            sqlalchemy.update(AffectionHistogram)
            .where(AffectionHistogram.bucket == old_bucket)
            .values(cnt=decremented)
        )

        if runtime_config.db_is_mysql:
            stmt = text("""
                INSERT INTO affection_histogram(bucket, cnt)
                VALUES (:bucket, 1)
                ON DUPLICATE KEY UPDATE cnt = cnt + 1
            """)
        else:
            stmt = text("""
                INSERT INTO affection_histogram(bucket, cnt)
                VALUES (:bucket, 1)
                ON CONFLICT (bucket)
                DO UPDATE SET cnt = cnt + 1
            """)

        await session.execute(stmt, {"bucket": new_bucket})


async def update_user_affection(
    user_id: int,
    new_affection: int,
    session: AsyncSession | None = None,
):
    if session is not None:
        await _update_user_affection_tx(
            user_id=user_id, new_affection=new_affection, session=session
        )
        return
    async with user_config_lock(user_id):
        await _update_user_affection_tx(user_id=user_id, new_affection=new_affection)


async def init_affection_histogram() -> None:
    from .db import AsyncSessionFactory

    if runtime_config.db_is_postgres:
        await install_postgres_trigger()

    async with AsyncSessionFactory() as session:
        count = (
            await session.execute(
                sqlalchemy.select(sqlalchemy.func.count()).select_from(
                    AffectionHistogram
                )
            )
        ).scalar()

        if not count:
            await rebuild_histogram(session=session)
            await session.commit()


async def uninstall_postgres_trigger() -> None:
    """
    卸载 PostgreSQL 触发器
    """
    if not runtime_config.db_is_postgres:
        return

    async with engine.begin() as conn:
        await conn.execute(
            text("DROP TRIGGER IF EXISTS trg_update_affection_histogram ON user_data;")
        )
        await conn.execute(text("DROP FUNCTION IF EXISTS update_affection_histogram;"))
        await conn.execute(text("DROP FUNCTION IF EXISTS affection_bucket;"))
        logger.info("PostgreSQL affection histogram trigger uninstalled")


@with_tx
async def _add_user_affection_tx(
    user_id: int,
    delta: int,
    session: AsyncSession | None = None,
):
    assert session is not None

    user_data = await session.get(UserData, user_id, with_for_update=True)
    if user_data is None:
        raise ValueError(f"User with id {user_id} not found")

    old_config = user_data.user_config
    new_affection = old_config.affection + delta

    await _update_user_affection_tx(
        user_id=user_id,
        new_affection=new_affection,
        session=session,
    )


async def add_user_affection(
    user_id: int,
    delta: int,
    session: AsyncSession | None = None,
):
    if session is not None:
        await _add_user_affection_tx(user_id=user_id, delta=delta, session=session)
        return
    async with user_config_lock(user_id):
        await _add_user_affection_tx(user_id=user_id, delta=delta)


__all__ = [
    "AffectionHistogram",
    "affection_bucket",
    "get_affection_percentile",
    "rebuild_histogram",
    "init_affection_histogram",
    "install_postgres_trigger",
    "uninstall_postgres_trigger",
    "update_user_affection",
    "add_user_affection",
]
