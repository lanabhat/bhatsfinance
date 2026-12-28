from django.contrib import admin

from ledger.models import PendingTransaction
from sms_ingestion.models import SmsApiKey, SmsMessage, SmsSettings


@admin.register(SmsApiKey)
class SmsApiKeyAdmin(admin.ModelAdmin):
    list_display = ['label', 'household', 'token', 'is_active', 'last_used_at', 'created_at']
    list_filter = ['household', 'is_active']
    readonly_fields = ['token', 'last_used_at', 'created_at', 'updated_at']


@admin.register(SmsSettings)
class SmsSettingsAdmin(admin.ModelAdmin):
    list_display = ['household', 'auto_approve_transactions', 'auto_approve_balances', 'updated_at']


@admin.register(SmsMessage)
class SmsMessageAdmin(admin.ModelAdmin):
    list_display = ['sender', 'household', 'owner', 'received_at', 'status', 'imported_target_type', 'imported_transaction_id', 'auto_approved']
    list_filter = ['household', 'status', 'imported_target_type', 'auto_approved']
    search_fields = ['sender', 'body']
    readonly_fields = ['raw_payload', 'created_at', 'updated_at']


@admin.register(PendingTransaction)
class PendingTransactionAdmin(admin.ModelAdmin):
    list_display = ['tx_date', 'household', 'source', 'direction', 'amount', 'account', 'status', 'auto_approved', 'user_edited']
    list_filter = ['household', 'source', 'status', 'auto_approved', 'user_edited']
    search_fields = ['description', 'external_reference', 'raw_summary']
