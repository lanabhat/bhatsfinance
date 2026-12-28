"""Shared SMS <-> PendingTransaction <-> ledger.Transaction approval engine.

Both entry points (approving from Transactions -> Pending review and approving
from SMS -> Messages / Review) plus manual backfill and optional auto-approve on
ingest go through this module so validation, duplicate detection, idempotency,
account-digit learning, and observation recording stay strictly consistent.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction as db_transaction

from ledger.models import AUTO_APPROVABLE_SMS_KINDS, PendingTransaction, Transaction
from sms_ingestion.extract import TRANSACTION_KINDS

DRAFT_SMS_KINDS = frozenset(TRANSACTION_KINDS + ('investment_debit',))
AUTO_APPROVABLE_KINDS = AUTO_APPROVABLE_SMS_KINDS


class ApprovalError(Exception):
    """Raised when a pending transaction or SMS cannot be approved."""


class DuplicateTransactionError(ApprovalError):
    """Raised when auto/bulk approval hits a probable duplicate transaction."""

    def __init__(self, duplicate: Transaction):
        super().__init__(f'Matches existing transaction #{duplicate.pk}')
        self.duplicate = duplicate


def _to_decimal(raw) -> Decimal | None:
    if raw is None or raw == '':
        return None
    try:
        value = Decimal(str(raw).replace(',', '').strip())
        return value if value > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _to_decimal_or_zero(raw) -> Decimal:
    if raw is None or raw == '':
        return Decimal('0.00')
    try:
        return Decimal(str(raw).replace(',', '').strip())
    except (InvalidOperation, ValueError, TypeError):
        return Decimal('0.00')


def _to_date(raw) -> date | None:
    if not raw:
        return None
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _to_int(raw) -> int | None:
    if raw is None or raw == '':
        return None
    try:
        return int(raw)
    except (ValueError, TypeError):
        return None


def find_duplicate_transaction(
    household_id: int,
    account_id: int | None,
    amount: Decimal | None,
    direction: str,
    tx_date: date | None,
    reference: str = '',
    *,
    exclude_sms_id: int | None = None,
) -> Transaction | None:
    """Return a probable duplicate ledger Transaction, or None.

    Checks exact case-insensitive external_reference (when >= 6 chars) on the
    same household/account first, then falls back to same account + amount +
    direction within +/- 1 day.
    """
    if not account_id:
        return None
    qs = Transaction.objects.filter(household_id=household_id, account_id=account_id)
    if exclude_sms_id is not None:
        qs = qs.exclude(idempotency_key=f'sms:{exclude_sms_id}')

    ref = (reference or '').strip()
    if len(ref) >= 6:
        match = qs.filter(external_reference__iexact=ref).order_by('-tx_date', '-id').first()
        if match is not None:
            return match

    if amount is not None and amount > 0 and direction and tx_date is not None:
        return qs.filter(
            amount=amount,
            direction=direction,
            tx_date__gte=tx_date - timedelta(days=1),
            tx_date__lte=tx_date + timedelta(days=1),
        ).order_by('-tx_date', '-id').first()

    return None


def _set_sms_duplicate_flag(msg, duplicate: Transaction | None) -> None:
    raw = dict(msg.raw_payload or {})
    prev = raw.get('duplicate_transaction_id')
    nxt = duplicate.pk if duplicate is not None else None
    if prev == nxt:
        return
    if nxt is None:
        raw.pop('duplicate_transaction_id', None)
    else:
        raw['duplicate_transaction_id'] = nxt
    msg.raw_payload = raw
    msg.save(update_fields=['raw_payload'])


def sync_pending_transaction_for_sms(msg, *, force_refresh: bool = False) -> PendingTransaction | None:
    """Create or refresh the draft PendingTransaction linked to `msg`.

    Skips non-transaction SMS (OTP, promo, reminder, failed, balance-only).
    Never overwrites a draft marked `user_edited=True` unless `force_refresh=True`.
    """
    from sms_ingestion.models import SmsMessage

    if msg.status != SmsMessage.STATUS_PENDING:
        return PendingTransaction.objects.filter(sms_message=msg).first()

    parsed = (msg.raw_payload or {}).get('parsed_tx') or {}
    kind = msg.template_key or parsed.get('kind') or ''
    if kind not in DRAFT_SMS_KINDS:
        return None

    amount = _to_decimal(parsed.get('amount'))
    direction = parsed.get('direction') or ''
    tx_date = _to_date(parsed.get('tx_date')) or msg.received_at.date()
    account_id = _to_int(parsed.get('account'))
    member_id = _to_int(parsed.get('member')) or msg.owner_id
    instrument_id = _to_int(parsed.get('instrument'))
    reference = (parsed.get('external_reference') or '')[:120]
    description = (parsed.get('description') or parsed.get('merchant') or '')[:200]
    classification = parsed.get('classification') or ''
    spend_category = (parsed.get('spend_category') or '') if classification == 'spend' else ''
    tx_type = parsed.get('transaction_type') or 'other'
    valid_types = {c for c, _ in Transaction.TransactionType.choices}
    if tx_type not in valid_types:
        tx_type = 'other'
    valid_classes = {c for c, _ in Transaction.Classification.choices}
    if classification not in valid_classes:
        classification = ''

    duplicate = find_duplicate_transaction(
        msg.household_id, account_id, amount, direction, tx_date, reference, exclude_sms_id=msg.pk,
    )
    _set_sms_duplicate_flag(msg, duplicate)

    existing = PendingTransaction.objects.filter(sms_message=msg).first()
    if existing is not None:
        if existing.status != PendingTransaction.STATUS_PENDING:
            return existing
        if existing.user_edited and not force_refresh:
            dup_now = find_duplicate_transaction(
                existing.household_id, existing.account_id, existing.amount,
                existing.direction, existing.tx_date, existing.external_reference,
                exclude_sms_id=msg.pk,
            )
            if existing.duplicate_of_id != (dup_now.pk if dup_now else None):
                existing.duplicate_of = dup_now
                existing.save(update_fields=['duplicate_of', 'updated_at'])
            _set_sms_duplicate_flag(msg, dup_now)
            return existing
        pending = existing
    else:
        pending = PendingTransaction(household_id=msg.household_id, source=PendingTransaction.SOURCE_SMS, sms_message=msg)

    pending.account_id = account_id
    pending.member_id = member_id
    pending.instrument_id = instrument_id
    pending.tx_date = tx_date
    pending.amount = amount
    pending.fees = _to_decimal_or_zero(parsed.get('fees'))
    pending.taxes = _to_decimal_or_zero(parsed.get('taxes'))
    pending.currency = (parsed.get('currency') or 'INR')[:3]
    pending.direction = direction if direction in ('inflow', 'outflow') else ''
    pending.transaction_type = tx_type
    pending.classification = classification
    pending.spend_category = spend_category
    pending.description = description
    pending.external_reference = reference
    pending.notes = (parsed.get('notes') or '')
    pending.affects_balance = bool(parsed.get('affects_balance', True))
    pending.kind = kind
    pending.confidence = msg.confidence
    pending.account_hint = (parsed.get('account_hint') or '')[:20]
    pending.raw_summary = f'{msg.sender}: {(msg.body or "").strip()[:180]}'[:240]
    pending.duplicate_of = duplicate
    if force_refresh:
        pending.user_edited = False
    pending.save()
    return pending


def fetch_pending_transactions_from_sms(household_id: int, *, reread_first: bool = False) -> dict:
    """Backfill PendingTransaction drafts from all currently pending SMS without one."""
    from sms_ingestion.autofill import process_message
    from sms_ingestion.models import SmsMessage, SmsRule

    rules = list(SmsRule.objects.filter(household_id=household_id, is_active=True)) if reread_first else []
    qs = SmsMessage.objects.filter(
        household_id=household_id,
        status=SmsMessage.STATUS_PENDING,
        pending_transaction__isnull=True,
    ).order_by('received_at', 'id')

    scanned = 0
    created = 0
    ready = 0
    duplicates = 0
    skipped_non_tx = 0

    for msg in qs:
        scanned += 1
        if reread_first or not msg.template_key:
            if not rules:
                rules = list(SmsRule.objects.filter(household_id=household_id, is_active=True))
            process_message(msg, rules)
            msg.save(update_fields=['raw_payload', 'template_key', 'confidence'])

        draft = sync_pending_transaction_for_sms(msg)
        if draft is None:
            skipped_non_tx += 1
            continue
        created += 1
        if draft.duplicate_of_id is not None:
            duplicates += 1
        elif draft.is_ready:
            ready += 1

    return {
        'scanned': scanned,
        'created': created,
        'ready': ready,
        'duplicates': duplicates,
        'skipped_non_tx': skipped_non_tx,
    }


def apply_overrides_to_pending(pending: PendingTransaction, data: dict, *, mark_edited: bool = True) -> PendingTransaction:
    """Apply editable field overrides from a PATCH or approve request onto `pending`."""
    from core.models import Member
    from instruments.models import Account, Instrument

    if 'account' in data:
        acc_id = _to_int(data.get('account'))
        if acc_id is None:
            pending.account = None
        else:
            pending.account = Account.objects.filter(pk=acc_id, household_id=pending.household_id).first()
            if pending.account is None:
                raise ApprovalError('Invalid account')
    if 'member' in data:
        mem_id = _to_int(data.get('member'))
        if mem_id is None:
            pending.member = None
        else:
            pending.member = Member.objects.filter(pk=mem_id, household_id=pending.household_id).first()
            if pending.member is None:
                raise ApprovalError('Invalid member')
    if 'instrument' in data:
        inst_id = _to_int(data.get('instrument'))
        if inst_id is None:
            pending.instrument = None
        else:
            pending.instrument = Instrument.objects.filter(pk=inst_id, household_id=pending.household_id).first()
            if pending.instrument is None:
                raise ApprovalError('Invalid instrument')
    if 'amount' in data:
        amt = _to_decimal(data.get('amount'))
        if data.get('amount') not in (None, '') and amt is None:
            raise ApprovalError('Amount must be a positive number')
        pending.amount = amt
    if 'quantity' in data:
        raw_qty = data.get('quantity')
        pending.quantity = None if raw_qty in (None, '') else _to_decimal(raw_qty)
    if 'fees' in data:
        pending.fees = _to_decimal_or_zero(data.get('fees'))
    if 'taxes' in data:
        pending.taxes = _to_decimal_or_zero(data.get('taxes'))
    if 'tx_date' in data:
        d = _to_date(data.get('tx_date'))
        if data.get('tx_date') not in (None, '') and d is None:
            raise ApprovalError('Invalid tx_date')
        pending.tx_date = d
    if 'direction' in data:
        val = data.get('direction') or ''
        if val not in ('', 'inflow', 'outflow'):
            raise ApprovalError('Invalid direction')
        pending.direction = val
    if 'transaction_type' in data:
        val = data.get('transaction_type') or 'other'
        if val not in {c for c, _ in Transaction.TransactionType.choices}:
            raise ApprovalError('Invalid transaction_type')
        pending.transaction_type = val
    if 'classification' in data:
        val = data.get('classification') or ''
        if val not in {c for c, _ in Transaction.Classification.choices}:
            raise ApprovalError('Invalid classification')
        pending.classification = val
    if 'spend_category' in data:
        pending.spend_category = (data.get('spend_category') or '')[:30]
    if pending.classification != 'spend':
        pending.spend_category = ''
    if 'description' in data:
        pending.description = (data.get('description') or '')[:200]
    elif 'merchant' in data:
        pending.description = (data.get('merchant') or '')[:200]
    if 'external_reference' in data:
        pending.external_reference = (data.get('external_reference') or '')[:120]
    if 'notes' in data:
        pending.notes = data.get('notes') or ''
    if 'currency' in data:
        pending.currency = (data.get('currency') or 'INR')[:3]
    if 'affects_balance' in data:
        pending.affects_balance = bool(data.get('affects_balance'))
    if mark_edited:
        pending.user_edited = True

    exclude_sms_id = pending.sms_message_id
    pending.duplicate_of = find_duplicate_transaction(
        pending.household_id, pending.account_id, pending.amount,
        pending.direction, pending.tx_date, pending.external_reference,
        exclude_sms_id=exclude_sms_id,
    )
    pending.save()
    if 'tags' in data and data.get('tags') is not None:
        pending.tags.set(data['tags'])
    if pending.sms_message_id:
        _set_sms_duplicate_flag(pending.sms_message, pending.duplicate_of)
    return pending


def approve_pending_transaction(
    pending: PendingTransaction,
    overrides: dict | None = None,
    *,
    auto_approved: bool = False,
    skip_duplicate_check: bool = False,
) -> tuple[PendingTransaction, Transaction]:
    """Atomically promote a PendingTransaction into an immutable ledger.Transaction
    and auto-approve its linked SmsMessage (if any)."""
    from sms_ingestion.autofill import remember_identifier
    from sms_ingestion.models import SmsMessage
    from sms_ingestion.suggestions import record_observation

    with db_transaction.atomic():
        if pending.status == PendingTransaction.STATUS_APPROVED and pending.approved_transaction_id:
            return pending, pending.approved_transaction

        if overrides:
            apply_overrides_to_pending(pending, overrides, mark_edited=False)

        if not (pending.account_id and pending.amount and pending.amount > 0 and pending.direction and pending.tx_date):
            raise ApprovalError('account, amount, direction and tx_date are required to approve')

        idempotency_key = f'sms:{pending.sms_message_id}' if pending.sms_message_id else ''
        existing_tx = None
        if idempotency_key:
            existing_tx = Transaction.objects.filter(
                household_id=pending.household_id, idempotency_key=idempotency_key,
            ).first()

        if existing_tx is None:
            if not skip_duplicate_check:
                dup = find_duplicate_transaction(
                    pending.household_id, pending.account_id, pending.amount,
                    pending.direction, pending.tx_date, pending.external_reference,
                    exclude_sms_id=pending.sms_message_id,
                )
                if dup is not None:
                    pending.duplicate_of = dup
                    pending.save(update_fields=['duplicate_of', 'updated_at'])
                    if pending.sms_message_id:
                        _set_sms_duplicate_flag(pending.sms_message, dup)
                    raise DuplicateTransactionError(dup)

            msg = pending.sms_message
            metadata = {'pending_transaction_id': pending.pk, 'auto_approved': auto_approved}
            if msg is not None:
                metadata['sms_message_id'] = msg.pk
                metadata['sms_sender'] = msg.sender

            create_kwargs = dict(
                household_id=pending.household_id,
                member_id=pending.member_id or (msg.owner_id if msg else None),
                account_id=pending.account_id,
                tx_date=pending.tx_date,
                amount=pending.amount,
                direction=pending.direction,
                transaction_type=pending.transaction_type or 'other',
                currency=pending.currency or 'INR',
                fees=pending.fees or Decimal('0.00'),
                taxes=pending.taxes or Decimal('0.00'),
                external_reference=pending.external_reference or '',
                description=pending.description or '',
                notes=pending.notes or '',
                source='api',
                idempotency_key=idempotency_key,
                metadata=metadata,
                classification=pending.classification or '',
                spend_category=pending.spend_category if pending.classification == 'spend' else '',
                affects_balance=bool(pending.affects_balance),
            )
            if pending.instrument_id is not None:
                create_kwargs['instrument_id'] = pending.instrument_id
                if pending.quantity is not None:
                    create_kwargs['quantity'] = pending.quantity
            try:
                created = Transaction.objects.create(**create_kwargs)
            except Exception as ex:
                raise ApprovalError(f'Failed to create transaction: {ex}') from ex
            tag_ids = list(pending.tags.values_list('id', flat=True))
            if tag_ids:
                created.tags.set(tag_ids)
        else:
            created = existing_tx

        pending.status = PendingTransaction.STATUS_APPROVED
        pending.approved_transaction = created
        pending.auto_approved = auto_approved
        pending.duplicate_of = None
        pending.save(update_fields=['status', 'approved_transaction', 'auto_approved', 'duplicate_of', 'updated_at'])

        msg = pending.sms_message
        if msg is not None:
            msg.status = SmsMessage.STATUS_APPROVED
            msg.imported_transaction_id = created.pk
            msg.imported_target_type = SmsMessage.TARGET_TRANSACTION
            msg.auto_approved = auto_approved
            update_fields = ['status', 'imported_transaction_id', 'imported_target_type', 'auto_approved']
            if created.member_id and msg.owner_id != created.member_id:
                msg.owner_id = created.member_id
                update_fields.append('owner')
            msg.save(update_fields=update_fields)

            try:
                remember_identifier(pending.account, pending.account_hint or (msg.raw_payload.get('parsed_tx') or {}).get('account_hint', ''))
            except Exception:
                pass
            try:
                record_observation(
                    household_id=pending.household_id,
                    sender=msg.sender,
                    account_id=created.account_id,
                    member_id=created.member_id,
                    direction=created.direction,
                    classification=created.classification,
                    spend_category=created.spend_category,
                    transaction_type=created.transaction_type,
                    body_sample=msg.body,
                )
            except Exception:
                pass

    return pending, created


def reject_pending_transaction(pending: PendingTransaction) -> PendingTransaction:
    """Reject a PendingTransaction and keep its linked SmsMessage in sync."""
    from sms_ingestion.models import SmsMessage

    if pending.status == PendingTransaction.STATUS_APPROVED:
        raise ApprovalError('Already approved')
    pending.status = PendingTransaction.STATUS_REJECTED
    pending.save(update_fields=['status', 'updated_at'])
    if pending.sms_message_id and pending.sms_message.status == SmsMessage.STATUS_PENDING:
        pending.sms_message.status = SmsMessage.STATUS_REJECTED
        pending.sms_message.save(update_fields=['status'])
    return pending


def approve_sms_to_transaction(
    msg,
    overrides: dict | None = None,
    *,
    auto_approved: bool = False,
    skip_duplicate_check: bool = False,
) -> tuple[PendingTransaction, Transaction]:
    """Approve an SMS by syncing/creating its PendingTransaction and promoting it."""
    pending = sync_pending_transaction_for_sms(msg)
    if pending is None:
        # Manual override on an unrecognised SMS (e.g. user filled amount/account by hand)
        pending, _ = PendingTransaction.objects.get_or_create(
            sms_message=msg,
            defaults={
                'household_id': msg.household_id,
                'source': PendingTransaction.SOURCE_SMS,
                'raw_summary': f'{msg.sender}: {(msg.body or "").strip()[:180]}'[:240],
            },
        )
    return approve_pending_transaction(
        pending, overrides=overrides, auto_approved=auto_approved, skip_duplicate_check=skip_duplicate_check,
    )


def approve_balance_sms(msg, *, auto_approved: bool = False) -> bool:
    """Approve a balance-only SMS whose ValuationSnapshot was already recorded."""
    from sms_ingestion.models import SmsMessage

    snap_id = (msg.raw_payload or {}).get('balance_snapshot_id')
    if not snap_id or msg.status == SmsMessage.STATUS_APPROVED:
        return False
    msg.status = SmsMessage.STATUS_APPROVED
    msg.imported_transaction_id = int(snap_id)
    msg.imported_target_type = SmsMessage.TARGET_BALANCE
    msg.auto_approved = auto_approved
    msg.save(update_fields=['status', 'imported_transaction_id', 'imported_target_type', 'auto_approved'])
    return True


def maybe_auto_approve(msg, household, rule=None) -> bool:
    """Auto-approve `msg` if household SmsSettings (or matching rule) permits and
    all safety checks pass. Defaults safely to False when no settings row exists."""
    from sms_ingestion.models import SmsMessage, SmsSettings

    if msg.status != SmsMessage.STATUS_PENDING:
        return False

    settings = SmsSettings.objects.filter(household=household).first()
    allow_tx = bool((settings and settings.auto_approve_transactions) or (rule and rule.auto_approve))
    allow_bal = bool(settings and settings.auto_approve_balances)

    if msg.template_key == 'balance':
        return allow_bal and approve_balance_sms(msg, auto_approved=True)

    if not allow_tx or msg.template_key not in AUTO_APPROVABLE_KINDS:
        return False

    pending = PendingTransaction.objects.filter(sms_message=msg, status=PendingTransaction.STATUS_PENDING).first()
    if pending is None or not pending.is_ready:
        return False

    try:
        approve_pending_transaction(pending, auto_approved=True, skip_duplicate_check=False)
        return True
    except (ApprovalError, DuplicateTransactionError):
        return False
