from django.db import transaction as db_transaction
from rest_framework import serializers as drf_serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from ledger.filters import TransactionFilter
from ledger.models import PendingTransaction, Tag, Transaction
from ledger.serializers import PendingTransactionSerializer, TagSerializer, TransactionSerializer


MUTABLE_FIELDS = {'tx_date', 'member', 'spend_category', 'description', 'notes', 'classification', 'tags'}
# Bulk edits only ever need to touch how rows are interpreted — classification
# (mass reclassifying imported rows as internal_transfer/tracking/etc.) and
# affects_balance (e.g. instalments wrongly deducted from an account that never
# held the money) — narrower than single-row edits so a bad filter can't
# accidentally overwrite dates/notes for hundreds of rows at once. Amounts,
# dates and direction stay immutable.
BULK_MUTABLE_FIELDS = {'classification', 'spend_category', 'affects_balance'}
BULK_UPDATE_LIMIT = 500
# What the replace action may change on a buy/sell/deposit — the money and units,
# which can't be edited in place (see Transaction.save()).
CORRECTABLE_FIELDS = {'tx_date', 'amount', 'quantity', 'price_per_unit', 'external_reference', 'notes'}


class TagViewSet(viewsets.ModelViewSet):
    serializer_class = TagSerializer
    filterset_fields = ['household']

    def get_queryset(self):
        hid = self.request.query_params.get('household')
        if hid:
            return Tag.objects.filter(household_id=hid)
        if self.action in ('retrieve', 'update', 'partial_update', 'destroy'):
            return Tag.objects.all()
        return Tag.objects.none()

    @action(detail=False, methods=['post'], url_path='cleanup')
    def cleanup(self, request):
        """
        Delete every currently-unused tag for a household — a manual sweep
        for stale tags that predate the auto-delete-on-unused signals (see
        ledger/signals.py), or any that slipped through some other way.
        """
        household_id = request.data.get('household') or request.query_params.get('household')
        if not household_id:
            return Response({'detail': 'household is required'}, status=400)
        unused = Tag.objects.filter(household_id=household_id, transactions__isnull=True)
        deleted_count, _ = unused.delete()
        return Response({'deleted': deleted_count})


