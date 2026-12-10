"""Portfolio service — async and sync."""

from __future__ import annotations

import logging

from ssi_sdk.config import Config
from ssi_sdk.constant import (
    DEFAULT_PAGE,
    DEFAULT_SIZE,
    EP_ACCOUNT_BALANCE,
    EP_ACCOUNT_PPMMR,
    EP_ORDER_HISTORY,
    EP_POSITIONS,
)
from ssi_sdk.enums import OrderStatus
from ssi_sdk.exceptions import ValidationError
from ssi_sdk.models import (
    PPMMR,
    AccountBalance,
    AccountBalanceRequest,
    AllDerivativePosition,
    DerivativeAccountBalance,
    DerivativePosition,
    DerivativePPMMR,
    EquityAccountBalance,
    EquityPosition,
    EquityPPMMR,
    Order,
    OrderBook,
    OrderBookRequest,
    Position,
    PositionsRequest,
    PPMMRRequest,
)
from ssi_sdk.transport.rest_client import AsyncRestClient, RestClient
from ssi_sdk.utils import require_non_empty, today_date_str

logger = logging.getLogger("ssi_sdk.services.portfolio")


# ── shared logic ─────────────────────────────────────────────


def _build_balance_params(client_id: str, account_no: str) -> dict:
    """Build query params for the account balance request."""
    return AccountBalanceRequest(client_id=client_id, account_no=account_no).to_dict()


def _opt_text(value: object) -> str | None:
    """Trimmed text for an optional filter; ``None`` (so it is not sent) when absent or blank.

    An enum member (``OrderStatus``) gives its ``value``. The HTTP client URL-encodes the
    result; nothing is concatenated into a URL here.
    """
    if value is None:
        return None
    text = str(getattr(value, "value", value)).strip()
    return text or None


def _require_flag(value: object, name: str) -> bool:
    """A real ``bool`` (a string such as ``"false"`` would silently count as true)."""
    if not isinstance(value, bool):
        raise ValidationError(f"{name} must be a bool")
    return value


def _build_order_book_params(
    account_no: str,
    from_date: str | None,
    to_date: str | None,
    symbol: str | None = None,
    order_status: OrderStatus | str | None = None,
) -> dict:
    """Build query params for the order book request.

    ``symbol`` and ``order_status`` are sent only when they hold a value.
    """
    return OrderBookRequest(
        account_no=account_no,
        from_date=from_date,
        to_date=to_date,
        page=DEFAULT_PAGE,
        size=DEFAULT_SIZE,
        symbol=_opt_text(symbol),
        order_status=_opt_text(order_status),
    ).to_dict()


def _build_positions_params(
    client_id: str | None, account_no: str | None, query_summary: bool = True
) -> dict:
    """Build query params for the positions request.

    ``querySummary`` is always sent explicitly (default ``True``, as before) rather than left to
    the server default. The value is passed to the server as is; the SDK gives it no meaning.
    """
    return PositionsRequest(
        client_id=client_id,
        account_no=account_no,
        query_summary=_require_flag(query_summary, "querySummary"),
    ).to_dict()


def _build_ppmmr_params(account_no: str | None) -> dict:
    """Build query params for the PPMMR request."""
    return PPMMRRequest(account_no=account_no).to_dict()


# ── async class ──────────────────────────────────────────────


