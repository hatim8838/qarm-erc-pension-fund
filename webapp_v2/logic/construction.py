"""Two-level ERC on the shrunk covariance, with the ESG screen inside the regional sleeves."""

from __future__ import annotations

from functools import lru_cache

import pandas as pd

import config as cfg
from core.utilities import backtest, erc_weights
from logic import data, store, universe
from logic.covariance import ledoit_wolf_cc
from logic.risk import volatility


def erc(window: pd.DataFrame, covariance=ledoit_wolf_cc, start: pd.Series | None = None) -> pd.Series:
    """x_erc on Σ̂ of the window: RC_i = σ(x)/n (log-barrier of core); empty when no asset. ``start``: the
    previous rebalancing's weights, from which core's solver starts (warm start)."""
    if window.shape[1] == 0:  # no stock with a complete window yet: the sleeve waits
        return pd.Series(dtype=float)
    return erc_weights(covariance(window), start)


def screened_erc(window: pd.DataFrame, esg: str, covariance=ledoit_wolf_cc, start: pd.Series | None = None,
                 candidates: pd.Index | None = None) -> tuple[pd.Series, pd.Index]:
    """Level 1 on one date: drop the worst X% ESG of the investable stocks (``candidates`` when already
    known), then ERC on the rest."""
    candidates = universe.investable(window) if candidates is None else candidates
    excluded = universe.worst_esg(candidates, esg)
    return erc(window[candidates[~candidates.isin(excluded)]], covariance, start), excluded


def sleeve_returns(sleeve: str, sectors: tuple[str, ...]) -> pd.DataFrame:
    """Daily returns of the assets of a sleeve, restricted to the chosen sectors for a region."""
    returns = data.sleeve_returns(sleeve)
    if sleeve in data.regions():
        returns = returns[returns.columns.intersection(universe.sector_stocks(sleeve, sectors))]
    return returns


def precomputed(sleeve: str, sectors: tuple[str, ...], covariance=ledoit_wolf_cc) -> bool:
    """True when scripts/precompute.py stored this level 1: Ledoit-Wolf and every sector (or no region)."""
    return covariance is ledoit_wolf_cc and (sleeve not in data.regions() or set(sectors) == set(data.sectors()))


@lru_cache(maxsize=64)
def level1(sleeve: str, sectors: tuple[str, ...], esg: str, covariance=ledoit_wolf_cc) -> dict:
    """Level 1 inside one sleeve at every monthly rebalancing, held with drift (core.backtest): read from
    precomputed/ when stored there, else computed live. Bonds and commodities ignore the sector and ESG
    filters (see portfolio.filters)."""
    stored = store.load_level1(sleeve, esg) if precomputed(sleeve, sectors, covariance) else None
    return stored if stored is not None else _level1_live(sleeve, sectors, esg, covariance)


def _level1_live(sleeve: str, sectors: tuple[str, ...], esg: str, covariance) -> dict:
    """Level 1 computed live: screen and ERC on every estimation window."""
    returns = sleeve_returns(sleeve, sectors)
    screen, previous = {}, {}

    def weight_fn(window: pd.DataFrame) -> pd.Series:
        """Screen and ERC on the window of date t, from the weights of the previous date (warm start);
        records (candidates, excluded) of t."""
        candidates = universe.investable(window)  # computed once per date
        x, excluded = screened_erc(window, esg, covariance, previous.get("x"), candidates)
        screen[window.index[-1]] = (candidates, excluded)
        if not x.empty:
            previous["x"] = x
        return x

    result = backtest(returns, weight_fn, cfg.PORTFOLIO_START, cfg.REBALANCING_FREQ)
    result.update(screen=screen, windows=sleeve_windows(returns, result["weights"]))
    return result


def last_erc(sleeve: str, sectors: tuple[str, ...], esg: str) -> tuple[pd.Series, pd.DataFrame]:
    """Level-1 weights at the last rebalancing and the window they are estimated on (the stored weights
    when available: the same numbers, without solving the ERC again)."""
    window = universe.last_window(sleeve, sectors)
    stored = store.load_last_weights(sleeve, esg) if precomputed(sleeve, sectors) else None
    if stored is None or stored[0] != window.index[-1]:
        return screened_erc(window, esg)[0], window
    return stored[1], window


def sleeve_windows(returns: pd.DataFrame, weights: pd.DataFrame) -> dict[pd.Timestamp, pd.Series]:
    """For each rebalancing t: last-window returns of the sleeve with the level-1 weights of t."""
    out = {}
    for t, w in weights.iterrows():
        w = w[w > 0]
        if not w.empty:
            end = returns.index.searchsorted(t, side="right")  # rows up to t, cut by position
            out[t] = returns.iloc[max(0, end - cfg.ESTIMATION_WINDOW):end][w.index] @ w
    return out


def level2(window: pd.DataFrame, covariance=ledoit_wolf_cc, start: pd.Series | None = None) -> dict:
    """ERC across the sleeves on Σ̂ of the sleeve window (independent of the risk level α); ``start``: the
    previous rebalancing's sleeve weights (warm start)."""
    cov = covariance(window)
    x = erc(window, covariance, start)
    return {"x": x, "cov": cov, "sigma_hat": volatility(x, cov)}
