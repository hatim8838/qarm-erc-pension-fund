"""Returns, risk budgeting (ERC), backtest and performance metrics.

- returns:        simple_returns
- risk budgeting: covariance_matrix, risk_contributions, risk_budget_weights,
                  erc_weights, two_level_weights
- backtest:       rebalancing_dates, eligible_assets, backtest
- metrics:        drawdown, performance_metrics
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.covariance import LedoitWolf

from core.config import ESTIMATION_WINDOW, MAX_ZERO_SHARE, REBALANCING_FREQ, TRADING_DAYS

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Returns
# --------------------------------------------------------------------------- #
def simple_returns(prices: pd.DataFrame | pd.Series) -> pd.DataFrame | pd.Series:
    """Daily simple returns ``R_t = P_t / P_{t-1} - 1``.

    No return is computed across a missing price (``fill_method=None``).
    """
    return prices.pct_change(fill_method=None)


# --------------------------------------------------------------------------- #
# Risk budgeting
# --------------------------------------------------------------------------- #
LEDOIT_WOLF_MIN_ASSETS = 30  # Ledoit-Wolf shrinkage for sleeves with at least 30 assets


def covariance_matrix(returns: pd.DataFrame) -> pd.DataFrame:
    """Annualised covariance of the estimation-window returns (no NaN allowed).

    Sample covariance, or Ledoit-Wolf shrinkage when the sleeve has many stocks
    (hundreds of stocks for 252 days: the sample covariance is too noisy).
    """
    x = returns.to_numpy(dtype=float)
    if x.shape[1] >= LEDOIT_WOLF_MIN_ASSETS:
        cov = LedoitWolf().fit(x).covariance_
    else:
        cov = np.atleast_2d(np.cov(x, rowvar=False))
    return pd.DataFrame(cov * TRADING_DAYS, index=returns.columns, columns=returns.columns)


def risk_contributions(weights: pd.Series, cov: pd.DataFrame, relative: bool = True) -> pd.Series:
    """Risk contributions ``RC_i = w_i (Sigma w)_i / sigma_p`` (relative: divided by sigma_p, sum = 1)."""
    w, s = weights.to_numpy(), cov.to_numpy()
    vol = np.sqrt(w @ s @ w)
    rc = w * (s @ w) / vol
    return pd.Series(rc / vol if relative else rc, index=weights.index)


RB_TOLERANCE = 1e-10  # Newton stops when every y_i (Sigma y)_i is within this share of b_i (RC_i = b_i)
RB_MAX_NEWTON = 50    # Newton steps before falling back to L-BFGS-B (in practice it needs fewer than 12)


def _start(s: np.ndarray, b: np.ndarray, start: pd.Series | None, names: pd.Index) -> np.ndarray:
    """Starting point y: the previous rebalancing's weights when given (warm start), scaled so that
    y' Sigma y = sum b_i as at the optimum; a new asset, or no previous weights, starts at b_i / sigma_i."""
    cold = b / np.sqrt(np.diag(s))
    if start is None:
        return cold
    w = start.reindex(names).to_numpy(dtype=float, copy=True)
    new = ~(np.isfinite(w) & (w > 0))
    if new.all():
        return cold
    w[new] = (cold / cold.sum())[new]
    return w * np.sqrt(b.sum() / (w @ s @ w))


def _newton(s: np.ndarray, b: np.ndarray, y: np.ndarray) -> np.ndarray | None:
    """Damped Newton on f(y) = 1/2 y' Sigma y - sum b_i ln y_i (strictly convex, so a few steps from any
    start, each one linear solve with the Hessian Sigma + diag(b / y^2)); None if it does not converge."""
    n = len(b)
    for _ in range(RB_MAX_NEWTON):
        sy = s @ y
        if np.max(np.abs(y * sy - b) / b) <= RB_TOLERANCE:
            return y
        g = sy - b / y
        h = s.copy()
        h.flat[:: n + 1] += b / (y * y)
        try:
            d = np.linalg.solve(h, -g)
        except np.linalg.LinAlgError:
            return None
        neg = d < 0
        step = min(1.0, 0.99 * float(np.min(-y[neg] / d[neg]))) if neg.any() else 1.0  # keep y > 0
        f0, slope = 0.5 * y @ sy - b @ np.log(y), g @ d
        while -slope > 1e-13 * (1 + abs(f0)) and step > 1e-10:  # backtracking while the decrease is above
            yn = y + step * d                                   # rounding error (then the full step is exact)
            if 0.5 * yn @ (s @ yn) - b @ np.log(yn) <= f0 + 1e-4 * step * slope:
                break
            step *= 0.5
        y = y + step * d
        if not np.all(np.isfinite(y)):
            return None
    return None


