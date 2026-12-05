"""Reproduce a finite-sample calibration study with dependent synthetic returns."""

import argparse
import json

import numpy as np

from strategy_lab.block_bootstrap import joint_block_test


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=405)
    args = parser.parse_args()
    rng = np.random.default_rng(args.seed)
    repetitions, rows, candidates = 120, 384, 5
    lengths, resamples, alpha = (6, 12, 24), 399, 0.05
    false_promotions = {length: 0 for length in lengths}
    robust_false, robust_detections, mixed_false = 0, 0, 0
    for repetition in range(repetitions):
        common = rng.normal(0, 0.006, (rows + 64, 1))
        individual = rng.normal(0, 0.006, (rows + 64, candidates))
        data = common + individual
        for row in range(1, len(data)):
            data[row] += 0.35 * data[row - 1]
        null = data[64:]
        mixed = null.copy()
        mixed[:, 0] += 0.003
        options = dict(block_lengths=lengths, resamples=resamples, seed=repetition, alpha=alpha, min_edge=0)
        null_tests = joint_block_test(null, **options)
        mixed_tests = joint_block_test(mixed, **options)
        for test in null_tests:
            false_promotions[test.block_length] += any(effect.adjusted_p <= alpha for effect in test.effects)
        null_qualifiers, mixed_qualifiers = [
            [all(test.effects[index].adjusted_p <= alpha for test in tests) for index in range(candidates)]
            for tests in (null_tests, mixed_tests)
        ]
        robust_false += any(null_qualifiers)
        robust_detections += mixed_qualifiers[0]
        mixed_false += any(mixed_qualifiers[1:])

    print(json.dumps({
        "seed": args.seed,
        "repetitions": repetitions,
        "observations": rows,
        "candidates": candidates,
        "alpha": alpha,
        "resamples": resamples,
        "block_lengths": lengths,
        "injected_mean_excess": 0.003,
        "false_promotion_counts_each_block_length": false_promotions,
        "false_promotions_requiring_agreement": robust_false,
        "edge_detected_requiring_agreement": robust_detections,
        "false_promotions_in_mixed_family_requiring_agreement": mixed_false,
    }, indent=2))


if __name__ == "__main__":
    main()
