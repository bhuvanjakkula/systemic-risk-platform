"""Advanced systemic risk analytics: contagion network, Monte Carlo VaR/CVaR, macro stress suite, and ledger explorer."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import List

import numpy as np
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.ingestion.mock_feeds import generate_state
from src.intelligence.network import cascade_losses, exposure_graph, systemic_scores

router = APIRouter(prefix='/advanced', tags=['Advanced Technologies'])


class NetworkRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    seed: int = 7
    stressed: bool = True
    initial_failed: List[str] = Field(default_factory=lambda: ['B01'], min_length=1, max_length=10)
    lgd: float = Field(default=0.40, ge=0.05, le=1.0)


@router.post('/network')
def network_analysis(req: NetworkRequest):
    state = generate_state(seed=req.seed, stressed=req.stressed)
    unknown = [b for b in req.initial_failed if b not in state.banks]
    if unknown:
        raise HTTPException(404, f'Unknown bank IDs: {", ".join(unknown)}')

    scores = systemic_scores(state)
    losses = cascade_losses(state, req.initial_failed, lgd=req.lgd)
    g = exposure_graph(state)
    initial_set = set(req.initial_failed)

    nodes = []
    failed_set = set(initial_set)
    for bid, bank in state.banks.items():
        loss = float(losses.get(bid, 0.0))
        remaining_cap = max(0.0, bank.capital - loss)
        if bid in initial_set:
            status = 'initial_default'
        elif remaining_cap <= 0:
            status = 'cascade_failed'
            failed_set.add(bid)
        elif loss > 0:
            status = 'stressed'
        else:
            status = 'resilient'
        nodes.append({
            'bank_id': bid,
            'name': bank.name,
            'assets': round(bank.assets, 2),
            'capital': round(bank.capital, 2),
            'lcr': round(bank.lcr, 3),
            'capital_ratio_pct': round(bank.capital_ratio * 100, 2),
            'systemic_score': round(float(scores.get(bid, 0.0)), 4),
            'cascade_loss': round(loss, 2),
            'remaining_capital': round(remaining_cap, 2),
            'status': status,
        })
    nodes.sort(key=lambda n: (-n['systemic_score'], n['bank_id']))

    edges = [
        {
            'lender': e.lender,
            'borrower': e.borrower,
            'amount': round(float(e.amount), 2),
            'triggered': e.borrower in failed_set,
        }
        for e in state.exposures
    ]

    n_nodes = max(len(nodes), 1)
    max_edges = n_nodes * (n_nodes - 1)
    density = len(edges) / max_edges if max_edges > 0 else 0.0

    return {
        'created_at': datetime.now(timezone.utc).isoformat(),
        'stressed': req.stressed,
        'lgd': req.lgd,
        'initial_failed': req.initial_failed,
        'nodes': nodes,
        'edges': edges,
        'summary': {
            'total_cascade_loss': round(sum(n['cascade_loss'] for n in nodes), 2),
            'failed_count': sum(1 for n in nodes if n['status'] in ('initial_default', 'cascade_failed')),
            'cascade_default_count': sum(1 for n in nodes if n['status'] == 'cascade_failed'),
            'stressed_count': sum(1 for n in nodes if n['status'] == 'stressed'),
            'total_exposures': round(sum(e['amount'] for e in edges), 2),
            'network_density': round(density, 3),
        },
    }


class MonteCarloRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    seed: int = 7
    stressed: bool = True
    iterations: int = Field(default=2000, ge=200, le=5000)
    correlation: float = Field(default=0.45, ge=0.0, le=0.95)
    lgd: float = Field(default=0.45, ge=0.10, le=1.0)
    macro_shock_sigma: float = Field(default=1.5, ge=0.0, le=4.0)


@router.post('/monte-carlo')
def monte_carlo_var(req: MonteCarloRequest):
    state = generate_state(seed=req.seed, stressed=req.stressed)
    bank_ids = list(state.banks.keys())
    n_banks = len(bank_ids)
    rng = np.random.default_rng(req.seed + 101)

    capitals = np.array([state.banks[b].capital for b in bank_ids], dtype=float)
    assets = np.array([state.banks[b].assets for b in bank_ids], dtype=float)
    npls = np.array([state.banks[b].npl_ratio for b in bank_ids], dtype=float)
    lcrs = np.array([state.banks[b].lcr for b in bank_ids], dtype=float)
    uninsured = np.array([state.banks[b].uninsured_deposit_share for b in bank_ids], dtype=float)

    # Exposure matrix: E[i, j] = exposure of lender i to borrower j
    idx = {b: i for i, b in enumerate(bank_ids)}
    exp_mat = np.zeros((n_banks, n_banks), dtype=float)
    for e in state.exposures:
        if e.lender in idx and e.borrower in idx:
            exp_mat[idx[e.lender], idx[e.borrower]] += e.amount

    # One-factor Gaussian copula latent asset returns
    rho = req.correlation
    z_sys = rng.standard_normal((req.iterations, 1)) - (req.macro_shock_sigma * 0.35)
    z_id = rng.standard_normal((req.iterations, n_banks))
    latent = np.sqrt(rho) * z_sys + np.sqrt(max(1.0 - rho, 0.0)) * z_id

    # Stress-adjusted credit & liquidity shock proportional to negative tail
    shock_mag = np.maximum(0.0, -latent)
    base_vol = 0.018 + npls * 0.45 + np.maximum(0.0, 1.0 - lcrs) * 0.04 + uninsured * 0.025
    direct_losses = assets * base_vol * shock_mag

    # Direct defaults
    defaulted = direct_losses >= capitals
    # One-round interbank contagion spillover
    spillover = (defaulted.astype(float) @ exp_mat.T) * req.lgd
    total_bank_losses = np.minimum(assets, direct_losses + spillover)
    final_defaulted = total_bank_losses >= capitals

    system_losses = total_bank_losses.sum(axis=1)
    defaults_per_iter = final_defaulted.sum(axis=1)

    var_95 = float(np.percentile(system_losses, 95))
    var_99 = float(np.percentile(system_losses, 99))
    cvar_95 = float(system_losses[system_losses >= var_95].mean()) if np.any(system_losses >= var_95) else var_95
    cvar_99 = float(system_losses[system_losses >= var_99].mean()) if np.any(system_losses >= var_99) else var_99

    counts, bin_edges = np.histogram(system_losses, bins=12)
    histogram = [
        {
            'bin_start': round(float(bin_edges[i]), 2),
            'bin_end': round(float(bin_edges[i + 1]), 2),
            'count': int(counts[i]),
        }
        for i in range(len(counts))
    ]

    bank_distress = []
    for i, bid in enumerate(bank_ids):
        b = state.banks[bid]
        bank_distress.append({
            'bank_id': bid,
            'name': b.name,
            'default_prob_pct': round(float(final_defaulted[:, i].mean() * 100), 2),
            'expected_loss': round(float(total_bank_losses[:, i].mean()), 2),
            'var_99_loss': round(float(np.percentile(total_bank_losses[:, i], 99)), 2),
            'capital': round(b.capital, 2),
        })
    bank_distress.sort(key=lambda x: (-x['default_prob_pct'], -x['expected_loss']))

    return {
        'created_at': datetime.now(timezone.utc).isoformat(),
        'iterations': req.iterations,
        'correlation': req.correlation,
        'lgd': req.lgd,
        'macro_shock_sigma': req.macro_shock_sigma,
        'metrics': {
            'mean_loss': round(float(system_losses.mean()), 2),
            'var_95': round(var_95, 2),
            'var_99': round(var_99, 2),
            'cvar_95': round(cvar_95, 2),
            'cvar_99': round(cvar_99, 2),
            'max_loss': round(float(system_losses.max()), 2),
            'prob_any_default_pct': round(float((defaults_per_iter >= 1).mean() * 100), 2),
            'prob_systemic_cascade_pct': round(float((defaults_per_iter >= 2).mean() * 100), 2),
        },
        'histogram': histogram,
        'bank_distress': bank_distress,
    }


class StressSuiteRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    seed: int = 7


REGIMES = [
    {
        'id': 'baseline',
        'name': 'Baseline Expansion',
        'vix': 15.0,
        'rate_shock_bps': 0,
        'asset_haircut_pct': 0.5,
        'uninsured_run_pct': 2.0,
    },
    {
        'id': 'recession',
        'name': 'Severe Macro Recession',
        'vix': 38.0,
        'rate_shock_bps': 150,
        'asset_haircut_pct': 3.2,
        'uninsured_run_pct': 10.0,
    },
    {
        'id': 'liquidity_freeze',
        'name': 'Interbank Liquidity Freeze',
        'vix': 45.0,
        'rate_shock_bps': 220,
        'asset_haircut_pct': 2.4,
        'uninsured_run_pct': 22.0,
    },
    {
        'id': 'sovereign_rate',
        'name': 'Sovereign & Rate Shock (+300 bps)',
        'vix': 34.0,
        'rate_shock_bps': 300,
        'asset_haircut_pct': 4.1,
        'uninsured_run_pct': 14.0,
    },
    {
        'id': 'ai_flash_run',
        'name': 'AI-Herding Flash Bank Run',
        'vix': 55.0,
        'rate_shock_bps': 280,
        'asset_haircut_pct': 3.6,
        'uninsured_run_pct': 35.0,
    },
]


@router.post('/stress-suite')
def macro_stress_suite(req: StressSuiteRequest):
    state = generate_state(seed=req.seed, stressed=True)
    results = []
    playbooks = []

    for regime in REGIMES:
        bank_rows = []
        cet1_breaches = 0
        lcr_breaches = 0
        total_shortfall = 0.0

        for bid, b in state.banks.items():
            credit_hit = b.assets * (regime['asset_haircut_pct'] / 100.0) * (0.7 + b.npl_ratio * 6.0)
            run_outflow = b.deposits * b.uninsured_deposit_share * (regime['uninsured_run_pct'] / 100.0)
            fire_sale_hit = max(0.0, run_outflow - b.liquid_assets * 0.5) * 0.18

            post_cap = max(0.0, b.capital - credit_hit - fire_sale_hit)
            post_assets = max(1.0, b.assets - credit_hit - fire_sale_hit - run_outflow * 0.5)
            post_cet1_pct = (post_cap / post_assets) * 100.0
            post_lcr = max(0.0, b.lcr * (1.0 - (run_outflow / max(b.liquid_assets, 1.0)) * 0.65))

            cet1_breach = post_cet1_pct < 8.0
            lcr_breach = post_lcr < 1.0
            if cet1_breach:
                cet1_breaches += 1
                total_shortfall += max(0.0, 0.08 * post_assets - post_cap)
            if lcr_breach:
                lcr_breaches += 1

            bank_rows.append({
                'bank_id': bid,
                'name': b.name,
                'post_cet1_pct': round(post_cet1_pct, 2),
                'post_lcr': round(post_lcr, 2),
                'cet1_breach': cet1_breach,
                'lcr_breach': lcr_breach,
            })

        severity = 'critical' if (cet1_breaches >= 2 or lcr_breaches >= 3) else ('warning' if (cet1_breaches or lcr_breaches) else 'pass')
        results.append({
            **regime,
            'severity': severity,
            'cet1_breaches': cet1_breaches,
            'lcr_breaches': lcr_breaches,
            'capital_shortfall': round(total_shortfall, 2),
            'banks': bank_rows,
        })

        if severity == 'critical':
            playbooks.append({
                'regime': regime['name'],
                'priority': 'HIGH',
                'actions': [
                    'Pre-position central bank discount-window & standing repo collateral immediately.',
                    'Activate uninsured-deposit liquidity monitoring and intraday outflow circuit breakers.',
                    'Restrict capital distributions and initiate supervisory capital restoration plans.',
                ],
            })
        elif severity == 'warning':
            playbooks.append({
                'regime': regime['name'],
                'priority': 'MEDIUM',
                'actions': [
                    'Increase HQLA Level 1 buffers and review counterparty concentration caps.',
                    'Conduct targeted liquidity coverage validation for flagged institutions.',
                ],
            })

    if not playbooks:
        playbooks.append({
            'regime': 'All Regimes',
            'priority': 'LOW',
            'actions': ['Continue standard Basel III CET1 and LCR supervisory monitoring.'],
        })

    return {
        'created_at': datetime.now(timezone.utc).isoformat(),
        'regimes': results,
        'playbooks': playbooks,
    }


@router.get('/ledger')
def ledger_explorer():
    from src.api import main as api_main
    with api_main.LEDGER_LOCK:
        valid = api_main.LEDGER.verify_chain()
        blocks = [blk.model_dump() for blk in api_main.LEDGER.chain]
    return {
        'height': len(blocks),
        'chain_valid': valid,
        'blocks': blocks,
    }