def _lbfgsb(s: np.ndarray, b: np.ndarray) -> np.ndarray:
    """The same problem with scipy's L-BFGS-B (fallback)."""
    res = minimize(
        lambda y: 0.5 * y @ s @ y - b @ np.log(y),
        x0=b / np.sqrt(np.diag(s)),
        jac=lambda y: s @ y - b / y,
        method="L-BFGS-B",
        bounds=[(1e-12, None)] * len(b),
        options={"maxiter": 10_000, "ftol": 1e-15, "gtol": 1e-10},
    )
    return res.x


def risk_budget_weights(cov: pd.DataFrame, budgets: pd.Series | None = None,
                        start: pd.Series | None = None) -> pd.Series:
    """Long-only weights summing to 1 with relative risk contributions = budgets.

    Risk-budgeting problem ``min 1/2 y' Sigma y`` s.t. ``sum b_i ln y_i >= c``
    then ``w = y / sum(y)``, solved in its equivalent form
    ``min 1/2 y' Sigma y - sum b_i ln y_i`` by Newton's method (a few steps for hundreds of stocks),
    with L-BFGS-B as a fallback. ``start``: the previous rebalancing's weights (warm start, fewer steps).
    ``budgets=None`` gives the ERC portfolio (``b_i = 1/N``).
    """
    n = len(cov)
    if n == 1:
        return pd.Series(1.0, index=cov.index)
    b = np.full(n, 1 / n) if budgets is None else budgets.reindex(cov.index).to_numpy(dtype=float)
    s = cov.to_numpy() / np.mean(np.diag(cov))  # rescaled for numerical stability
    y = _newton(s, b, _start(s, b, start, cov.index)) if np.all(b > 0) else None
    if y is None:
        y = _lbfgsb(s, b)
    return pd.Series(y / y.sum(), index=cov.index)


def erc_weights(cov: pd.DataFrame, start: pd.Series | None = None) -> pd.Series:
    """Equal Risk Contribution weights (``b_i = 1/N``); ``start``: previous weights (warm start)."""
    return risk_budget_weights(cov, start=start)


def two_level_weights(window: pd.DataFrame, sleeves: dict[str, list[str]]) -> pd.Series:
    """Two-level ERC on one estimation window.

    1. Within each sleeve: ERC weights.
    2. Across sleeves: ERC on the sleeve returns (window returns x sleeve weights).
    3. Weight of an asset = sleeve weight x weight within the sleeve.
    """
    inner = {}
    for sleeve, cols in sleeves.items():
        cols = [c for c in cols if c in window.columns]
        if cols:
            inner[sleeve] = erc_weights(covariance_matrix(window[cols]))
    sleeve_returns = pd.DataFrame({s: window[w.index] @ w for s, w in inner.items()})
    outer = erc_weights(covariance_matrix(sleeve_returns))
    weights = pd.concat([outer[s] * w for s, w in inner.items()])
    weights.attrs["sleeve_weights"] = outer
    return weights


# --------------------------------------------------------------------------- #
# Backtest
# --------------------------------------------------------------------------- #
def rebalancing_dates(index: pd.DatetimeIndex, start, freq: str = REBALANCING_FREQ) -> pd.DatetimeIndex:
    """Last trading day of each month (``"M"``) or quarter (``"Q"``), from the
    last trading day before ``start``. Weights computed on day t are held from t+1."""
    days = pd.Series(index, index=index)
    ends = days.groupby(pd.Grouper(freq={"M": "ME", "Q": "QE"}[freq])).last().dropna()
    first = days[days < pd.Timestamp(start)].iloc[-1]
    return pd.DatetimeIndex([first, *ends[ends >= pd.Timestamp(start)]], name="date")


