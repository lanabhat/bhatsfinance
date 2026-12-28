from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from math import isfinite

from ledger.models import Transaction
from valuations.models import ValuationSnapshot


ZERO = Decimal('0.00')


def _signed_amount(transaction: Transaction) -> Decimal:
    return transaction.amount if transaction.direction == Transaction.Direction.INFLOW else -transaction.amount


def _signed_quantity(transaction: Transaction) -> Decimal:
    qty = transaction.quantity or Decimal('0')
    if transaction.transaction_type == Transaction.TransactionType.SELL:
        return -qty
    if transaction.transaction_type == Transaction.TransactionType.BUY:
        return qty
    return Decimal('0')


def compute_holding_cost_basis(
    household_id: int, instrument_id: int, investment_id: int | None, as_of: date,
) -> tuple[Decimal, Decimal]:
    """
    Returns (quantity, net_invested) for one (instrument, investment) holding
    key as of a date — the same running totals compute_holdings() computes
    for every holding in a household, scoped to a single one. Used to derive
    average cost per unit (net_invested / quantity) at the moment of a sale,
    without recomputing the whole household's holdings for every sell.
    """
    txs = Transaction.objects.filter(household_id=household_id, tx_date__lte=as_of)
    txs = txs.filter(investment_id=investment_id) if investment_id else txs.filter(instrument_id=instrument_id, investment__isnull=True)
    quantity = Decimal('0')
    net_invested = Decimal('0')
    for tx in txs:
        quantity += _signed_quantity(tx)
        net_invested += -_signed_amount(tx)
    return quantity, net_invested


def _latest_valuation(instrument_id: int, as_of: date):
    return (
        ValuationSnapshot.objects.filter(instrument_id=instrument_id, valuation_date__lte=as_of)
        .order_by('-valuation_date', '-id')
        .first()
    )


def _latest_valuations_by_instrument(instrument_ids, as_of: date) -> dict[int, ValuationSnapshot]:
    """Batch equivalent of calling _latest_valuation() once per instrument_id.

    A naive per-instrument query (one _latest_valuation() call per row) turns
    compute_holdings() into an N+1 that scales with instrument count — with
    ~140 instruments that's 140 extra round-trips on every single call, and
    compute_holdings() itself is invoked repeatedly per page load (directly,
    via allocation/category-breakdown/xirr, and once per member in
    members-networth). Instead, pull every candidate snapshot in one query,
    ordered so the first row seen per instrument is the latest.
    """
    instrument_ids = list(instrument_ids)
    if not instrument_ids:
        return {}
    snapshots = (
        ValuationSnapshot.objects
        .filter(instrument_id__in=instrument_ids, valuation_date__lte=as_of)
        .order_by('instrument_id', '-valuation_date', '-id')
    )
    latest: dict[int, ValuationSnapshot] = {}
    for snap in snapshots:
        if snap.instrument_id not in latest:
            latest[snap.instrument_id] = snap
    return latest


def _latest_valuations_by_holding(keys, as_of: date) -> dict[tuple[str, int], ValuationSnapshot]:
    """Same batching idea as _latest_valuations_by_instrument, but keyed by
    the same ('instrument'|'investment', id) tuples compute_holdings() groups
    transactions by, so a shell instrument's snapshots (keyed by investment_id)
    don't get confused with a regular instrument's snapshots (keyed by
    instrument_id, investment_id NULL)."""
    keys = list(keys)
    instrument_ids = [i for kind, i in keys if kind == 'instrument']
    investment_ids = [i for kind, i in keys if kind == 'investment']

    latest: dict[tuple[str, int], ValuationSnapshot] = {}

    if instrument_ids:
        snapshots = (
            ValuationSnapshot.objects
            .filter(instrument_id__in=instrument_ids, investment__isnull=True, valuation_date__lte=as_of)
            .order_by('instrument_id', '-valuation_date', '-id')
        )
        for snap in snapshots:
            key = ('instrument', snap.instrument_id)
            if key not in latest:
                latest[key] = snap

    if investment_ids:
        snapshots = (
            ValuationSnapshot.objects
            .filter(investment_id__in=investment_ids, valuation_date__lte=as_of)
            .order_by('investment_id', '-valuation_date', '-id')
        )
        for snap in snapshots:
            key = ('investment', snap.investment_id)
            if key not in latest:
                latest[key] = snap

    return latest


def _household_investment_share_map(household_id: int) -> dict[int, Decimal]:
    """Investment-level equivalent of _household_share_maps' instrument_share:
    summed allocation across active, net-worth-included members for each
    Investment (single member per Investment today, so this is always 0 or 1,
    but expressed as a share for symmetry with the instrument-level map and
    in case split ownership is added later)."""
    from core.models import Member
    from instruments.models import Investment

    included_member_ids = set(
        Member.objects.filter(
            household_id=household_id, is_active=True, include_in_networth=True,
        ).values_list('id', flat=True)
    )
    share: dict[int, Decimal] = {}
    for inv_id, member_id in Investment.objects.filter(instrument__household_id=household_id).values_list('id', 'member_id'):
        if member_id is None:
            continue  # unowned Investment — caller's default (factor 1, fully included) applies
        share[inv_id] = Decimal('1') if member_id in included_member_ids else Decimal('0')
    return share


def _household_share_maps(household_id: int) -> tuple[dict[int, Decimal], dict[int, Decimal]]:
    """Return (instrument_share, account_share) maps where each value is the
    summed allocation_percent (as a 0..1 Decimal) across active members with
    include_in_networth=True. Used to scale holdings/account balances in
    household-wide aggregates so excluded members are dropped naturally.

    Instruments/accounts with no ownership rows are absent from the map; callers
    treat a missing key as factor 1 (fully included)."""
    from core.models import Member
    from instruments.models import AccountOwnership, InstrumentOwnership

    included_member_ids = list(
        Member.objects.filter(
            household_id=household_id, is_active=True, include_in_networth=True,
        ).values_list('id', flat=True)
    )

    instrument_share: dict[int, Decimal] = {}
    for row in InstrumentOwnership.objects.filter(member_id__in=included_member_ids).values('instrument_id', 'allocation_percent'):
        instrument_share[row['instrument_id']] = (
            instrument_share.get(row['instrument_id'], Decimal('0'))
            + Decimal(str(row['allocation_percent'])) / Decimal('100')
        )

    account_share: dict[int, Decimal] = {}
    for row in AccountOwnership.objects.filter(member_id__in=included_member_ids).values('account_id', 'allocation_percent'):
        account_share[row['account_id']] = (
            account_share.get(row['account_id'], Decimal('0'))
            + Decimal(str(row['allocation_percent'])) / Decimal('100')
        )

    return instrument_share, account_share


def holding_display_name(h: dict) -> str:
    """Real scheme/fund name for a holding dict from compute_holdings(), falling
    back to the shell Instrument's name for holdings with no Investment (FD/bond/
    equity/etc.)."""
    return h['investment_name'] or h['instrument_name']