class TransactionViewSet(viewsets.ModelViewSet):
    queryset = Transaction.objects.select_related('household', 'account', 'instrument', 'member').prefetch_related('tags').all().order_by('-tx_date', '-id')
    serializer_class = TransactionSerializer
    filterset_class = TransactionFilter

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        unknown = set(request.data.keys()) - MUTABLE_FIELDS
        if unknown:
            return Response({'detail': f'Fields not editable in-place: {", ".join(sorted(unknown))}'}, status=400)
        update_kwargs = {}
        if 'tx_date' in request.data:
            update_kwargs['tx_date'] = request.data['tx_date']
        if 'member' in request.data:
            update_kwargs['member_id'] = request.data['member']
        if 'spend_category' in request.data:
            update_kwargs['spend_category'] = request.data['spend_category']
        if 'description' in request.data:
            update_kwargs['description'] = request.data['description']
        if 'notes' in request.data:
            update_kwargs['notes'] = request.data['notes']
        if 'classification' in request.data:
            update_kwargs['classification'] = request.data['classification']
        if update_kwargs:
            Transaction.objects.filter(pk=instance.pk).update(**update_kwargs)
        if 'tags' in request.data:
            instance.tags.set(request.data['tags'])
        instance.refresh_from_db()
        return Response(TransactionSerializer(instance).data)

    @action(detail=True, methods=['post'], url_path='replace')
    def replace(self, request, pk=None):
        """Correct a transaction's amount / units / price / date — see
        ledger.services.replace_transaction."""
        from django.core.exceptions import ValidationError

        from ledger.services import replace_transaction

        original = self.get_object()
        unknown = set(request.data) - CORRECTABLE_FIELDS
        if unknown:
            return Response({'detail': f'Fields that can’t be corrected: {", ".join(sorted(unknown))}'}, status=400)

        try:
            corrected = replace_transaction(original, {f: request.data[f] for f in CORRECTABLE_FIELDS & set(request.data)})
        except ValidationError as e:
            detail = '; '.join(f'{k}: {", ".join(v)}' for k, v in e.message_dict.items()) if hasattr(e, 'message_dict') else ' '.join(e.messages)
            return Response({'detail': detail}, status=400)
        return Response(TransactionSerializer(corrected).data, status=201)

    @action(detail=False, methods=['get'], url_path='summary')
    def summary(self, request, *args, **kwargs):
        """Totals across every transaction matching the list filters, not just one page."""
        from decimal import Decimal

        from django.db.models import Count, Q, Sum

        if not request.query_params.get('household'):
            return Response({'detail': 'household is required.'}, status=400)
        qs = self.filter_queryset(Transaction.objects.all())
        agg = qs.aggregate(
            count=Count('id'),
            inflow=Sum('amount', filter=Q(direction=Transaction.Direction.INFLOW)),
            outflow=Sum('amount', filter=Q(direction=Transaction.Direction.OUTFLOW)),
        )
        cents = Decimal('0.01')
        inflow = Decimal(agg['inflow'] or 0).quantize(cents)
        outflow = Decimal(agg['outflow'] or 0).quantize(cents)
        return Response({'count': agg['count'], 'inflow': str(inflow), 'outflow': str(outflow), 'net': str(inflow - outflow)})

    @action(detail=False, methods=['post'], url_path='bulk-update')
    def bulk_update(self, request, *args, **kwargs):
        """Apply the same field values to a set of transactions by id.

        Body: {"ids": [1,2,3], "household": 1, "classification": "internal_transfer"}
        `ids` must be explicit (selected client-side from an already-filtered list) —
        this endpoint never re-derives the target set from filter params itself, so
        a stale/wrong filter can't silently expand to unintended rows.
        """
        ids = request.data.get('ids')
        household_id = request.data.get('household')
        if not isinstance(ids, list) or not ids:
            return Response({'detail': 'ids must be a non-empty list.'}, status=400)
        if not household_id:
            return Response({'detail': 'household is required.'}, status=400)
        if len(ids) > BULK_UPDATE_LIMIT:
            return Response({'detail': f'Cannot update more than {BULK_UPDATE_LIMIT} transactions at once.'}, status=400)

        fields = request.data.get('fields')
        if not isinstance(fields, dict) or not fields:
            return Response({'detail': 'fields must be a non-empty object.'}, status=400)
        unknown = set(fields.keys()) - BULK_MUTABLE_FIELDS
        if unknown:
            return Response({'detail': f'Fields not editable in bulk: {", ".join(sorted(unknown))}'}, status=400)

        if 'affects_balance' in fields and not isinstance(fields['affects_balance'], bool):
            return Response({'detail': 'affects_balance must be true or false.'}, status=400)

        qs = Transaction.objects.filter(household_id=household_id, pk__in=ids)
        matched_ids = set(qs.values_list('pk', flat=True))
        missing = set(ids) - matched_ids
        if missing:
            return Response({'detail': f'Transactions not found in this household: {sorted(missing)}'}, status=400)

        updated = qs.update(**fields)
        return Response({'updated': updated})


