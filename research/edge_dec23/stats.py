"""Weekly block bootstrap, Holm correction, drawdown."""

from datetime import date

import numpy as np

SEED, DRAWS = 20261223, 10_000


def week_ids(dates):
    return np.array([y * 100 + w for y, w, _ in
                     (date(int(d[:4]), int(d[4:6]), int(d[6:])).isocalendar() for d in dates)])


def block_bootstrap(values, dates, draws=DRAWS, seed=SEED):
    """dict(mean, lo, hi, lower95, p, weeks). p is one-sided for mean > 0: the share of
    recentred bootstrap means at or above the observed mean."""
    values = np.asarray(values, float)
    if len(values) < 2:
        return dict(mean=float("nan"), lo=float("nan"), hi=float("nan"), lower95=float("nan"),
                    p=1.0, weeks=len(values))
    _, block = np.unique(week_ids(dates), return_inverse=True)
    sums, counts = np.bincount(block, values), np.bincount(block)
    rng = np.random.default_rng(seed)
    pick = rng.integers(0, len(sums), (draws, len(sums)))
    means = sums[pick].sum(1) / counts[pick].sum(1)
    mean = values.mean()
    lo, hi, lower = np.percentile(means, [2.5, 97.5, 5.0])
    p = (1 + np.sum(means - mean >= mean)) / (draws + 1)
    return dict(mean=mean, lo=lo, hi=hi, lower95=lower, p=float(p), weeks=len(sums))


def holm(pvalues):
    """Holm-adjusted p-values, in the input order."""
    p = np.asarray(pvalues, float)
    order = np.argsort(p)
    adjusted = np.maximum.accumulate(np.minimum(1.0, p[order] * (len(p) - np.arange(len(p)))))
    out = np.empty(len(p))
    out[order] = adjusted
    return out


def max_drawdown(values):
    total = np.cumsum(np.r_[0.0, values])
    return float((total - np.maximum.accumulate(total)).min())