def compute_holdings(household_id: int, as_of: date, member_id: int | None = None, include_inactive: bool = False,
                     unscaled: bool = False) -> list[dict]:
    """
    Groups Transactions into one dict per holding. Most instrument types are
    still one Instrument = one holding (grouping key: instrument_id). For
    equity/mutual-fund instruments where `instrument` is a shared type-level
    shell (e.g. one household-wide "Equity" instrument) holding many distinct
    stocks/funds, `tx.investment` identifies the specific holding instead —
    grouping falls back to `investment_id` when it's set, so a shell
    instrument correctly produces one row per Investment rather than one row
    for the whole shell. Every holding dict still carries `instrument_id`/
    `instrument_name` (the shell's, for equity/MF) for backward-compatible
    type/category filtering, plus `investment_id`/`investment_name` (None
    for non-equity/MF holdings, where there's no finer grain than the
    instrument itself). Also carries `realized_gain_total` — the sum of
    every sell transaction's realized_gain for this holding (0 if none).
    A fully-exited position (quantity == 0 with prior activity) is still
    returned, not filtered out — callers wanting "closed positions" should
    check quantity == 0 themselves.

    Instruments marked is_active=False (e.g. an FD confirmed closed/matured
    during an SBI statement re-import) are excluded by default, mirroring the
    Account.is_active=True filter already applied to account balances in
    compute_networth — a closed FD's money has moved elsewhere and shouldn't
    keep counting toward net worth/allocation. Pass include_inactive=True for
    a single-instrument lookup (e.g. viewing one closed FD's own XIRR/CAGR
    history), where the caller explicitly wants that specific holding
    regardless of its active status.
    """
    txs = (
        Transaction.objects.filter(household_id=household_id, tx_date__lte=as_of, instrument__isnull=False)
        .select_related('instrument', 'investment')
        .order_by('tx_date', 'id')
    )
    if not include_inactive:
        txs = txs.filter(instrument__is_active=True)

    # Build allocation map for member filtering. Investment.member is the
    # per-holding equivalent of InstrumentOwnership for shell-instrument
    # holdings, so both maps are consulted — a holding with an Investment
    # uses that Investment's member; everything else uses InstrumentOwnership
    # as before.
    member_allocation: dict[int, Decimal] | None = None
    investment_member_allocation: dict[int, Decimal] | None = None
    household_instrument_share: dict[int, Decimal] | None = None
    household_investment_share: dict[int, Decimal] | None = None
    if member_id is not None:
        from instruments.models import Investment, InstrumentOwnership
        ownerships = InstrumentOwnership.objects.filter(member_id=member_id).values('instrument_id', 'allocation_percent')
        member_allocation = {o['instrument_id']: Decimal(str(o['allocation_percent'])) / Decimal('100') for o in ownerships}
        investment_ids = list(Investment.objects.filter(member_id=member_id).values_list('id', flat=True))
        investment_member_allocation = {i: Decimal('1') for i in investment_ids}
        from django.db.models import Q
        txs = txs.filter(
            Q(investment_id__in=investment_ids) | Q(investment__isnull=True, instrument_id__in=member_allocation.keys())
        )
    elif not unscaled:
        # Household view counts only the shares of members included in net worth;
        # unscaled=True keeps full values (e.g. an import's before/after summary).
        household_instrument_share, _ = _household_share_maps(household_id)
        household_investment_share = _household_investment_share_map(household_id)

    by_holding: dict[tuple[str, int], dict] = {}

    def _holding_key(tx: Transaction) -> tuple[str, int]:
        return ('investment', tx.investment_id) if tx.investment_id else ('instrument', tx.instrument_id)

    for tx in txs:
        key = _holding_key(tx)
        item = by_holding.setdefault(
            key,
            {
                'instrument_id': tx.instrument_id,
                'instrument_name': tx.instrument.name,
                'instrument_type': tx.instrument.instrument_type,
                # A holding's own category (e.g. Large Cap for one stock) wins over its shared shell's.
                'asset_category': (tx.investment.asset_category_id if tx.investment_id and tx.investment.asset_category_id
                                   else tx.instrument.asset_category_id),
                'asset_category_source': ('investment' if tx.investment_id and tx.investment.asset_category_id
                                          else 'instrument'),
                'investment_id': tx.investment_id,
                'investment_name': tx.investment.name if tx.investment_id else None,
                'quantity': Decimal('0'),
                'net_invested': Decimal('0'),
                'invested_since_snapshot': Decimal('0'),
                'realized_gain_total': Decimal('0'),
            },
        )
        item['quantity'] += _signed_quantity(tx)
        item['net_invested'] += -_signed_amount(tx)
        if tx.transaction_type == Transaction.TransactionType.SELL and tx.realized_gain is not None:
            item['realized_gain_total'] += tx.realized_gain

    valuations_by_key = _latest_valuations_by_holding(by_holding.keys(), as_of)

    # For market_value-based instruments (no NAV/unit_price — e.g. EPF/PPF/FD,
    # where a snapshot is only refreshed periodically), contributions made
    # after the snapshot's date would otherwise inflate net_invested with no
    # offsetting change to market_value, since the frozen snapshot can't know
    # about money added after it was taken. Roll those newer contributions
    # into market_value too (at face value — no growth assumed on money that
    # hasn't had time to earn anything yet), so gain% reflects real growth up
    # to the last snapshot rather than being diluted by recent contributions.
    for tx in txs:
        key = _holding_key(tx)
        valuation = valuations_by_key.get(key)
        if valuation is None or valuation.unit_price is not None:
            continue
        if tx.tx_date > valuation.valuation_date:
            by_holding[key]['invested_since_snapshot'] += -_signed_amount(tx)

    holdings = []
    for key, item in by_holding.items():
        valuation = valuations_by_key.get(key)
        quantity = item['quantity']
        if valuation and valuation.unit_price is not None:
            market_value = quantity * valuation.unit_price
        elif valuation and valuation.market_value is not None:
            market_value = valuation.market_value + item['invested_since_snapshot']
        else:
            market_value = item['net_invested']

        # Apply member allocation scaling
        kind, raw_id = key
        if kind == 'investment':
            if investment_member_allocation is not None:
                factor = investment_member_allocation.get(raw_id, Decimal('0'))
                market_value = market_value * factor
            elif household_investment_share is not None:
                factor = household_investment_share.get(raw_id, Decimal('1'))
                market_value = market_value * factor
        else:
            if member_allocation is not None:
                factor = member_allocation.get(raw_id, Decimal('1'))
                market_value = market_value * factor
            elif household_instrument_share is not None:
                # Household-wide: scale by summed share of members included in net worth.
                # Instruments with no ownership rows fall through (treated as fully included).
                factor = household_instrument_share.get(raw_id, Decimal('1'))
                market_value = market_value * factor

        item.pop('invested_since_snapshot', None)
        holdings.append(
            {
                **item,
                # Date of the latest valuation used above (None = never valued) — what
                # the Home "never valued / stale" counts and the Holdings filter both read.
                'last_valued_on': valuation.valuation_date if valuation else None,
                'quantity': quantity.quantize(Decimal('0.000001')),
                'market_value': market_value.quantize(Decimal('0.01')),
                'realized_gain_total': item['realized_gain_total'].quantize(Decimal('0.01')),
            }
        )

    return holdings


def compute_networth(household_id: int, as_of: date, member_id: int | None = None) -> Decimal:
    from instruments.models import Account
    from django.db.models import Sum

    holdings_total = sum((h['market_value'] for h in compute_holdings(household_id, as_of, member_id)), start=ZERO)

    # Build account allocation map for member filtering
    account_allocation: dict[int, Decimal] | None = None
    household_account_share: dict[int, Decimal] | None = None
    if member_id is not None:
        from instruments.models import AccountOwnership
        ao = AccountOwnership.objects.filter(member_id=member_id).values('account_id', 'allocation_percent')
        account_allocation = {o['account_id']: Decimal(str(o['allocation_percent'])) / Decimal('100') for o in ao}
    else:
        _, household_account_share = _household_share_maps(household_id)

    # Account balances: use the most recent ValuationSnapshot on or before as_of
    # as the anchor balance, then add/subtract only transactions after that date.
    # Falls back to opening_balance + all transactions if no snapshot exists.
    # Broker accounts are excluded: their holdings are already counted via instruments.
    accounts_qs = Account.objects.filter(household_id=household_id, is_active=True).exclude(account_type='broker')
    if account_allocation is not None:
        accounts_qs = accounts_qs.filter(id__in=account_allocation.keys())

    accounts_total = ZERO
    for account in accounts_qs:
        snapshot = (
            ValuationSnapshot.objects
            .filter(account=account, valuation_date__lte=as_of)
            .order_by('-valuation_date', '-id')
            .first()
        )
        if snapshot:
            anchor_balance = snapshot.balance
            anchor_date = snapshot.valuation_date
            txs = Transaction.objects.filter(account=account, tx_date__gt=anchor_date, tx_date__lte=as_of, affects_balance=True)
        else:
            anchor_balance = account.opening_balance
            anchor_date = None
            txs = Transaction.objects.filter(account=account, tx_date__lte=as_of, affects_balance=True)

        inflow = txs.filter(direction=Transaction.Direction.INFLOW).aggregate(s=Sum('amount'))['s'] or ZERO
        outflow = txs.filter(direction=Transaction.Direction.OUTFLOW).aggregate(s=Sum('amount'))['s'] or ZERO

        if account_allocation is not None:
            factor = account_allocation.get(account.id, Decimal('1'))
        elif household_account_share is not None:
            factor = household_account_share.get(account.id, Decimal('1'))
        else:
            factor = Decimal('1')
        if account.account_type == 'credit_card':
            outstanding = max(Decimal(str(outflow)) - Decimal(str(inflow)), ZERO)
            accounts_total -= outstanding * factor
        else:
            balance = anchor_balance + Decimal(str(inflow)) - Decimal(str(outflow))
            accounts_total += balance * factor

    return holdings_total + accounts_total


