"""Joint stationary bootstrap and Romano–Wolf step-down inference."""

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Effect:
    mean_excess: float
    standard_error: float
    adjusted_p: float | None
    simultaneous_lower_bound: float | None


@dataclass(frozen=True)
class BlockTest:
    block_length: int
    global_p: float | None
    effects: tuple[Effect, ...]


def stationary_indices(rng: np.random.Generator, count: int, size: int, length: int) -> np.ndarray:
    """Draw circular runs with geometric lengths and a shared time index."""
    positions = np.arange(size)
    starts = rng.integers(size, size=(count, size))
    restarts = rng.random((count, size)) < 1 / length
    latest = np.maximum.accumulate(np.where(restarts, positions, 0), axis=1)
    first = np.take_along_axis(starts, latest, axis=1)
    return (first + positions - latest) % size


def stepdown(observed: np.ndarray, null: np.ndarray) -> np.ndarray:
    """Compute monotone one-sided adjusted p-values using common null draws."""
    order = np.argsort(-observed, kind="stable")
    remaining_max = np.maximum.accumulate(null[:, order[::-1]], axis=1)[:, ::-1]
    exceedances = np.count_nonzero(remaining_max >= observed[order], axis=0)
    step_p = (1 + exceedances) / (null.shape[0] + 1)
    result = np.empty_like(observed)
    result[order] = np.maximum.accumulate(step_p)
    return result


def bartlett_errors(samples: np.ndarray, means: np.ndarray, length: int) -> np.ndarray:
    """Bartlett HAC standard errors of means for arrays shaped (..., time, candidate)."""
    size = samples.shape[-2]
    centered = samples - np.expand_dims(means, axis=-2)
    prefix = np.concatenate((np.zeros_like(centered[..., :1, :]), centered.cumsum(axis=-2)), axis=-2)
    ends = np.arange(1, size + length)
    # Zero-padding at both ends recovers Bartlett-weighted autocovariances in O(n).
    sums = prefix[..., np.minimum(ends, size), :] - prefix[..., np.maximum(ends - length, 0), :]
    return np.sqrt(np.square(sums).sum(axis=-2) / (size * size * length))


def joint_block_test(
    differences: np.ndarray,
    *,
    block_lengths: tuple[int, ...],
    resamples: int,
    seed: int,
    alpha: float,
    min_edge: float,
) -> tuple[BlockTest, ...]:
    """Test whether any mean net differential exceeds the declared edge."""
    data = np.asarray(differences, dtype=np.float64)
    if data.ndim != 2 or min(data.shape) < 1 or data.shape[0] < 2 or not np.isfinite(data).all():
        raise ValueError("confirmation needs a finite, aligned return matrix with at least two rows")
    if not block_lengths or any(not 1 <= length < data.shape[0] for length in block_lengths):
        raise ValueError("block lengths must be positive and shorter than the confirmation period")
    if resamples < 2 or not 0 < alpha < 1 or 1 / (resamples + 1) > alpha:
        raise ValueError("alpha must be between zero and one with enough resamples to resolve it")
    if not np.isfinite(min_edge):
        raise ValueError("minimum edge must be finite")

    observations, candidates = data.shape
    means = data.mean(axis=0)
    centered = data - means
    nonconstant = np.ptp(data, axis=0) > 0
    # Bound the transitory sampled matrix while reusing all draws for step-down.
    batch_size = max(1, min(128, 1_000_000 // (observations * candidates)))
    reports = []
    for length in block_lengths:
        rng = np.random.default_rng(np.random.SeedSequence([seed, length]))
        errors = bartlett_errors(data, means, length)
        usable = nonconstant & (errors > 0)
        adjusted = np.full(candidates, np.nan)
        lower = np.full(candidates, np.nan)
        global_p = None
        if usable.any():
            null = np.empty((resamples, int(usable.sum())))
            series = centered[:, usable]
            for start in range(0, resamples, batch_size):
                stop = min(start + batch_size, resamples)
                indices = stationary_indices(rng, stop - start, observations, length)
                sample = series[indices]
                sample_means = sample.mean(axis=1)
                sample_errors = bartlett_errors(sample, sample_means, length)
                # A constant replicate has zero scale. Retain nonzero deviations in the tails.
                extremes = np.where(sample_means > 0, np.inf, np.where(sample_means < 0, -np.inf, 0.0))
                null[start:stop] = np.divide(
                    sample_means, sample_errors, out=extremes, where=sample_errors > 0
                )
            scale = errors[usable]
            observed = (means[usable] - min_edge) / scale
            adjusted[usable] = stepdown(observed, null)
            global_p = float(adjusted[usable].min())
            maximum = null.max(axis=1)
            critical = np.quantile(maximum, 1 - alpha, method="higher")
            if np.isfinite(critical):
                lower[usable] = means[usable] - critical * scale
        reports.append(BlockTest(length, global_p, tuple(
            Effect(float(mean), float(err) if ok else 0.0, float(p) if ok else None,
                   float(lo) if np.isfinite(lo) else None)
            for mean, err, p, lo, ok in zip(means, errors, adjusted, lower, usable, strict=True)
        )))
    return tuple(reports)
