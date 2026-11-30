"""Ledoit-Wolf shrinkage towards the constant-correlation target, Σ̂ = δF + (1−δ)S."""

from __future__ import annotations

import numpy as np
import pandas as pd

import config as cfg


def _target(sample: np.ndarray) -> tuple[np.ndarray, float]:
    """Constant-correlation target F: f_ii = s_ii, f_ij = ρ̄ √(s_ii s_jj); returns (F, ρ̄)."""
    n = len(sample)
    sd = np.sqrt(np.diag(sample))
    corr = sample / np.outer(sd, sd)
    rho_bar = (corr.sum() - n) / (n * (n - 1))
    target = rho_bar * np.outer(sd, sd)
    np.fill_diagonal(target, np.diag(sample))
    return target, rho_bar


def shrinkage_intensity(x: np.ndarray, sample: np.ndarray, target: np.ndarray, rho_bar: float) -> float:
    """Optimal δ = max(0, min(1, (π̂ − ρ̂) / (γ̂ T))) of Ledoit and Wolf (2004).

    π̂ and ρ̂ only enter through sums over (i, j), so they are computed from sums over the assets of each day
    (T·n operations) instead of the n × n matrices of asymptotic variances (T·n² operations)."""
    var, sd = np.diag(sample), np.sqrt(np.diag(sample))
    x2 = x * x
    pi_sum = (x2.sum(axis=1) ** 2).mean() - (sample * sample).sum()  # Σ_ij asymptotic variances of the s_ij
    pi_diag = (x2 * x2).mean(axis=0) - var * var  # their diagonal (i = j)
    # Σ_{i≠j} (sd_j / sd_i)(mean_t x_ti³ x_tj − var_i s_ij): the sum over all (i, j) minus its diagonal
    cross = ((x2 * x) @ (1 / sd) * (x @ sd)).mean() - sd @ sample @ sd - pi_diag.sum()
    rho = pi_diag.sum() + rho_bar * cross
    gamma = ((target - sample) ** 2).sum()  # misspecification of the target
    return float(np.clip((pi_sum - rho) / gamma / len(x), 0.0, 1.0)) if gamma > 0 else 1.0


def ledoit_wolf_cc(returns: pd.DataFrame) -> pd.DataFrame:
    """Annualised Σ̂ = δF + (1−δ)S of the window (no missing returns allowed)."""
    x = returns.to_numpy(dtype=float)
    x = x - x.mean(axis=0)
    sample = x.T @ x / len(x)
    if sample.shape[0] == 1:  # a single asset has nothing to shrink
        shrunk, delta = sample, 0.0
    else:
        target, rho_bar = _target(sample)
        delta = shrinkage_intensity(x, sample, target, rho_bar)
        shrunk = delta * target + (1 - delta) * sample
    cov = pd.DataFrame(shrunk * cfg.TRADING_DAYS, index=returns.columns, columns=returns.columns)
    cov.attrs["delta"] = delta
    return cov