def compute_member_accounts(household_id: int, as_of: date, member_id: int) -> list[dict]:
    """Return account balances for a specific member (accounts they own via AccountOwnership)."""
    from instruments.models import Account, AccountOwnership
    from django.db.models import Sum

    ao = AccountOwnership.objects.filter(member_id=member_id).values('account_id', 'allocation_percent')
    account_allocation = {o['account_id']: Decimal(str(o['allocation_percent'])) / Decimal('100') for o in ao}
    if not account_allocation:
        return []

    accounts = Account.objects.filter(id__in=account_allocation.keys(), household_id=household_id, is_active=True).exclude(account_type='broker')
    result = []
    for account in accounts:
        snapshot = (
            ValuationSnapshot.objects
            .filter(account=account, valuation_date__lte=as_of)
            .order_by('-valuation_date', '-id')
            .first()
        )
        if snapshot:
            anchor_balance = Decimal(str(snapshot.balance))
            anchor_date = snapshot.valuation_date
            txs = Transaction.objects.filter(account=account, tx_date__gt=anchor_date, tx_date__lte=as_of, affects_balance=True)
        else:
            anchor_balance = account.opening_balance
            anchor_date = None
            txs = Transaction.objects.filter(account=account, tx_date__lte=as_of, affects_balance=True)

        inflow = Decimal(str(txs.filter(direction=Transaction.Direction.INFLOW).aggregate(s=Sum('amount'))['s'] or ZERO))
        outflow = Decimal(str(txs.filter(direction=Transaction.Direction.OUTFLOW).aggregate(s=Sum('amount'))['s'] or ZERO))
        factor = account_allocation.get(account.id, Decimal('1'))

        if account.account_type == 'credit_card':
            outstanding = max(outflow - inflow, ZERO)
            balance = -(outstanding * factor)
        else:
            balance = (anchor_balance + inflow - outflow) * factor

        result.append({
            'account_id': account.id,
            'account_name': account.name,
            'account_type': account.account_type,
            'balance': str(balance.quantize(Decimal('0.01'))),
            'allocation_percent': str(account_allocation[account.id] * 100),
        })
    return result


def compute_household_accounts(household_id: int, as_of: date) -> list[dict]:
    """Return balance for every active non-broker account in the household."""
    from instruments.models import Account
    from django.db.models import Sum

    accounts_qs = Account.objects.filter(household_id=household_id, is_active=True).exclude(account_type='broker')
    result = []
    for account in accounts_qs:
        snapshot = (
            ValuationSnapshot.objects
            .filter(account=account, valuation_date__lte=as_of)
            .order_by('-valuation_date', '-id')
            .first()
        )
        if snapshot:
            anchor_balance = Decimal(str(snapshot.balance))
            anchor_date = snapshot.valuation_date
            txs = Transaction.objects.filter(account=account, tx_date__gt=anchor_date, tx_date__lte=as_of, affects_balance=True)
        else:
            anchor_balance = account.opening_balance
            anchor_date = None
            txs = Transaction.objects.filter(account=account, tx_date__lte=as_of, affects_balance=True)

        inflow = Decimal(str(txs.filter(direction=Transaction.Direction.INFLOW).aggregate(s=Sum('amount'))['s'] or ZERO))
        outflow = Decimal(str(txs.filter(direction=Transaction.Direction.OUTFLOW).aggregate(s=Sum('amount'))['s'] or ZERO))

        if account.account_type == 'credit_card':
            outstanding = max(outflow - inflow, ZERO)
            balance = -outstanding
        else:
            balance = anchor_balance + inflow - outflow

        result.append({
            'account_id': account.id,
            'account_name': account.name,
            'account_type': account.account_type,
            'balance': str(balance.quantize(Decimal('0.01'))),
        })
    return result


def compute_members_networth(household_id: int, as_of: date) -> list[dict]:
    from core.models import Member
    members = Member.objects.filter(household_id=household_id, is_active=True)
    result = []
    for member in members:
        nw = compute_networth(household_id, as_of, member_id=member.id)
        result.append({
            'member_id': member.id,
            'member_name': member.full_name,
            'relation_type': member.relation_type,
            'networth': str(nw.quantize(Decimal('0.01'))),
            'include_in_networth': member.include_in_networth,
            'photo': member.photo,
        })
    return result


def compute_allocation(household_id: int, as_of: date) -> list[dict]:
    holdings = compute_holdings(household_id, as_of)
    grouped: dict[str, Decimal] = {}
    for h in holdings:
        grouped[h['instrument_type']] = grouped.get(h['instrument_type'], ZERO) + h['market_value']
    total = sum(grouped.values(), start=ZERO)
    rows = []
    for instrument_type, value in grouped.items():
        ratio = Decimal('0.00') if total == ZERO else (value / total * Decimal('100')).quantize(Decimal('0.01'))
        rows.append({'instrument_type': instrument_type, 'market_value': value, 'allocation_percent': ratio})
    rows.sort(key=lambda x: x['market_value'], reverse=True)
    return rows


_FACT_TYPE_LABELS = {
    'equity': 'Stock', 'etf': 'ETF', 'mutual_fund': 'Mutual Fund', 'sip': 'Mutual Fund', 'fd': 'FD', 'rd': 'RD', 'bond': 'Bond',
    'epf': 'EPF', 'ppf': 'PPF', 'nps': 'NPS', 'gold': 'Gold', 'real_estate': 'Real Estate', 'lending': 'Lending',
    'cash': 'Cash', 'vehicle': 'Vehicle', 'insurance': 'Insurance', 'other': 'Other',
}
_SUB_CATEGORY_CLASS = {
    'debt': 'Debt', 'equity': 'Equity', 'liquid': 'Cash', 'retirement': 'Retirement', 'hybrid': 'Hybrid',
    'gold': 'Gold', 'real_asset': 'Real estate', 'other': 'Other',
}
_TYPE_CLASS = {
    'fd': 'Debt', 'rd': 'Debt', 'bond': 'Debt', 'lending': 'Debt', 'epf': 'Retirement', 'ppf': 'Retirement',
    'nps': 'Retirement', 'gold': 'Gold', 'real_estate': 'Real estate', 'cash': 'Cash', 'equity': 'Equity',
}
_FUND_CLASS = {'equity': 'Equity', 'debt': 'Debt', 'hybrid': 'Hybrid', 'commodities': 'Gold', 'gold': 'Gold'}
_ETF_CLASS = {'equity': 'Equity', 'debt': 'Debt', 'gold': 'Gold', 'other': 'Other'}
_CAP_LABELS = {'large_cap': 'Large Cap', 'mid_cap': 'Mid Cap', 'small_cap': 'Small Cap', 'multi': 'Multi-cap'}


