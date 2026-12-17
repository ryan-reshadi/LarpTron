"""Compute a scoped, weighted statistic in a short-lived process.

Only aggregate results leave the process. No user-provided code is evaluated.
"""

import io
import json
import math
import operator
import sys

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def estimate(rows, operation, threshold):
    """Rows contain (measurement, survey weight, age). Drop missing observations."""
    valid = [
        (x, w, age)
        for x, w, age in rows
        if all(math.isfinite(v) for v in (x, w, age)) and w > 0
    ]
    if len(valid) < 30:
        return None
    denominator = math.fsum(w for _, w, _ in valid)
    matches = None
    if operation == "mean":
        value = math.fsum(x * w for x, w, _ in valid) / denominator
    else:
        selected = [w for x, w, _ in valid if OPS[operation](x, threshold)]
        matches = len(selected)
        if matches in (0, len(valid)):
            return None
        value = 100 * math.fsum(selected) / denominator
    return dict(
        value=value,
        count=len(valid),
        matches=matches,
        min_age=int(min(age for _, _, age in valid)),
    )


def main():
    import pandas as pd

    stream = sys.stdin.buffer
    plan = json.loads(stream.readline())

    def table(size):
        return pd.read_sas(io.BytesIO(stream.read(size)), format="xport")

    demo = table(plan["demo_size"])
    data = table(plan["data_size"])
    key, measurement, weight, age = (
        plan[k] for k in ("key", "measurement", "weight", "age")
    )
    if (
        demo[key].isna().any()
        or data[key].isna().any()
        or not data[key].isin(demo[key]).all()
    ):
        raise ValueError("Mismatched survey records")
    rows = data[[key, measurement]].merge(
        demo[[key, weight, age]], on=key, validate="one_to_one"
    )
    result = estimate(
        rows[[measurement, weight, age]].itertuples(index=False, name=None),
        plan["operation"],
        plan["threshold"],
    )
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