def eligible_assets(returns: pd.DataFrame, as_of, window: int = ESTIMATION_WINDOW) -> pd.Series:
    """True for assets with a return on every one of the last ``window`` days up to ``as_of`` and a price that
    moves: more than ``MAX_ZERO_SHARE`` zero returns means stale prices, whose risk cannot be estimated."""
    return _eligible(returns.loc[:as_of].tail(window), window)


def _eligible(past: pd.DataFrame, window: int = ESTIMATION_WINDOW) -> pd.Series:
    """eligible_assets on the last ``window`` rows up to the rebalancing date, already cut."""
    return past.notna().all() & (len(past) == window) & ((past == 0).mean() <= MAX_ZERO_SHARE)


def backtest(returns: pd.DataFrame, weight_fn, start, rebalance: str = REBALANCING_FREQ) -> dict:
    """Backtest with monthly rebalancing and weights drifting between rebalancings.

    At each rebalancing date t: estimation window = last 252 days up to t,
    eligible assets = complete window, weights = ``weight_fn(window)``.
    The weights are held from t+1 (no look-ahead). A missing return during the
    holding period (e.g. a delisting) counts as 0.

    Returns ``returns`` (daily portfolio returns), ``weights`` (at each
    rebalancing), ``sleeve_weights`` (if provided by ``weight_fn``), ``turnover``.
    """
    dates = rebalancing_dates(returns.index, start, rebalance)
    weights, sleeve_weights, turnover = {}, {}, {}
    port = np.full(len(returns), np.nan)  # daily portfolio returns by row position (one Series at the end)
    current = pd.Series(dtype=float)

    for k, t in enumerate(dates):
        end_pos = returns.index.searchsorted(t, side="right")  # rows up to t, cut by position
        window = returns.iloc[max(0, end_pos - ESTIMATION_WINDOW):end_pos]
        window = window.loc[:, _eligible(window)]  # = eligible_assets(returns, t), on the window already cut
        w = weight_fn(window)
        weights[t] = w
        if "sleeve_weights" in w.attrs:
            sleeve_weights[t] = w.attrs["sleeve_weights"]
        turnover[t] = 0.5 * w.sub(current, fill_value=0).abs().sum() if len(current) else 1.0

        end = dates[k + 1] if k + 1 < len(dates) else returns.index[-1]
        hold = returns.iloc[end_pos:returns.index.searchsorted(end, side="right")][w.index].fillna(0.0)  # t+1..end
        wt = w.to_numpy()
        for i, r in enumerate(hold.to_numpy(), start=end_pos):
            rp = wt @ r
            port[i] = rp
            wt = wt * (1 + r) / (1 + rp)  # weights drift with returns
        current = pd.Series(wt, index=w.index)

    out = {
        "returns": pd.Series(port, index=returns.index, name="portfolio").dropna(),
        "weights": pd.DataFrame(weights).T.fillna(0.0),
        "turnover": pd.Series(turnover, name="turnover"),
    }
    if sleeve_weights:
        out["sleeve_weights"] = pd.DataFrame(sleeve_weights).T
    return out


# --------------------------------------------------------------------------- #
# Performance and risk metrics
# --------------------------------------------------------------------------- #
def drawdown(returns: pd.Series) -> pd.Series:
    """Drawdown ``W_t / max(W) - 1`` of the wealth index."""
    wealth = (1 + returns.fillna(0)).cumprod()
    return wealth / wealth.cummax() - 1


def performance_metrics(returns: pd.Series, rf_daily: pd.Series | None = None) -> pd.Series:
    """Annualised return and volatility, Sharpe ratio, max drawdown, and
    historical daily VaR / Expected Shortfall at 95% and 99% (positive = loss)."""
    r = returns.dropna()
    rf = 0.0 if rf_daily is None else rf_daily.reindex(r.index).fillna(0.0)
    vol = r.std() * np.sqrt(TRADING_DAYS)
    out = {
        "ann_return": (1 + r).prod() ** (TRADING_DAYS / len(r)) - 1,
        "ann_volatility": vol,
        "sharpe": (r - rf).mean() * TRADING_DAYS / vol,
        "max_drawdown": drawdown(r).min(),
    }
    for level in (95, 99):
        var = -r.quantile(1 - level / 100)
        out[f"VaR_{level}"] = var
        out[f"ES_{level}"] = -r[r <= -var].mean()
    return pd.Series(out, name=returns.name)