def compute_allocation_facts(household_id: int, as_of: date) -> dict:
    """Flat rows for the Analytics dashboard: one per holding x member (plus an
    "Unassigned" row for whatever no included member owns, and Savings & Cash rows
    from positive account balances), each tagged with every dimension the dashboard
    cross-filters on: type, category, asset class, market cap, classification,
    provider. The browser does all filtering and aggregation on these rows."""
    from core.models import Member
    from fund_data.market_cap import cap_for_fund, etf_asset_class
    from instruments.models import Account, AssetCategory, Instrument, Investment, MutualFundDetails

    members = list(Member.objects.filter(household_id=household_id, is_active=True).order_by('id'))
    categories = {c.id: c for c in AssetCategory.objects.filter(household_id=household_id)}

    household = compute_holdings(household_id, as_of)
    per_member = {m.id: compute_holdings(household_id, as_of, member_id=m.id) for m in members}
    all_holdings = household + [h for hs in per_member.values() for h in hs]
    instruments = {
        i.id: i for i in Instrument.objects.filter(id__in={h['instrument_id'] for h in all_holdings})
        .select_related('default_account')
    }
    inv_ids = {h['investment_id'] for h in all_holdings if h['investment_id']}
    investments = {i.id: i for i in Investment.objects.filter(id__in=inv_ids)}
    fund_details = {d.investment_id: d for d in MutualFundDetails.objects.filter(investment_id__in=inv_ids)}

    def describe(h: dict) -> dict:
        inst = instruments.get(h['instrument_id'])
        inv = investments.get(h['investment_id']) if h['investment_id'] else None
        kind = h['instrument_type']
        name = (inv.name if inv else None) or h['instrument_name']
        market_cap, provider = '—', '—'
        if kind in ('mutual_fund', 'sip'):
            d = fund_details.get(h['investment_id'])
            asset_class = _FUND_CLASS.get(((d.fund_category if d else '') or '').strip().lower(), 'Other')
            classification = (d.fund_sub_category or d.fund_category) if d else 'Unclassified fund'
            cap = cap_for_fund(d.fund_sub_category, d.fund_category) if d else ''
            market_cap = _CAP_LABELS.get(cap or '', '—')
            provider = (d.amc if d else '') or '—'
        elif kind == 'equity':
            cap = inv.market_cap if inv else ''
            market_cap = _CAP_LABELS.get(cap, '—')
            asset_class = 'Equity'
            classification = market_cap if cap else 'Stocks (unclassified)'
        elif kind == 'etf':
            cap = inv.market_cap if inv else ''
            market_cap = _CAP_LABELS.get(cap, '—')
            asset_class = _ETF_CLASS[etf_asset_class(name)]
            if asset_class == 'Equity':
                classification = f'{market_cap} ETF' if cap else 'Equity ETF'
            else:
                classification = f'{asset_class} ETF'
        else:
            sub = inst.sub_category if inst else ''
            asset_class = _SUB_CATEGORY_CLASS.get(sub) or _TYPE_CLASS.get(kind, 'Other')
            classification = asset_class
            if inst and inst.default_account and inst.default_account.institution_name:
                provider = inst.default_account.institution_name
        cat = categories.get(h['asset_category'])
        return {
            'type': _FACT_TYPE_LABELS.get(kind, kind.replace('_', ' ').title()),
            'instrument_type': kind,
            'category': cat.name if cat else 'Uncategorised',
            'category_color': cat.color if cat else '',
            'asset_class': asset_class,
            'market_cap': market_cap,
            'classification': classification or '—',
            'provider': provider,
            'holding': name,
        }

    rows: list[dict] = []

    def add(member_id, member_name, included, h, value, invested):
        if value <= 0:
            return
        rows.append({
            'member_id': member_id, 'member': member_name, 'included': included, **describe(h),
            'value': float(round(value, 2)), 'invested': float(round(max(invested, ZERO), 2)),
        })

    def key(h):
        return (h['investment_id'] or 0, h['instrument_id'])

    included_value: dict = {}
    for m in members:
        for h in per_member[m.id]:
            if h['instrument_type'] == 'liability':
                continue
            add(m.id, m.full_name, m.include_in_networth, h, h['market_value'], h['net_invested'])
            if m.include_in_networth:
                included_value[key(h)] = included_value.get(key(h), ZERO) + h['market_value']
    for h in household:
        if h['instrument_type'] == 'liability':
            continue
        rest = h['market_value'] - included_value.get(key(h), ZERO)
        if rest > Decimal('1'):  # ignore rounding dust
            share = rest / h['market_value'] if h['market_value'] else ZERO
            add(None, 'Unassigned', True, h, rest, h['net_invested'] * share)

    # Savings & cash: positive balances (credit cards and other negatives are left out).
    institutions = dict(Account.objects.filter(household_id=household_id).values_list('id', 'institution_name'))
    owned: dict = {}
    for m in members:
        for a in compute_member_accounts(household_id, as_of, m.id):
            balance = Decimal(a['balance'])
            if a['account_type'] == 'credit_card' or balance <= 0:
                continue
            if m.include_in_networth:
                owned[a['account_id']] = owned.get(a['account_id'], ZERO) + balance
            rows.append(_account_fact(m.id, m.full_name, m.include_in_networth, a, balance, institutions))
    for a in compute_household_accounts(household_id, as_of):
        balance = Decimal(a['balance']) - owned.get(a['account_id'], ZERO)
        if a['account_type'] != 'credit_card' and balance > Decimal('1'):
            rows.append(_account_fact(None, 'Unassigned', True, a, balance, institutions))

    return {
        'as_of': as_of,
        'members': [{'id': m.id, 'name': m.full_name, 'included': m.include_in_networth} for m in members],
        'rows': rows,
    }


def _account_fact(member_id, member_name, included, account: dict, balance: Decimal, institutions: dict) -> dict:
    return {
        'member_id': member_id, 'member': member_name, 'included': included,
        'type': 'Savings & Cash', 'instrument_type': 'account_cash',
        'category': 'Savings & Cash', 'category_color': '',
        'asset_class': 'Cash', 'market_cap': '—',
        'classification': 'Wallets' if account['account_type'] in ('other', 'cash') else 'Savings',
        'provider': institutions.get(account['account_id']) or '—', 'holding': account['account_name'],
        'value': float(round(balance, 2)), 'invested': float(round(balance, 2)),
    }


MARKET_CAP_ROWS = [
    ('large_cap', 'Large Cap'), ('mid_cap', 'Mid Cap'), ('small_cap', 'Small Cap'),
    ('multi', 'Multi-cap / other equity'), ('unclassified', 'Not classified'),
]


def compute_market_cap_split(household_id: int, as_of: date, member_id: int | None = None) -> dict:
    """Equity exposure by market cap, stocks and funds together.

    Stocks/ETFs use Investment.market_cap (set from NSE index lists, see
    fund_data/market_cap.py); funds use their MutualFundDetails sub-category —
    flexi/multi-cap, ELSS and sectoral funds count as "multi". Debt, liquid,
    hybrid and gold holdings aren't equity and are left out of the total."""
    from fund_data.market_cap import cap_for_fund, etf_asset_class
    from instruments.models import Investment, MutualFundDetails

    holdings = [h for h in compute_holdings(household_id, as_of, member_id) if h['market_value'] > 0]
    inv_ids = [h['investment_id'] for h in holdings if h['investment_id']]
    stock_caps = dict(Investment.objects.filter(id__in=inv_ids).values_list('id', 'market_cap'))
    fund_details = {
        d.investment_id: d for d in MutualFundDetails.objects.filter(investment_id__in=inv_ids)
    }

    rows = {key: {'key': key, 'label': label, 'stocks': ZERO, 'funds': ZERO, 'holdings': []} for key, label in MARKET_CAP_ROWS}
    for h in holdings:
        if h['instrument_type'] in ('equity', 'etf'):
            kind = 'stock'
            cap = stock_caps.get(h['investment_id'], '') if h['investment_id'] else ''
            if h['instrument_type'] == 'etf' and etf_asset_class(h['investment_name'] or '') != 'equity':
                continue  # debt/gold ETF: not equity exposure
        elif h['instrument_type'] in ('mutual_fund', 'sip'):
            kind = 'fund'
            details = fund_details.get(h['investment_id'])
            cap = cap_for_fund(details.fund_sub_category, details.fund_category) if details else ''
            if cap is None:
                continue  # debt / hybrid / gold fund
        else:
            continue
        row = rows[cap or 'unclassified']
        row['stocks' if kind == 'stock' else 'funds'] += h['market_value']
        row['holdings'].append({'name': h['investment_name'] or h['instrument_name'], 'value': h['market_value'], 'kind': kind})

    total = sum((r['stocks'] + r['funds'] for r in rows.values()), start=ZERO)
    out = []
    for key, _label in MARKET_CAP_ROWS:
        r = rows[key]
        value = r['stocks'] + r['funds']
        if not value:
            continue
        r['holdings'].sort(key=lambda x: x['value'], reverse=True)
        out.append({
            **r,
            'total': value.quantize(Decimal('0.01')),
            'stocks': r['stocks'].quantize(Decimal('0.01')),
            'funds': r['funds'].quantize(Decimal('0.01')),
            'percent': float(round(value / total * 100, 2)) if total else 0.0,
        })
    return {'as_of': as_of, 'total': total.quantize(Decimal('0.01')), 'rows': out}


def compute_category_breakdown(household_id: int, as_of: date, member_id: int | None = None) -> list[dict]:
    """Group holdings market_value by AssetCategory — the holding's own category
    (e.g. Large Cap for one stock) when set, else its instrument's. Holdings with
    neither go to Uncategorised."""
    from instruments.models import AssetCategory
    holdings = compute_holdings(household_id, as_of, member_id)
    if not holdings:
        return []

    categories = {c.id: c for c in AssetCategory.objects.filter(household_id=household_id)}

    grouped: dict = {}
    for h in holdings:
        cat = categories.get(h['asset_category'])
        if cat:
            key = cat.id
            if key not in grouped:
                grouped[key] = {'category_id': cat.id, 'category_name': cat.name,
                                'color': cat.color, 'icon_name': cat.icon_name, 'total': ZERO}
        else:
            key = None
            if key not in grouped:
                grouped[key] = {'category_id': None, 'category_name': 'Uncategorised',
                                'color': '#94a3b8', 'icon_name': '', 'total': ZERO}
        grouped[key]['total'] += h['market_value']

    total_all = sum(g['total'] for g in grouped.values()) or ZERO
    result = []
    for g in grouped.values():
        pct = (g['total'] / total_all * Decimal('100')).quantize(Decimal('0.01')) if total_all else ZERO
        result.append({
            'category_id': g['category_id'],
            'category_name': g['category_name'],
            'color': g['color'],
            'icon_name': g['icon_name'],
            'market_value': str(g['total'].quantize(Decimal('0.01'))),
            'allocation_percent': str(pct),
        })
    result.sort(key=lambda x: Decimal(x['market_value']), reverse=True)
    return result