class CashWithdrawalView(APIView):
    """Atomically create a bank withdrawal + cash deposit."""

    def post(self, request):
        data = request.data
        required = ['source_account', 'cash_account', 'amount', 'date', 'household']
        for field in required:
            if not data.get(field):
                raise drf_serializers.ValidationError({field: 'This field is required.'})

        from instruments.models import Account
        from core.models import Household
        try:
            household = Household.objects.get(pk=data['household'])
            source = Account.objects.get(pk=data['source_account'])
            cash = Account.objects.get(pk=data['cash_account'])
        except (Household.DoesNotExist, Account.DoesNotExist) as e:
            return Response({'error': str(e)}, status=400)

        import time
        ts = int(time.time() * 1000)
        reason = (data.get('reason') or '').strip()
        withdrawal_reference = f'Cash withdrawal to {cash.name}'
        deposit_reference = f'Cash received from {source.name}'
        if reason:
            withdrawal_reference = f'{withdrawal_reference} ({reason})'
            deposit_reference = f'{deposit_reference} ({reason})'

        with db_transaction.atomic():
            withdrawal = Transaction.objects.create(
                household=household,
                account=source,
                tx_date=data['date'],
                amount=data['amount'],
                direction=Transaction.Direction.OUTFLOW,
                transaction_type=Transaction.TransactionType.WITHDRAWAL,
                currency='INR',
                fees='0.00',
                taxes='0.00',
                external_reference=withdrawal_reference,
                idempotency_key=f'cashwd-out-{ts}',
                metadata={'cash_account_id': cash.pk, 'reason': reason} if reason else {'cash_account_id': cash.pk},
            )
            deposit = Transaction.objects.create(
                household=household,
                account=cash,
                tx_date=data['date'],
                amount=data['amount'],
                direction=Transaction.Direction.INFLOW,
                transaction_type=Transaction.TransactionType.DEPOSIT,
                currency='INR',
                fees='0.00',
                taxes='0.00',
                external_reference=deposit_reference,
                idempotency_key=f'cashwd-in-{ts}',
                metadata={'source_account_id': source.pk, 'reason': reason} if reason else {'source_account_id': source.pk},
            )

        return Response({
            'withdrawal_id': withdrawal.pk,
            'deposit_id': deposit.pk,
            'amount': str(data['amount']),
        }, status=201)


