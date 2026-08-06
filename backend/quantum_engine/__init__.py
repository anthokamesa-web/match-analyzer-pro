"""Quantum Ensemble Engine — main package.

Layers (each a standalone module, composable):
  * dixon_coles    — Dixon-Coles + Bivariate Poisson goal model
  * elo            — Dynamic Elo with home/away/league adjustments
  * bayesian       — Bayesian belief update from prior + evidence
  * monte_carlo    — 10k+ simulation engine
  * halftime       — Halftime specialist (independent retrain)
  * live           — Live Momentum / Corner Pressure / xG Flow
  * ensemble       — Orchestrator combining all layers
  * auto_learning  — Rolling-ROI reweighting from prediction_results
  * predictor      — Top-level `predict_match()` API (parallel-run shape)
"""
from .predictor import predict_match, predict_match_halftime  # noqa: F401
from .ensemble import ENGINE_VERSION  # noqa: F401