def compute_rebalancing(household_id: int, as_of: date) -> dict:
    """Current vs target allocation per AssetCategory, with buy/sell suggestions.

    Liabilities are dropped entirely from the rebalancing view (a loan isn't an
    asset class to allocate into). Instruments with include_in_rebalancing=False
    are also excluded from the base, but their value is reported separately via
    excluded_value so the user can see what's deliberately left out — unlike
    liabilities, these are still real assets, just ones the user opted out of
    targeting. Both groups still show up normally everywhere else (holdings,
    net worth) — this function only affects the rebalancing math.
    """
    from instruments.models import AllocationTarget, Instrument

    holdings = compute_holdings(household_id, as_of)
    if not holdings:
        return {'total_portfolio_value': str(ZERO), 'excluded_value': str(ZERO), 'rows': []}

    instrument_ids = [h['instrument_id'] for h in holdings]
    instruments_by_id = {
        inst.id: inst
        for inst in Instrument.objects.filter(id__in=instrument_ids).select_related('asset_category')
    }

    included_holdings = []
    excluded_value = ZERO
    for h in holdings:
        inst = instruments_by_id.get(h['instrument_id'])
        if inst is None:
            continue
        if inst.instrument_type == Instrument.InstrumentType.LIABILITY:
            continue
        if not inst.include_in_rebalancing:
            excluded_value += h['market_value']
            continue
        included_holdings.append(h)

    from instruments.models import AssetCategory
    categories = {c.id: c for c in AssetCategory.objects.filter(household_id=household_id)}

    grouped: dict = {}
    for h in included_holdings:
        cat = categories.get(h['asset_category'])  # the holding's own category, else its instrument's
        key = cat.id if cat else None
        if key not in grouped:
            grouped[key] = {
                'category_id': key,
                'category_name': cat.name if cat else 'Uncategorised',
                'color': cat.color if cat else '#94a3b8',
                'current_value': ZERO,
            }
        grouped[key]['current_value'] += h['market_value']

    total = sum(g['current_value'] for g in grouped.values()) or ZERO

    targets = list(
        AllocationTarget.objects.filter(household_id=household_id).select_related('asset_category')
    )
    for t in targets:
        key = t.asset_category_id
        if key not in grouped:
            grouped[key] = {
                'category_id': key,
                'category_name': t.asset_category.name,
                'color': t.asset_category.color,
                'current_value': ZERO,
            }
    target_by_category = {t.asset_category_id: t.target_percent for t in targets}

    rows = []
    for key, entry in grouped.items():
        current_value = entry['current_value']
        current_percent = (current_value / total * Decimal('100')).quantize(Decimal('0.01')) if total else ZERO
        target_percent = target_by_category.get(key, ZERO)
        target_value = (total * target_percent / Decimal('100')).quantize(Decimal('0.01'))
        drift_percent = (current_percent - target_percent).quantize(Decimal('0.01'))
        delta_value = (target_value - current_value).quantize(Decimal('0.01'))
        suggested_action = 'buy' if delta_value > ZERO else ('sell' if delta_value < ZERO else 'hold')

        rows.append({
            'category_id': entry['category_id'],
            'category_name': entry['category_name'],
            'color': entry['color'],
            'current_value': str(current_value.quantize(Decimal('0.01'))),
            'current_percent': str(current_percent),
            'target_percent': str(target_percent),
            'target_value': str(target_value),
            'drift_percent': str(drift_percent),
            'suggested_action': suggested_action,
            'suggested_amount': str(abs(delta_value)),
        })

    rows.sort(key=lambda r: abs(Decimal(r['drift_percent'])), reverse=True)
    return {
        'total_portfolio_value': str(total.quantize(Decimal('0.01'))),
        'excluded_value': str(excluded_value.quantize(Decimal('0.01'))),
        'rows': rows,
    }


def compute_holdings_history(household_id: int, instrument_type: str | None = None, member_id: int | None = None) -> list[dict]:
    """Return a time series of {date, invested, current} for holdings of a given instrument type.

    Data points are the distinct valuation dates present in ValuationSnapshot for matching
    instruments. For each date we sum:
      - net_invested: cumulative buy-minus-sell amounts up to that date
      - current:      sum of latest ValuationSnapshot market_value per instrument as of that date

    Rather than re-querying "latest snapshot per instrument" and re-scanning all
    transactions for every date in the series (an O(dates x instruments) query
    pattern that turns into thousands of round-trips with years of history and
    a large instrument count), all snapshots/transactions are fetched once up
    front and walked with per-instrument cursors that only advance forward as
    `d` increases — each snapshot/transaction row is visited at most once
    across the whole date series.
    """
    # Holdings are keyed like compute_holdings(): ('investment', id) for a fund/stock
    # under a shared shell instrument, else ('instrument', id). Keying by instrument
    # alone would sum every fund's units under the Mutual Fund shell and price them
    # all with whichever single fund's NAV was snapshotted last.
    qs = ValuationSnapshot.objects.filter(
        household_id=household_id,
        instrument__isnull=False,
        instrument__is_active=True,
    )
    if instrument_type:
        qs = qs.filter(instrument__instrument_type=instrument_type)

    dates = sorted(qs.values_list('valuation_date', flat=True).distinct())
    if not dates:
        return []

    # Pre-fetch all relevant transactions once
    tx_qs = Transaction.objects.filter(
        household_id=household_id,
        instrument__isnull=False,
        instrument__is_active=True,
    ).select_related('instrument').order_by('tx_date', 'id')
    if instrument_type:
        tx_qs = tx_qs.filter(instrument__instrument_type=instrument_type)

    # Member allocation scaling — same two maps compute_holdings() consults.
    member_allocation: dict[int, Decimal] | None = None
    member_investment_ids: set[int] | None = None
    household_instrument_share: dict[int, Decimal] | None = None
    household_investment_share: dict[int, Decimal] | None = None
    if member_id is not None:
        from django.db.models import Q
        from instruments.models import Investment, InstrumentOwnership
        ownerships = InstrumentOwnership.objects.filter(member_id=member_id).values('instrument_id', 'allocation_percent')
        member_allocation = {o['instrument_id']: Decimal(str(o['allocation_percent'])) / Decimal('100') for o in ownerships}
        member_investment_ids = set(Investment.objects.filter(member_id=member_id).values_list('id', flat=True))
        tx_qs = tx_qs.filter(
            Q(investment_id__in=member_investment_ids) | Q(investment__isnull=True, instrument_id__in=member_allocation.keys())
        )
    else:
        household_instrument_share, _ = _household_share_maps(household_id)
        household_investment_share = _household_investment_share_map(household_id)

    def _key(row) -> tuple[str, int]:
        return ('investment', row.investment_id) if row.investment_id else ('instrument', row.instrument_id)

    def _factor(key: tuple[str, int]) -> Decimal:
        kind, raw_id = key
        if kind == 'investment':
            if member_investment_ids is not None:
                return Decimal('1') if raw_id in member_investment_ids else Decimal('0')
            return household_investment_share.get(raw_id, Decimal('1'))
        if member_allocation is not None:
            return member_allocation.get(raw_id, Decimal('1'))
        return household_instrument_share.get(raw_id, Decimal('1'))

    all_txs = list(tx_qs)

    # Pre-fetch every snapshot once (not just distinct dates), grouped per
    # instrument and sorted ascending so we can walk each instrument's list
    # forward in lockstep with the date series via a single cursor.
    snap_qs = qs.order_by('instrument_id', 'investment_id', 'valuation_date', 'id')
    snaps_by_key: dict[tuple[str, int], list[ValuationSnapshot]] = {}
    for snap in snap_qs:
        snaps_by_key.setdefault(_key(snap), []).append(snap)
    snap_cursor: dict[tuple[str, int], int] = {k: 0 for k in snaps_by_key}
    latest_snap: dict[tuple[str, int], ValuationSnapshot] = {}

    # Running per-holding quantity/net-invested, updated as the transaction cursor advances.
    tx_cursor = 0
    running_qty: dict[tuple[str, int], Decimal] = {}
    running_invested: dict[tuple[str, int], Decimal] = {}
    net_invested = ZERO
    keys_seen: set[tuple[str, int]] = set()

    result = []
    for d in dates:
        while tx_cursor < len(all_txs) and all_txs[tx_cursor].tx_date <= d:
            tx = all_txs[tx_cursor]
            key = _key(tx)
            net_invested += -_signed_amount(tx) * _factor(key)
            keys_seen.add(key)
            running_qty[key] = running_qty.get(key, ZERO) + _signed_quantity(tx)
            running_invested[key] = running_invested.get(key, ZERO) + -_signed_amount(tx)
            tx_cursor += 1

        for key, i in list(snap_cursor.items()):
            snaps = snaps_by_key[key]
            n = len(snaps)
            if i >= n:
                continue
            while i < n and snaps[i].valuation_date <= d:
                latest_snap[key] = snaps[i]
                i += 1
            snap_cursor[key] = i

        current = ZERO
        for key in keys_seen:
            snap = latest_snap.get(key)
            if snap is None:
                # No valuation snapshot recorded for this holding (e.g. EPF,
                # PPF, a personal loan given, gratuity) — mirror compute_holdings()'s
                # fallback of treating cost basis as current value, rather than
                # silently dropping it to 0. Otherwise its full invested amount
                # still counts on the "invested" side while contributing nothing
                # to "current", fabricating a paper loss.
                val = running_invested.get(key, ZERO)
            elif snap.unit_price is not None:
                val = running_qty.get(key, ZERO) * snap.unit_price
            elif snap.market_value is not None:
                val = snap.market_value
            else:
                val = running_invested.get(key, ZERO)
            current += val * _factor(key)

        result.append({
            'date': d.isoformat(),
            'invested': float(net_invested.quantize(Decimal('0.01'))),
            'current': float(current.quantize(Decimal('0.01'))),
        })

    return result


