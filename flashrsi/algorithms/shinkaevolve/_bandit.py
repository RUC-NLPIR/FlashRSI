"""UCB1 bandit over edit operators, with the paper's asymmetric reward.

ShinkaEvolve bandit-selects among LLM samplers; FlashRSI runs one Worker model
per experiment, so the default operator choice follows the paper's fixed AIME
edit probabilities instead. This bandit is the opt-in operator_sampling: bandit
extension: its arms are the edit operators (diff/full/cross) the Worker is
asked to apply. The reward is the paper's asymmetric exponential
u = exp(max(score - max(parent, seed), 0)) - 1, so regressions earn zero rather
than negative credit. Selection is UCB1 over means normalized by the largest
reward seen, with epsilon-greedy tie-breaking; unseen arms are tried first.
"""

from __future__ import annotations

import math
import random

from flashrsi.algorithms.shinkaevolve._population import weighted_choice


class OperatorBandit:
    def __init__(
        self,
        arms: tuple[str, ...],
        rng: random.Random,
        *,
        epsilon: float,
        c: float,
    ):
        self.arms = arms
        self._rng = rng
        self._epsilon = epsilon
        self._c = c
        self._pulls = {arm: 0 for arm in arms}
        self._submitted = {arm: 0 for arm in arms}
        self._total = {arm: 0.0 for arm in arms}
        self._obs_max = 0.0

    def select(self, available: list[str]) -> str:
        """Pick one available arm: unseen first, then UCB1 with epsilon-greedy."""
        unseen = [arm for arm in available if self._submitted[arm] == 0]
        if unseen:
            arm = self._rng.choice(unseen)
            self._submitted[arm] += 1
            return arm
        counts = {
            arm: max(self._submitted[arm], self._pulls[arm]) for arm in self.arms
        }
        t = sum(counts.values())
        bonus = 2.0 * math.log(max(t, 2))
        scores = {}
        for arm in available:
            mean = self._total[arm] / self._pulls[arm] if self._pulls[arm] else 0.0
            normalized = mean / self._obs_max if self._obs_max > 0 else mean
            scores[arm] = normalized + self._c * math.sqrt(bonus / counts[arm])
        top = max(scores.values())
        winners = [arm for arm in available if scores[arm] == top]
        if len(winners) == len(available):
            arm = self._rng.choice(available)
        else:
            weights = [
                (1.0 - self._epsilon) / len(winners)
                if arm in winners
                else self._epsilon / (len(available) - len(winners))
                for arm in available
            ]
            arm = available[weighted_choice(self._rng, weights)]
        self._submitted[arm] += 1
        return arm

    def update(self, arm: str, reward: float, baseline: float) -> float:
        """Credit one pull; declined or rejected proposals arrive as reward 0."""
        value = math.expm1(max(reward - baseline, 0.0))
        self._pulls[arm] += 1
        self._total[arm] += value
        self._obs_max = max(self._obs_max, value)
        return value

    def state(self) -> dict:
        return {
            "pulls": dict(self._pulls),
            "mean_reward": {
                arm: self._total[arm] / self._pulls[arm] if self._pulls[arm] else 0.0
                for arm in self.arms
            },
            "max_reward": self._obs_max,
        }


__all__ = ["OperatorBandit"]