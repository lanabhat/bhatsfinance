from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models

from core.models import TimeStampedModel


class Tag(TimeStampedModel):
    """Free-form, household-scoped label a user can attach to any number of
    transactions — unlike spend_category (one per transaction, drives imports/
    trends/budgets), tags are many-per-transaction and exist purely so the user
    can filter/group by their own ad-hoc labels (e.g. 'business trip', 'Q3')."""
    household = models.ForeignKey('core.Household', on_delete=models.CASCADE, related_name='tags')
    name = models.CharField(max_length=50)

    class Meta:
        unique_together = [('household', 'name')]
        ordering = ['name']

    def __str__(self) -> str:
        return self.name


class Transaction(TimeStampedModel):
    class Direction(models.TextChoices):
        INFLOW = 'inflow', 'Inflow'
        OUTFLOW = 'outflow', 'Outflow'

    class TransactionType(models.TextChoices):
        DEPOSIT = 'deposit', 'Deposit'
        WITHDRAWAL = 'withdrawal', 'Withdrawal'
        BUY = 'buy', 'Buy'
        SELL = 'sell', 'Sell'
        DIVIDEND = 'dividend', 'Dividend'
        INTEREST = 'interest', 'Interest'
        SALARY = 'salary', 'Salary'
        TAX_PAYMENT = 'tax_payment', 'Tax Payment'
        TAX_REFUND = 'tax_refund', 'Tax Refund'
        EMI = 'emi', 'EMI'
        LOAN_DISBURSAL = 'loan_disbursal', 'Loan Disbursal'
        PREMIUM = 'premium', 'Insurance Premium'
        CC_BILL_PAYMENT = 'cc_bill_payment', 'CC Bill Payment'
        OTHER = 'other', 'Other'

    class SourceType(models.TextChoices):
        MANUAL = 'manual', 'Manual'
        CSV = 'csv', 'CSV'
        API = 'api', 'API'

    household = models.ForeignKey('core.Household', on_delete=models.CASCADE, related_name='transactions')
    member = models.ForeignKey('core.Member', on_delete=models.SET_NULL, null=True, blank=True, related_name='transactions')
    account = models.ForeignKey('instruments.Account', on_delete=models.SET_NULL, null=True, blank=True, related_name='transactions')
    instrument = models.ForeignKey(
        'instruments.Instrument',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='transactions',
    )
    investment = models.ForeignKey(
        'instruments.Investment',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='transactions',
        help_text='Which specific holding under `instrument` this buy is for — set only for '
                  'equity/mutual-fund instruments where `instrument` is a shared type-level shell. '
                  'Null for FD/bond/other types, where `instrument` alone identifies the holding.',
    )
    tx_date = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    quantity = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    price_per_unit = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    fees = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0.00'))
    taxes = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0.00'))
    currency = models.CharField(max_length=3, default='INR')
    direction = models.CharField(max_length=10, choices=Direction.choices)
    transaction_type = models.CharField(max_length=30, choices=TransactionType.choices)
    source = models.CharField(max_length=10, choices=SourceType.choices, default=SourceType.MANUAL)
    external_reference = models.CharField(max_length=120, blank=True)
    idempotency_key = models.CharField(max_length=120, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    realized_gain = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True,
        help_text='Profit/loss locked in by this sale, computed server-side at creation time as '
                  'sale proceeds minus (average cost per unit × quantity sold) using this '
                  'holding\'s net_invested/quantity just before this transaction. Set only for '
                  'transaction_type=sell; never client-supplied, so it can\'t drift from the real '
                  'holding state. Average-cost basis, not FIFO/LIFO lot tracking.',
    )

    class Classification(models.TextChoices):
        SPEND = 'spend', 'Spend'
        INCOME = 'income', 'Income'
        INTERNAL_TRANSFER = 'internal_transfer', 'Internal Transfer'
        TRACKING = 'tracking', 'Tracking Only'

    classification = models.CharField(
        max_length=20, choices=Classification.choices, blank=True, default='',
    )
    affects_balance = models.BooleanField(
        default=True,
        help_text='Whether this transaction is counted toward the linked account\'s balance. '
                   'Turn off for transactions recorded against an account that never actually '
                   'held the money (e.g. NPS contributions debited straight from payroll).',
    )
    spend_category = models.CharField(max_length=30, blank=True, default='')
    description = models.CharField(max_length=200, blank=True, default='')
    for_members = models.ManyToManyField(
        'core.Member', blank=True, related_name='shared_transactions',
    )
    tags = models.ManyToManyField('Tag', blank=True, related_name='transactions')
    notes = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['household', 'tx_date']),
            models.Index(fields=['account', 'tx_date']),
            models.Index(fields=['instrument', 'tx_date']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'idempotency_key'],
                condition=~models.Q(idempotency_key=''),
                name='uniq_household_idempotency_nonempty',
            ),
        ]
        ordering = ['tx_date', 'id']

    def clean(self) -> None:
        if self.amount <= 0:
            raise ValidationError('amount must be positive')
        if self.instrument_id is None and self.quantity:
            raise ValidationError('quantity cannot be set without instrument')

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Transactions are immutable and cannot be updated.')
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.tx_date} {self.transaction_type} {self.amount}'