# Shared with ledger.filters.TransactionFilter's cashflow_bucket param so the
# "click a cash-flow bar -> see its transactions" drill-down matches this
# function's bucketing exactly.
CASHFLOW_INCOME_TYPES = {
    Transaction.TransactionType.SALARY,
    Transaction.TransactionType.DIVIDEND,
    Transaction.TransactionType.INTEREST,
    Transaction.TransactionType.TAX_REFUND,
    Transaction.TransactionType.LOAN_DISBURSAL,
    Transaction.TransactionType.DEPOSIT,
}
CASHFLOW_EXPENSE_TYPES = {
    Transaction.TransactionType.WITHDRAWAL,
    Transaction.TransactionType.EMI,
    Transaction.TransactionType.TAX_PAYMENT,
    Transaction.TransactionType.PREMIUM,
}


def compute_cashflow(household_id: int, year: int, month: int | None = None) -> list[dict]:
    """Return monthly income/expense/savings summary for a given year (optionally single month)."""
    from collections import defaultdict

    INCOME_TYPES = CASHFLOW_INCOME_TYPES
    EXPENSE_TYPES = CASHFLOW_EXPENSE_TYPES

    qs = Transaction.objects.filter(household_id=household_id, tx_date__year=year)
    if month:
        qs = qs.filter(tx_date__month=month)

    by_month: dict[str, dict] = defaultdict(lambda: {'income': ZERO, 'expense': ZERO, 'investment': ZERO})

    for tx in qs:
        # internal_transfer/tracking rows aren't funded by this period's income
        # (e.g. an FD/lump-sum buy sourced from pre-existing savings), so they
        # shouldn't reduce the reported savings figure.
        if tx.classification in (Transaction.Classification.INTERNAL_TRANSFER, Transaction.Classification.TRACKING):
            continue
        key = tx.tx_date.strftime('%Y-%m')
        if tx.transaction_type in INCOME_TYPES:
            by_month[key]['income'] += tx.amount
        elif tx.transaction_type in EXPENSE_TYPES:
            by_month[key]['expense'] += tx.amount
        elif tx.transaction_type == Transaction.TransactionType.BUY:
            by_month[key]['investment'] += tx.amount

    result = []
    for m_key in sorted(by_month):
        row = by_month[m_key]
        income = row['income']
        expense = row['expense']
        investment = row['investment']
        result.append({
            'month': m_key,
            'income': float(income),
            'expense': float(expense),
            'investment': float(investment),
            'savings': float(income - expense - investment),
        })
    return result


_GRANULARITY_LIMITS = {'day': 90, 'week': 52, 'month': 60}
_GRANULARITY_FORMATS = {'day': '%Y-%m-%d', 'week': '%Y-%m-%d', 'month': '%Y-%m'}


def _trunc_fn(granularity: str):
    from django.db.models.functions import TruncDay, TruncMonth, TruncWeek
    return {'day': TruncDay, 'week': TruncWeek, 'month': TruncMonth}[granularity]('tx_date')


def compute_spend_analytics(
    household_id: int,
    months: int = 12,
    classification: str | None = None,
    granularity: str = 'month',
    periods: int | None = None,
) -> dict:
    """Return transaction analytics for a trailing window, bucketed by `granularity`
    ('day', 'week', or 'month').

    `periods` is the window length expressed in units of `granularity` (e.g.
    30 for 30 days, 8 for 8 weeks, 12 for 12 months). `months` is kept as a
    backward-compatible alias for `periods` when granularity='month'.

    When `classification` is given (e.g. 'spend', 'income') only that type
    is included. When None, all classifications are included.
    The by_category breakdown groups by spend_category for spend-only queries,
    and by classification for all-transactions queries.
    """
    from datetime import date as _date, timedelta
    from django.db.models import Sum
    from ledger.models import Transaction

    granularity = granularity if granularity in _GRANULARITY_LIMITS else 'month'
    today = _date.today()
    periods = periods if periods is not None else months
    periods = max(1, min(periods, _GRANULARITY_LIMITS[granularity]))
    date_fmt = _GRANULARITY_FORMATS[granularity]

    if granularity == 'day':
        window_start = today - timedelta(days=periods - 1)
    elif granularity == 'week':
        window_start = today - timedelta(weeks=periods - 1)
    else:
        year = today.year
        month_idx = today.month - (periods - 1)
        while month_idx <= 0:
            month_idx += 12
            year -= 1
        window_start = _date(year, month_idx, 1)

    qs = Transaction.objects.filter(
        household_id=household_id,
        tx_date__gte=window_start,
    )
    if classification == 'spend':
        # Include blank-classification outflows that have a spend_category — they're effectively spends
        from django.db.models import Q
        qs = qs.filter(Q(classification='spend') | Q(classification='', direction='outflow', spend_category__gt=''))
    elif classification:
        qs = qs.filter(classification=classification)

    # Only count outflow legs (spend/tracking/transfer debit side) and inflow legs (income/transfer credit side).
    # Using outflow-only for spend keeps correction reversals from cancelling the original amount.
    outflow_qs = qs.filter(direction='outflow')
    inflow_qs = qs.filter(direction='inflow')

    def _period_amounts(queryset):
        return (
            queryset.annotate(m=_trunc_fn(granularity))
            .values('m')
            .annotate(amount=Sum('amount'))
            .order_by('m')
        )

    if classification == 'income':
        amount_qs = inflow_qs
    elif classification in ('spend', 'tracking', None):
        # For "all", aggregate per-classification correctly via by_month_category below
        amount_qs = outflow_qs if classification else qs
    else:
        amount_qs = outflow_qs

    by_month_rows = _period_amounts(outflow_qs if not classification else amount_qs)
    by_month = [
        {'month': row['m'].strftime(date_fmt), 'amount': float(row['amount'] or 0)}
        for row in by_month_rows
    ]

    # Breakdown: by spend_category when filtering to spend; by classification otherwise
    if classification == 'spend':
        from expenses.models import ExpenseCategory
        cat_labels = dict(
            ExpenseCategory.objects.filter(household_id=household_id).values_list('key', 'label')
        )
        by_category_rows = (
            outflow_qs.values('spend_category')
            .annotate(amount=Sum('amount'))
            .order_by('-amount')
        )
        by_category = [
            {
                'category': row['spend_category'] or '',
                'label': cat_labels.get(row['spend_category'] or '') or row['spend_category'] or 'Uncategorised',
                'amount': float(row['amount'] or 0),
            }
            for row in by_category_rows
        ]
    elif classification == 'income':
        cls_labels = {'income': 'Income'}
        by_category_rows = (
            inflow_qs.values('classification')
            .annotate(amount=Sum('amount'))
            .order_by('-amount')
        )
        by_category = [
            {
                'category': row['classification'] or '',
                'label': cls_labels.get(row['classification'] or '', 'Other'),
                'amount': float(row['amount'] or 0),
            }
            for row in by_category_rows
        ]
    else:
        # "All" mode: group by classification, use outflow for spend/tracking/transfer, inflow for income
        cls_labels = {'spend': 'Spend', 'income': 'Income', 'internal_transfer': 'Transfer', 'tracking': 'Tracking', '': 'Uncategorised'}
        cls_amounts: dict[str, float] = {}
        for row in outflow_qs.values('classification').annotate(s=Sum('amount')):
            if row['classification'] != 'income':
                cls_amounts[row['classification'] or ''] = float(row['s'] or 0)
        for row in inflow_qs.filter(classification='income').values('classification').annotate(s=Sum('amount')):
            cls_amounts['income'] = float(row['s'] or 0)
        by_category = [
            {'category': k, 'label': cls_labels.get(k, k or 'Other'), 'amount': v}
            for k, v in sorted(cls_amounts.items(), key=lambda x: -x[1])
            if v > 0
        ]

    # By member: outflow for spend/tracking, inflow for income, outflow for all
    member_qs = inflow_qs if classification == 'income' else outflow_qs
    by_member_rows = (
        member_qs.values('member_id', 'member__full_name')
        .annotate(amount=Sum('amount'))
        .order_by('-amount')
    )
    by_member = [
        {
            'member_id': row['member_id'],
            'name': row['member__full_name'] or 'Unassigned',
            'amount': float(row['amount'] or 0),
        }
        for row in by_member_rows
    ]

    # by_month_category: for "all", break out each classification with correct direction
    group_field = 'spend_category' if classification == 'spend' else 'classification'
    if not classification:
        # Build per-classification amounts (per period) with correct direction per classification
        mc_rows = []
        for row in (
            outflow_qs.exclude(classification='income')
            .annotate(m=_trunc_fn(granularity))
            .values('m', 'classification')
            .annotate(amount=Sum('amount'))
            .order_by('m', 'classification')
        ):
            mc_rows.append({
                'month': row['m'].strftime(date_fmt),
                'category': row['classification'] or '',
                'amount': float(row['amount'] or 0),
            })
        for row in (
            inflow_qs.filter(classification='income')
            .annotate(m=_trunc_fn(granularity))
            .values('m', 'classification')
            .annotate(amount=Sum('amount'))
            .order_by('m', 'classification')
        ):
            mc_rows.append({
                'month': row['m'].strftime(date_fmt),
                'category': 'income',
                'amount': float(row['amount'] or 0),
            })
        by_month_category = mc_rows
    else:
        direction_qs = inflow_qs if classification == 'income' else outflow_qs
        by_month_category_rows = (
            direction_qs.annotate(m=_trunc_fn(granularity))
            .values('m', group_field)
            .annotate(amount=Sum('amount'))
            .order_by('m', group_field)
        )
        by_month_category = [
            {
                'month': row['m'].strftime(date_fmt),
                'category': row[group_field] or '',
                'amount': float(row['amount'] or 0),
            }
            for row in by_month_category_rows
        ]

    total_qs = inflow_qs if classification == 'income' else outflow_qs
    total = float(total_qs.aggregate(s=Sum('amount'))['s'] or 0)

    return {
        'by_month': by_month,
        'by_category': by_category,
        'by_member': by_member,
        'by_month_category': by_month_category,
        'total': total,
        'classification': classification or 'all',
        'window': {
            'start': window_start.isoformat(),
            'end': today.isoformat(),
            'months': months,
            'granularity': granularity,
            'periods': periods,
        },
    }