class PendingTransactionViewSet(viewsets.ModelViewSet):
    """Editable draft transactions awaiting approval (primarily auto-created from SMS).

    Two-way synced with SmsMessage: approving/rejecting here updates the linked
    SMS, and approving/rejecting from SMS updates the draft here.
    """
    serializer_class = PendingTransactionSerializer
    http_method_names = ['get', 'patch', 'post', 'delete', 'head', 'options']

    def _require_admin(self, request):
        profile = getattr(request.user, 'profile', None)
        if not profile or profile.role not in ('admin', 'super_admin'):
            return None, Response({'error': 'Not allowed'}, status=403)
        if not profile.household_id:
            return None, Response({'error': 'No household selected'}, status=400)
        return profile, None

    def get_queryset(self):
        qs = PendingTransaction.objects.select_related(
            'account', 'member', 'instrument', 'sms_message', 'duplicate_of', 'approved_transaction',
        ).prefetch_related('tags')
        if self.action in ('retrieve', 'partial_update', 'destroy', 'approve', 'reject'):
            profile = getattr(self.request.user, 'profile', None)
            if profile and profile.household_id:
                return qs.filter(household_id=profile.household_id)
            return PendingTransaction.objects.none()
        hid = self.request.query_params.get('household')
        if not hid:
            return PendingTransaction.objects.none()
        qs = qs.filter(household_id=hid)
        msg_status = self.request.query_params.get('status')
        if msg_status and msg_status != 'all':
            qs = qs.filter(status=msg_status)
        if self.request.query_params.get('ready') == 'true':
            from ledger.models import AUTO_APPROVABLE_SMS_KINDS
            qs = qs.filter(
                status=PendingTransaction.STATUS_PENDING,
                kind__in=AUTO_APPROVABLE_SMS_KINDS,
                account__isnull=False,
                amount__gt=0,
                tx_date__isnull=False,
                duplicate_of__isnull=True,
            ).exclude(direction='')
        source = self.request.query_params.get('source')
        if source:
            qs = qs.filter(source=source)
        return qs.order_by('-tx_date', '-id')

    def partial_update(self, request, *args, **kwargs):
        from sms_ingestion.approval import ApprovalError, apply_overrides_to_pending

        _profile, denied = self._require_admin(request)
        if denied:
            return denied
        pending = self.get_object()
        if pending.status == PendingTransaction.STATUS_APPROVED:
            return Response({'error': 'Approved drafts cannot be edited'}, status=400)
        try:
            apply_overrides_to_pending(pending, request.data or {}, mark_edited=True)
        except ApprovalError as exc:
            return Response({'error': str(exc)}, status=400)
        pending.refresh_from_db()
        return Response(PendingTransactionSerializer(pending).data)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        from sms_ingestion.approval import ApprovalError, DuplicateTransactionError, approve_pending_transaction

        _profile, denied = self._require_admin(request)
        if denied:
            return denied
        pending = self.get_object()
        try:
            pending, created = approve_pending_transaction(
                pending,
                overrides=request.data or None,
                auto_approved=False,
                skip_duplicate_check=True,
            )
        except (ApprovalError, DuplicateTransactionError) as exc:
            return Response({'error': str(exc)}, status=400)
        return Response({**PendingTransactionSerializer(pending).data, 'transaction_id': created.pk})

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        from sms_ingestion.approval import ApprovalError, reject_pending_transaction

        _profile, denied = self._require_admin(request)
        if denied:
            return denied
        pending = self.get_object()
        try:
            reject_pending_transaction(pending)
        except ApprovalError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(PendingTransactionSerializer(pending).data)

    @action(detail=False, methods=['post'], url_path='bulk-approve')
    def bulk_approve(self, request):
        from ledger.models import AUTO_APPROVABLE_SMS_KINDS
        from sms_ingestion.approval import ApprovalError, DuplicateTransactionError, approve_pending_transaction

        profile, denied = self._require_admin(request)
        if denied:
            return denied
        ids = request.data.get('ids')
        all_ready = bool(request.data.get('all_ready'))
        dry_run = bool(request.data.get('dry_run'))

        base_qs = PendingTransaction.objects.filter(
            household_id=profile.household_id,
            status=PendingTransaction.STATUS_PENDING,
        ).select_related('account', 'sms_message')

        if all_ready:
            candidates = [
                p for p in base_qs.filter(kind__in=AUTO_APPROVABLE_SMS_KINDS).order_by('tx_date', 'id')
                if p.is_ready
            ]
        elif isinstance(ids, list) and ids:
            candidates = list(base_qs.filter(id__in=ids).order_by('tx_date', 'id'))
        else:
            return Response({'error': 'Provide "ids" or "all_ready": true'}, status=400)

        if dry_run:
            return Response({
                'eligible': sum(1 for p in candidates if p.is_ready),
                'total': len(candidates),
            })

        approved = 0
        skipped_duplicates = 0
        skipped_incomplete = 0
        errors = []
        for p in candidates:
            try:
                approve_pending_transaction(p, auto_approved=False, skip_duplicate_check=False)
                approved += 1
            except DuplicateTransactionError:
                skipped_duplicates += 1
            except ApprovalError as exc:
                if 'required' in str(exc):
                    skipped_incomplete += 1
                else:
                    errors.append({'id': p.pk, 'error': str(exc)})
        return Response({
            'approved': approved,
            'skipped_duplicates': skipped_duplicates,
            'skipped_incomplete': skipped_incomplete,
            'errors': errors,
        })

    @action(detail=False, methods=['post'], url_path='fetch-from-sms')
    def fetch_from_sms(self, request):
        from sms_ingestion.approval import fetch_pending_transactions_from_sms

        profile, denied = self._require_admin(request)
        if denied:
            return denied
        reread_first = bool((request.data or {}).get('reread_first'))
        summary = fetch_pending_transactions_from_sms(profile.household_id, reread_first=reread_first)
        return Response(summary)