AUTO_APPROVABLE_SMS_KINDS = frozenset({'debit', 'credit', 'card_spend', 'card_refund'})


class PendingTransaction(TimeStampedModel):
    """Editable draft transaction awaiting user approval (e.g. auto-created from
    an incoming SMS). Lives outside the immutable `Transaction` table so drafts
    never pollute net worth, balances, cash flow, or spend reports until approved."""

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_APPROVED, 'Approved'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    SOURCE_SMS = 'sms'
    SOURCE_GMAIL = 'gmail'
    SOURCE_MANUAL = 'manual'
    SOURCE_CHOICES = [
        (SOURCE_SMS, 'SMS'),
        (SOURCE_GMAIL, 'Gmail'),
        (SOURCE_MANUAL, 'Manual'),
    ]

    household = models.ForeignKey('core.Household', on_delete=models.CASCADE, related_name='pending_transactions')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_SMS)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    auto_approved = models.BooleanField(default=False)
    user_edited = models.BooleanField(
        default=False,
        help_text='Set when a user edits this draft so re-reading rules never overwrites manual edits.',
    )

    sms_message = models.OneToOneField(
        'sms_ingestion.SmsMessage',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pending_transaction',
    )
    approved_transaction = models.OneToOneField(
        Transaction,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='originating_pending',
    )
    duplicate_of = models.ForeignKey(
        Transaction,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )

    member = models.ForeignKey('core.Member', on_delete=models.SET_NULL, null=True, blank=True, related_name='pending_transactions')
    account = models.ForeignKey('instruments.Account', on_delete=models.SET_NULL, null=True, blank=True, related_name='pending_transactions')
    instrument = models.ForeignKey('instruments.Instrument', on_delete=models.SET_NULL, null=True, blank=True, related_name='pending_transactions')
    tx_date = models.DateField(null=True, blank=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    quantity = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    fees = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0.00'))
    taxes = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0.00'))
    currency = models.CharField(max_length=3, default='INR')
    direction = models.CharField(max_length=10, choices=Transaction.Direction.choices, blank=True, default='')
    transaction_type = models.CharField(max_length=30, choices=Transaction.TransactionType.choices, default=Transaction.TransactionType.OTHER)
    classification = models.CharField(max_length=20, choices=Transaction.Classification.choices, blank=True, default='')
    spend_category = models.CharField(max_length=30, blank=True, default='')
    description = models.CharField(max_length=200, blank=True, default='')
    external_reference = models.CharField(max_length=120, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    affects_balance = models.BooleanField(default=True)
    tags = models.ManyToManyField(Tag, blank=True, related_name='pending_transactions')

    kind = models.CharField(max_length=40, blank=True, default='')
    confidence = models.FloatField(null=True, blank=True)
    account_hint = models.CharField(max_length=20, blank=True, default='')
    raw_summary = models.CharField(max_length=240, blank=True, default='')

    class Meta:
        indexes = [
            models.Index(fields=['household', 'status']),
            models.Index(fields=['household', 'tx_date']),
        ]
        ordering = ['-tx_date', '-id']

    @property
    def is_ready(self) -> bool:
        return (
            self.status == self.STATUS_PENDING
            and self.kind in AUTO_APPROVABLE_SMS_KINDS
            and self.account_id is not None
            and self.amount is not None
            and self.amount > 0
            and bool(self.direction)
            and self.tx_date is not None
            and self.duplicate_of_id is None
        )

    def __str__(self) -> str:
        return f'Pending {self.tx_date or "?"} {self.amount or "?"} ({self.status})'

# Create your models here.