def _xnpv(rate: float, flows: list[tuple[date, float]]) -> float:
    if rate <= -1:
        return float('inf')
    start = flows[0][0]
    return sum(amount / ((1 + rate) ** ((d - start).days / 365.0)) for d, amount in flows)


def _xirr(flows: list[tuple[date, float]]) -> float:
    guess = 0.12
    for _ in range(100):
        value = _xnpv(guess, flows)
        derivative = (_xnpv(guess + 1e-6, flows) - value) / 1e-6
        if derivative == 0:
            break
        next_guess = guess - value / derivative
        if not isfinite(next_guess):
            break
        if abs(next_guess - guess) < 1e-10:
            return next_guess
        guess = next_guess
    return guess


def _latest_valuation_for_holding(kind: str, raw_id: int, as_of: date):
    """Like _latest_valuation(), but for either an instrument_id or an
    investment_id — mirrors compute_holdings()'s ('instrument'|'investment', id)
    holding key so CAGR/XIRR can look up the right snapshot for a fund/folio
    living under a shared shell instrument, not just a standalone instrument."""
    if kind == 'investment':
        return (
            ValuationSnapshot.objects.filter(investment_id=raw_id, valuation_date__lte=as_of)
            .order_by('-valuation_date', '-id')
            .first()
        )
    return _latest_valuation(raw_id, as_of)


def compute_cagr(household_id: int, as_of: date, period_months: int, instrument_id: int | None = None, investment_id: int | None = None) -> float | None:
    """Simple point-to-point CAGR over a fixed period ending at as_of — NOT
    money-weighted like compute_xirr(). (end_value / start_value) ** (365/days) - 1.

    For a single holding, "value" is the fund's own NAV/unit price (not the
    position's total market value) — total value moves with new contributions
    as well as fund performance, which would make CAGR spike whenever a
    contribution landed inside the lookback window even though nothing about
    the fund's own growth changed. NAV isolates the fund's actual performance.
    Household-wide (no instrument_id/investment_id) has no single per-unit
    price to track, so it falls back to total market value across all holdings.

    `investment_id` selects one specific fund/folio living under a shared
    type-level shell Instrument (e.g. one MF/SIP scheme under the household's
    single "Mutual Fund" Instrument) — pass it instead of instrument_id for
    those holdings; `instrument_id` alone still works for holdings that are
    their own Instrument (equity, FD, etc.), matching prior behaviour.

    Returns None (never extrapolates or fabricates) when the holding didn't
    exist yet, or had zero value, at the start of the period — a fund bought
    2 months ago has no meaningful 3-year CAGR.
    """
    period_days = period_months * 30
    start_date = as_of - timedelta(days=period_days)

    if investment_id is not None:
        kind, raw_id = 'investment', investment_id
    elif instrument_id is not None:
        kind, raw_id = 'instrument', instrument_id
    else:
        kind, raw_id = None, None

    if kind is not None:
        # Require the position to already exist at start_date — a NAV lookup
        # alone can't tell "held zero units" from "held some," and CAGR for a
        # period before the holding existed would be fabricated.
        held_at_start = any(
            (h['investment_id'] == raw_id if kind == 'investment' else (h['instrument_id'] == raw_id and h['investment_id'] is None))
            and h['quantity'] > 0
            for h in compute_holdings(household_id, start_date, include_inactive=True)
        )
        if not held_at_start:
            return None

        start_snap = _latest_valuation_for_holding(kind, raw_id, start_date)
        end_snap = _latest_valuation_for_holding(kind, raw_id, as_of)
        if not start_snap or not end_snap or start_snap.unit_price is None or end_snap.unit_price is None:
            return None
        start_value: Decimal | None = start_snap.unit_price if start_snap.unit_price > ZERO else None
        end_value: Decimal | None = end_snap.unit_price if end_snap.unit_price > ZERO else None
    else:
        def _value_at(target_date: date) -> Decimal | None:
            total = sum((h['market_value'] for h in compute_holdings(household_id, target_date)), start=ZERO)
            return total if total > ZERO else None

        start_value = _value_at(start_date)
        end_value = _value_at(as_of)

    if start_value is None or end_value is None:
        return None

    years = (as_of - start_date).days / 365.0
    if years <= 0:
        return None

    try:
        cagr = (float(end_value) / float(start_value)) ** (1 / years) - 1
    except (ZeroDivisionError, ValueError, OverflowError):
        return None
    return round(cagr, 6)


