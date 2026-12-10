"""``portfolio.extension`` — the domain services + impure edges.

Write side: ``InvestmentAccountingService`` (``post_buy``/``post_sell``/
``post_dividend``, moved from ``services/investment_accounting.py``) and
``PositionService`` (reconcile).

Read side (#1643): the holdings/P&L query service (``holdings.py``, moved
from ``services/portfolio.py``), allocation breakdowns (``allocation.py``),
performance metrics (``performance.py``), and the investment performance
report-schedule assembly (``performance_report.py``). All FX conversion goes
through ``pricing``'s published surface — never ``services.fx``.

Scope discovery (#1641): ``discovery.py`` publishes ``active_stock_symbols``
and ``position_currencies`` — portfolio's answers to "what does this user
hold", composed by the delivery layer into the scopes passed to ``pricing``'s
crawl.
"""

from __future__ import annotations

from src.portfolio.extension.accounting import (
    InvestmentAccountingResult,
    InvestmentAccountingService,
    list_dividend_incomes_in_period,
)
from src.portfolio.extension.allocation import (
    get_asset_class_allocation,
    get_geography_allocation,
    get_sector_allocation,
)
from src.portfolio.extension.brokerage_import import (
    BrokerageImportResult,
    BrokeragePositionImportService,
)
from src.portfolio.extension.discovery import active_stock_symbols, position_currencies
from src.portfolio.extension.holdings import PortfolioService, portfolio_service
from src.portfolio.extension.performance import (
    calculate_dividend_yield,
    calculate_money_weighted_return,
    calculate_time_weighted_return,
    calculate_xirr,
)
from src.portfolio.extension.performance_report import (
    build_investment_performance_report_schedule,
)
from src.portfolio.extension.portfolio_market import (
    build_portfolio_market_adjustment_lines,
    held_on,
    load_portfolio_positions,
    portfolio_basis_for_positions,
    portfolio_eval_date,
    portfolio_market_adjustment_lines_from_basis,
    portfolio_market_basis_by_account,
    split_cost_basis_and_residual,
)
from src.portfolio.extension.trade_matching import (
    find_matching_posted_investment_trade_entry_id,
    has_matching_posted_investment_trade,
    import_payload_brokerage_positions,
    known_user_asset_identifiers,
)

__all__ = [
    "BrokerageImportResult",
    "BrokeragePositionImportService",
    "InvestmentAccountingResult",
    "InvestmentAccountingService",
    "PortfolioService",
    "active_stock_symbols",
    "build_investment_performance_report_schedule",
    "build_portfolio_market_adjustment_lines",
    "calculate_dividend_yield",
    "calculate_money_weighted_return",
    "calculate_time_weighted_return",
    "calculate_xirr",
    "find_matching_posted_investment_trade_entry_id",
    "get_asset_class_allocation",
    "get_geography_allocation",
    "get_sector_allocation",
    "has_matching_posted_investment_trade",
    "held_on",
    "import_payload_brokerage_positions",
    "known_user_asset_identifiers",
    "list_dividend_incomes_in_period",
    "load_portfolio_positions",
    "portfolio_basis_for_positions",
    "portfolio_eval_date",
    "portfolio_market_adjustment_lines_from_basis",
    "portfolio_market_basis_by_account",
    "portfolio_service",
    "position_currencies",
    "split_cost_basis_and_residual",
]
