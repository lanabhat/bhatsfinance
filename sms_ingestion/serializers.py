from datetime import datetime, timezone as dt_timezone

from django.utils.dateparse import parse_datetime
from rest_framework import serializers

from sms_ingestion.categorization import categorize
from sms_ingestion.models import SmsApiKey, SmsMessage, SmsRule, SmsRuleSuggestion, SmsSettings


def _mask_token(token: str) -> str:
    if len(token) <= 8:
        return '••••'
    return f'{token[:4]}••••{token[-4:]}'


class SmsApiKeySerializer(serializers.ModelSerializer):
    """
    The full token is included only in the response to the create request
    (see SmsApiKeyViewSet.create) — every other read returns a masked value
    so the secret isn't re-exposed once issued.
    """
    token = serializers.SerializerMethodField()

    class Meta:
        model = SmsApiKey
        fields = ['id', 'household', 'label', 'token', 'is_active', 'last_used_at', 'created_at']
        read_only_fields = ['id', 'token', 'last_used_at', 'created_at']

    def get_token(self, obj):
        return _mask_token(obj.token)


class SmsIngestSerializer(serializers.Serializer):
    """
    Validates the inbound payload from the Android forwarder app.

    `timestamp` accepts either epoch milliseconds (Android's
    SmsMessage.getTimestampMillis(), the common case) or an ISO-8601 string.
    """
    sender = serializers.CharField(max_length=64)
    body = serializers.CharField(allow_blank=True)
    timestamp = serializers.CharField()
    device_id = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')

    def validate_timestamp(self, value):
        value = value.strip()
        if value.isdigit():
            millis = int(value)
            return datetime.fromtimestamp(millis / 1000, tz=dt_timezone.utc)
        parsed = parse_datetime(value)
        if parsed is None:
            raise serializers.ValidationError('timestamp must be epoch milliseconds or an ISO-8601 datetime string.')
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt_timezone.utc)
        return parsed


class SmsSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = SmsSettings
        fields = ['auto_approve_transactions', 'auto_approve_balances', 'updated_at']
        read_only_fields = ['updated_at']


class SmsMessageSerializer(serializers.ModelSerializer):
    categories = serializers.SerializerMethodField()
    parsed_tx = serializers.SerializerMethodField()
    detected_account_name = serializers.SerializerMethodField()
    detected_member_name = serializers.SerializerMethodField()
    duplicate_transaction_id = serializers.SerializerMethodField()
    pending_transaction_id = serializers.SerializerMethodField()
    pending_transaction_status = serializers.SerializerMethodField()
    ready_to_approve = serializers.SerializerMethodField()

    class Meta:
        model = SmsMessage
        fields = [
            'id', 'household', 'owner', 'sender', 'body', 'received_at', 'device_id',
            'status', 'template_key', 'confidence', 'parsed_tx',
            'imported_transaction_id', 'imported_target_type', 'auto_approved',
            'detected_account_name', 'detected_member_name', 'duplicate_transaction_id',
            'pending_transaction_id', 'pending_transaction_status', 'ready_to_approve',
            'created_at', 'categories',
        ]
        read_only_fields = fields

    def get_categories(self, obj):
        return categorize(obj.body)

    def get_parsed_tx(self, obj):
        return (obj.raw_payload or {}).get('parsed_tx') or {}

    def _lookup_account_name(self, obj) -> str:
        acc_id = (self.get_parsed_tx(obj)).get('account')
        if not acc_id:
            return ''
        try:
            acc_pk = int(acc_id)
        except (ValueError, TypeError):
            return ''
        cache = self.context.get('account_names')
        if cache is not None:
            return cache.get(acc_pk, '')
        from instruments.models import Account
        return Account.objects.filter(pk=acc_pk).values_list('name', flat=True).first() or ''

    def get_detected_account_name(self, obj):
        return self._lookup_account_name(obj)

    def get_detected_member_name(self, obj):
        mem_id = (self.get_parsed_tx(obj)).get('member') or obj.owner_id
        if not mem_id:
            return ''
        try:
            mem_pk = int(mem_id)
        except (ValueError, TypeError):
            return ''
        cache = self.context.get('member_names')
        if cache is not None:
            return cache.get(mem_pk, '')
        from core.models import Member
        return Member.objects.filter(pk=mem_pk).values_list('full_name', flat=True).first() or ''

    def get_duplicate_transaction_id(self, obj):
        return (obj.raw_payload or {}).get('duplicate_transaction_id')

    def _pending(self, obj):
        try:
            return obj.pending_transaction
        except Exception:
            return None

    def get_pending_transaction_id(self, obj):
        p = self._pending(obj)
        return p.pk if p is not None else None

    def get_pending_transaction_status(self, obj):
        p = self._pending(obj)
        return p.status if p is not None else ''

    def get_ready_to_approve(self, obj):
        if obj.status != SmsMessage.STATUS_PENDING:
            return False
        p = self._pending(obj)
        if p is not None:
            return p.is_ready
        from ledger.models import AUTO_APPROVABLE_SMS_KINDS
        return (
            obj.template_key in AUTO_APPROVABLE_SMS_KINDS
            and obj.confidence == 1.0
            and not (obj.raw_payload or {}).get('duplicate_transaction_id')
        )


class SmsRuleSerializer(serializers.ModelSerializer):
    account_name = serializers.SerializerMethodField()
    member_name = serializers.SerializerMethodField()

    class Meta:
        model = SmsRule
        fields = [
            'id', 'household', 'name', 'is_active', 'priority', 'conditions',
            'account', 'account_name', 'member', 'member_name',
            'direction', 'transaction_type', 'classification', 'spend_category',
            'amount_regex', 'merchant_regex', 'reference_regex', 'notes_regex',
            'auto_approve', 'created_at',
        ]
        read_only_fields = ['id', 'created_at', 'account_name', 'member_name']

    def get_account_name(self, obj):
        return obj.account.name if obj.account_id else ''

    def get_member_name(self, obj):
        return obj.member.full_name if obj.member_id else ''


class SmsRuleSuggestionSerializer(serializers.ModelSerializer):
    account_name = serializers.SerializerMethodField()
    member_name = serializers.SerializerMethodField()

    class Meta:
        model = SmsRuleSuggestion
        fields = [
            'id', 'household', 'sender', 'observation_count', 'status',
            'account', 'account_name', 'member', 'member_name',
            'direction', 'classification', 'spend_category', 'transaction_type',
            'body_samples', 'created_at',
        ]
        read_only_fields = ['id', 'household', 'sender', 'observation_count',
                            'account_name', 'member_name', 'body_samples', 'created_at']

    def get_account_name(self, obj):
        return obj.account.name if obj.account_id else ''

    def get_member_name(self, obj):
        return obj.member.full_name if obj.member_id else ''