def compute_xirr(household_id: int, as_of: date, instrument_id: int | None = None, investment_id: int | None = None) -> float | None:
    """`investment_id` selects one specific fund/folio under a shared
    type-level shell Instrument (e.g. an MF/SIP scheme under the household's
    single "Mutual Fund" Instrument); `instrument_id` alone still selects a
    standalone holding (equity, FD, etc.) as before."""
    tx_query = Transaction.objects.filter(household_id=household_id, tx_date__lte=as_of).exclude(
        transaction_type=Transaction.TransactionType.WITHDRAWAL
    )
    if investment_id:
        tx_query = tx_query.filter(investment_id=investment_id)
    elif instrument_id:
        tx_query = tx_query.filter(instrument_id=instrument_id, investment__isnull=True)
    else:
        tx_query = tx_query.filter(instrument__isnull=False)

    flows = [(tx.tx_date, float(_signed_amount(tx))) for tx in tx_query.order_by('tx_date', 'id')]
    if not flows:
        return None

    if investment_id:
        terminal = sum(
            (h['market_value'] for h in compute_holdings(household_id, as_of, include_inactive=True) if h['investment_id'] == investment_id),
            start=ZERO,
        )
    elif instrument_id:
        terminal = sum(
            (h['market_value'] for h in compute_holdings(household_id, as_of, include_inactive=True) if h['instrument_id'] == instrument_id and h['investment_id'] is None),
            start=ZERO,
        )
    else:
        terminal = sum((h['market_value'] for h in compute_holdings(household_id, as_of)), start=ZERO)
    if terminal:
        flows.append((as_of, float(terminal)))

    # Needs both a negative (invested) and a positive (returned/current-value)
    # flow to solve for a rate at all — checked only after the terminal value is
    # appended, since a buy-only holding (the common case: no sells yet) is
    # legitimately all-outflow until its current market value supplies the
    # offsetting positive flow.
    if all(amount >= 0 for _, amount in flows) or all(amount <= 0 for _, amount in flows):
        return None

    try:
        return round(_xirr(flows), 6)
    except Exception:
        return None


# 3M/6M/1Y/3Y/5Y is the fixed period set the fund performance view reports —
# 3M/6M/1Y read as "short term", 3Y/5Y as "long term", matching how rebalancing
# decisions are usually framed. (label, months) so the API response is
# self-describing without the frontend hardcoding the same list separately.
CAGR_PERIODS: list[tuple[str, int]] = [
    ('3M', 3),
    ('6M', 6),
    ('1Y', 12),
    ('3Y', 36),
    ('5Y', 60),
]


def compute_fund_performance(household_id: int, as_of: date) -> list[dict]:
    """Per-fund distribution %, XIRR, and CAGR across the standard periods —
    the primitive the Fund Performance page and its charts are built from.

    Only mutual_fund/sip holdings are included: CAGR's NAV-based math (see
    compute_cagr) needs a per-unit price, which plain equities/other
    instrument types in this codebase don't consistently carry. MF/SIP
    holdings are Investments living under the household's shared "Mutual
    Fund" Instrument shell — each row here is one Investment (fund/folio),
    identified by investment_id, not by the (shared) instrument_id.
    """
    from instruments.models import Instrument, MutualFundDetails

    holdings = compute_holdings(household_id, as_of)
    fund_holdings = [h for h in holdings if h['instrument_type'] in (Instrument.InstrumentType.MUTUAL_FUND, Instrument.InstrumentType.SIP)]
    if not fund_holdings:
        return []

    total_value = sum((h['market_value'] for h in fund_holdings), start=ZERO)
    investment_ids = [h['investment_id'] for h in fund_holdings if h['investment_id']]
    mf_details_by_investment = {
        d.investment_id: d
        for d in MutualFundDetails.objects.filter(investment_id__in=investment_ids)
    }

    rows = []
    for h in fund_holdings:
        instrument_id = h['instrument_id']
        investment_id = h['investment_id']
        allocation_percent = (
            Decimal('0.00') if total_value == ZERO
            else (h['market_value'] / total_value * Decimal('100')).quantize(Decimal('0.01'))
        )
        details = mf_details_by_investment.get(investment_id)
        xirr_kwargs = {'investment_id': investment_id} if investment_id else {'instrument_id': instrument_id}
        rows.append({
            'instrument_id': instrument_id,
            'investment_id': investment_id,
            'instrument_name': holding_display_name(h),
            'fund_category': details.fund_category if details else '',
            'fund_sub_category': details.fund_sub_category if details else '',
            'market_value': h['market_value'],
            'net_invested': h['net_invested'],
            'allocation_percent': allocation_percent,
            'xirr': compute_xirr(household_id, as_of, **xirr_kwargs),
            'cagr': {label: compute_cagr(household_id, as_of, months, **xirr_kwargs) for label, months in CAGR_PERIODS},
        })
    rows.sort(key=lambda r: r['market_value'], reverse=True)
    return rows


_DUP_FILLER_WORDS = {'fund', 'plan', 'option', 'the', 'ltd', 'limited', 'scheme'}
QUANTITY_TRACKED_TYPES = {'equity', 'etf', 'mutual_fund', 'sip', 'bond'}
STALE_AFTER_DAYS = 30


def _normalise_holding_name(name: str) -> str:
    import re
    words = re.split(r'[^a-z0-9]+', name.lower().replace('&', ' and '))
    return ''.join(w for w in words if w and w not in _DUP_FILLER_WORDS)


def _pending_sms_breakdown(household_id: int) -> dict:
    """Pending SMS split by what they are (as read by sms_ingestion.extract), with the
    dates they arrived on — transactions to approve and balance updates, newest first
    (old phone history is the least useful to review). Messages that haven't been
    read yet (arrived before the reader) are counted apart; OTPs, promotions,
    reminders and failed payments are left out."""
    from django.utils import timezone

    from sms_ingestion.extract import TRANSACTION_KINDS
    from sms_ingestion.models import SmsMessage

    groups = {'transactions': [], 'balances': []}
    unread = 0
    pending = (
        SmsMessage.objects.filter(household_id=household_id, status=SmsMessage.STATUS_PENDING)
        .order_by('-received_at', '-id').values('id', 'received_at', 'template_key', 'raw_payload')
    )
    for m in pending:
        kind = m['template_key']
        if not kind:
            unread += 1
        elif kind in TRANSACTION_KINDS or kind == 'investment_debit':
            groups['transactions'].append(m)
        elif kind == 'balance':
            groups['balances'].append(m)

    def summarise(msgs: list[dict]) -> dict:
        by_date: dict[str, list[int]] = {}
        for m in msgs:
            day = timezone.localtime(m['received_at']).date().isoformat()
            by_date.setdefault(day, []).append(m['id'])
        recent_days = sorted(by_date, reverse=True)[:7]
        return {
            'count': len(msgs),
            'first_date': min(by_date) if by_date else None,
            'last_date': max(by_date) if by_date else None,
            'ids': [m['id'] for m in msgs][:500],
            'by_date': [{'date': d, 'count': len(by_date[d]), 'ids': by_date[d]} for d in recent_days],
        }

    result = {k: summarise(v) for k, v in groups.items()}
    result['balances']['recorded'] = sum(
        1 for m in groups['balances'] if (m['raw_payload'] or {}).get('balance_snapshot_id'))
    result['unread'] = unread
    return result


def compute_attention(household_id: int, as_of: date) -> dict:
    """Counts of things that need the user, for the Home "Needs attention" card."""
    from gmail_ingestion.models import GmailProcessedMessage
    from instruments.models import Instrument, Investment
    from sms_ingestion.models import SmsMessage

    holdings = [
        h for h in compute_holdings(household_id, as_of)
        if not (h['instrument_type'] in QUANTITY_TRACKED_TYPES and h['quantity'] == 0)
    ]

    stale_cutoff = as_of - timedelta(days=STALE_AFTER_DAYS)
    stale = never = 0
    for h in holdings:
        last = h['last_valued_on']
        if last is None:
            never += 1
        elif last < stale_cutoff:
            stale += 1

    mf_types = [Instrument.InstrumentType.MUTUAL_FUND, Instrument.InstrumentType.SIP]
    unlinked_funds = Investment.objects.filter(
        instrument__household_id=household_id, instrument__instrument_type__in=mf_types,
        instrument__is_active=True, external_fund__isnull=True,
    ).count()

    groups: dict[tuple, list[str]] = {}
    for inv in Investment.objects.filter(instrument__household_id=household_id, instrument__is_active=True).select_related('instrument'):
        key = (inv.instrument.instrument_type, inv.member_id, _normalise_holding_name(inv.name))
        groups.setdefault(key, []).append(inv.folio_no)
    duplicate_groups = sum(
        1 for folios in groups.values()
        if len(folios) > 1 and not (all(folios) and len(set(folios)) == len(folios))
    )

    return {
        'stale_holdings': stale,
        'never_valued': never,
        'unlinked_funds': unlinked_funds,
        'uncategorised': sum(1 for h in holdings if not h['asset_category']),
        'duplicate_groups': duplicate_groups,
        'pending_sms': SmsMessage.objects.filter(household_id=household_id, status=SmsMessage.STATUS_PENDING).count(),
        'pending_sms_breakdown': _pending_sms_breakdown(household_id),
        'pending_gmail': GmailProcessedMessage.objects.filter(household_id=household_id, status=GmailProcessedMessage.STATUS_PENDING).count(),
    }
