from sqlalchemy import BigInteger, cast, func


def rollup_sum(column):
    """Keep counter sums integral (Postgres SUM(bigint) returns numeric)."""
    total = func.sum(column)
    return cast(total, BigInteger) if isinstance(column.type, BigInteger) else total