class AsyncPortfolioService:
    """Async portfolio operations."""

    def __init__(self, rest_client: AsyncRestClient, config: Config):
        """Initialize the service with an async REST client and config."""
        self._rest = rest_client
        self._client_id = config.client_id

    async def _get_balance(self, account_no: str) -> AccountBalance:
        """Fetch the combined account balance for the account."""
        params = _build_balance_params(self._client_id, account_no)
        data = await self._rest.get(EP_ACCOUNT_BALANCE, params=params)
        return AccountBalance.from_dict(data)

    async def get_equity_balance(self, account_no: str) -> EquityAccountBalance:
        """Get the equity account balance for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The equity portion of the account balance.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (await self._get_balance(account_no)).equity

    async def get_derivative_balance(self, account_no: str) -> DerivativeAccountBalance:
        """Get the derivative account balance for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The derivative portion of the account balance.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (await self._get_balance(account_no)).derivative

    async def _get_order_book(
        self,
        account_no: str,
        from_date: str | None = None,
        to_date: str | None = None,
        symbol: str | None = None,
        order_status: OrderStatus | str | None = None,
    ) -> OrderBook:
        """Fetch the order book for the account within the date range."""
        params = _build_order_book_params(account_no, from_date, to_date, symbol, order_status)
        data = await self._rest.get(EP_ORDER_HISTORY, params=params)
        return OrderBook.from_dict(data)

    async def get_today_orders(
        self,
        account_no: str,
        symbol: str | None = None,
        order_status: OrderStatus | str | None = None,
    ) -> list[Order]:
        """Get today's orders for a trading account.

        Args:
            account_no: Trading account number.
            symbol: Optional ticker filter passed to the server; not sent when ``None`` or blank.
            order_status: Optional order-status filter (an ``OrderStatus`` or its code) passed to
                the server; not sent when ``None`` or blank.
        Returns:
            The list of orders placed today.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        today = today_date_str()
        return (
            await self._get_order_book(
                account_no, from_date=today, to_date=today, symbol=symbol, order_status=order_status
            )
        ).orders

    async def get_historical_orders(
        self,
        account_no: str,
        from_date: str,
        to_date: str,
        symbol: str | None = None,
        order_status: OrderStatus | str | None = None,
    ) -> list[Order]:
        """Get historical orders for a trading account within a date range.

        Args:
            account_no: Trading account number.
            from_date: Start date in "YYYY/MM/DD" format.
            to_date: End date in "YYYY/MM/DD" format.
            symbol: Optional ticker filter passed to the server; not sent when ``None`` or blank.
            order_status: Optional order-status filter (an ``OrderStatus`` or its code) passed to
                the server; not sent when ``None`` or blank.
        Returns:
            The list of orders placed within the date range.
        Raises:
            ValidationError: If account_no, from_date, or to_date is empty.
        """
        require_non_empty(account_no, "accountNo")
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return (
            await self._get_order_book(
                account_no,
                from_date=from_date,
                to_date=to_date,
                symbol=symbol,
                order_status=order_status,
            )
        ).orders

    async def _get_positions(
        self,
        client_id: str | None = None,
        account_no: str | None = None,
        query_summary: bool = True,
    ) -> Position:
        """Fetch the combined positions for the account."""
        params = _build_positions_params(client_id, account_no, query_summary)
        data = await self._rest.get(EP_POSITIONS, params=params)
        return Position.from_dict(data, account_no or "")

    async def get_equity_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[EquityPosition]:
        """Get equity positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of equity positions.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (
            await self._get_positions(
                client_id=self._client_id, account_no=account_no, query_summary=query_summary
            )
        ).equity

    async def get_derivative_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[AllDerivativePosition]:
        """Get all derivative positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of all derivative positions (open and closed).
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (
            await self._get_positions(
                client_id=self._client_id, account_no=account_no, query_summary=query_summary
            )
        ).derivative

    async def get_open_derivative_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[DerivativePosition]:
        """Get open derivative positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of open derivative positions.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (
            await self._get_positions(
                client_id=self._client_id, account_no=account_no, query_summary=query_summary
            )
        ).derivative.open_positions

    async def get_closed_derivative_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[DerivativePosition]:
        """Get closed derivative positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of closed derivative positions.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (
            await self._get_positions(
                client_id=self._client_id, account_no=account_no, query_summary=query_summary
            )
        ).derivative.closed_positions

    async def _get_ppmmr(self, account_no: str | None = None) -> PPMMR:
        """Fetch the combined PPMMR for the account."""
        params = _build_ppmmr_params(account_no)
        data = await self._rest.get(EP_ACCOUNT_PPMMR, params=params)
        return PPMMR.from_dict(data)

    async def get_equity_ppmmr(self, account_no: str) -> EquityPPMMR:
        """Get equity purchasing power and maintenance margin ratio for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The equity purchasing power and maintenance margin ratio.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (await self._get_ppmmr(account_no=account_no)).equity

    async def get_derivative_ppmmr(self, account_no: str) -> DerivativePPMMR:
        """Get derivative purchasing power and maintenance margin ratio for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The derivative purchasing power and maintenance margin ratio.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return (await self._get_ppmmr(account_no=account_no)).derivative


# ── sync class ───────────────────────────────────────────────


class PortfolioService:
    """Synchronous portfolio operations."""

    def __init__(self, rest_client: RestClient, config: Config):
        """Initialize the service with a sync REST client and config."""
        self._rest = rest_client
        self._client_id = config.client_id

    def _get_balance(self, account_no: str) -> AccountBalance:
        """Fetch the combined account balance for the account."""
        params = _build_balance_params(self._client_id, account_no)
        data = self._rest.get(EP_ACCOUNT_BALANCE, params=params)
        return AccountBalance.from_dict(data)

    def get_equity_balance(self, account_no: str) -> EquityAccountBalance:
        """Get the equity account balance for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The equity portion of the account balance.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_balance(account_no).equity

    def get_derivative_balance(self, account_no: str) -> DerivativeAccountBalance:
        """Get the derivative account balance for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The derivative portion of the account balance.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_balance(account_no).derivative

    def _get_order_book(
        self,
        account_no: str,
        from_date: str | None = None,
        to_date: str | None = None,
        symbol: str | None = None,
        order_status: OrderStatus | str | None = None,
    ) -> OrderBook:
        """Fetch the order book for the account within the date range."""
        params = _build_order_book_params(account_no, from_date, to_date, symbol, order_status)
        data = self._rest.get(EP_ORDER_HISTORY, params=params)
        return OrderBook.from_dict(data)

    def get_today_orders(
        self,
        account_no: str,
        symbol: str | None = None,
        order_status: OrderStatus | str | None = None,
    ) -> list[Order]:
        """Get today's orders for a trading account.

        Args:
            account_no: Trading account number.
            symbol: Optional ticker filter passed to the server; not sent when ``None`` or blank.
            order_status: Optional order-status filter (an ``OrderStatus`` or its code) passed to
                the server; not sent when ``None`` or blank.
        Returns:
            The list of orders placed today.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        today = today_date_str()
        return self._get_order_book(
            account_no, from_date=today, to_date=today, symbol=symbol, order_status=order_status
        ).orders

    def get_historical_orders(
        self,
        account_no: str,
        from_date: str,
        to_date: str,
        symbol: str | None = None,
        order_status: OrderStatus | str | None = None,
    ) -> list[Order]:
        """Get historical orders for a trading account within a date range.

        Args:
            account_no: Trading account number.
            from_date: Start date in "YYYY/MM/DD" format.
            to_date: End date in "YYYY/MM/DD" format.
            symbol: Optional ticker filter passed to the server; not sent when ``None`` or blank.
            order_status: Optional order-status filter (an ``OrderStatus`` or its code) passed to
                the server; not sent when ``None`` or blank.
        Returns:
            The list of orders placed within the date range.
        Raises:
            ValidationError: If account_no, from_date, or to_date is empty.
        """
        require_non_empty(account_no, "accountNo")
        require_non_empty(from_date, "fromDate")
        require_non_empty(to_date, "toDate")
        return self._get_order_book(
            account_no,
            from_date=from_date,
            to_date=to_date,
            symbol=symbol,
            order_status=order_status,
        ).orders

    def _get_positions(
        self,
        client_id: str | None = None,
        account_no: str | None = None,
        query_summary: bool = True,
    ) -> Position:
        """Fetch the combined positions for the account."""
        params = _build_positions_params(client_id, account_no, query_summary)
        data = self._rest.get(EP_POSITIONS, params=params)
        return Position.from_dict(data, account_no or "")

    def get_equity_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[EquityPosition]:
        """Get equity positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of equity positions.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_positions(
            client_id=self._client_id, account_no=account_no, query_summary=query_summary
        ).equity

    def get_derivative_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[AllDerivativePosition]:
        """Get all derivative positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of all derivative positions (open and closed).
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_positions(
            client_id=self._client_id, account_no=account_no, query_summary=query_summary
        ).derivative

    def get_open_derivative_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[DerivativePosition]:
        """Get open derivative positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of open derivative positions.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_positions(
            client_id=self._client_id, account_no=account_no, query_summary=query_summary
        ).derivative.open_positions

    def get_closed_derivative_positions(
        self, account_no: str, query_summary: bool = True
    ) -> list[DerivativePosition]:
        """Get closed derivative positions for a trading account.

        Args:
            account_no: Trading account number.
            query_summary: ``querySummary`` passed to the server (default ``True``, as before);
                must be a ``bool`` (else ``ValidationError``); the SDK does not interpret
                ``False``.
        Returns:
            The list of closed derivative positions.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_positions(
            client_id=self._client_id, account_no=account_no, query_summary=query_summary
        ).derivative.closed_positions

    def _get_ppmmr(self, account_no: str | None = None) -> PPMMR:
        """Fetch the combined PPMMR for the account."""
        params = _build_ppmmr_params(account_no)
        data = self._rest.get(EP_ACCOUNT_PPMMR, params=params)
        return PPMMR.from_dict(data)

    def get_equity_ppmmr(self, account_no: str) -> EquityPPMMR:
        """Get equity purchasing power and maintenance margin ratio for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The equity purchasing power and maintenance margin ratio.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_ppmmr(account_no=account_no).equity

    def get_derivative_ppmmr(self, account_no: str) -> DerivativePPMMR:
        """Get derivative purchasing power and maintenance margin ratio for a trading account.

        Args:
            account_no: Trading account number.
        Returns:
            The derivative purchasing power and maintenance margin ratio.
        Raises:
            ValidationError: If account_no is empty.
        """
        require_non_empty(account_no, "accountNo")
        return self._get_ppmmr(account_no=account_no).derivative
