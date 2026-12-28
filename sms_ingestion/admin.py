from django.contrib import admin
from django.utils.html import format_html

from ledger.models import PendingTransaction
from sms_ingestion.models import SmsApiKey, SmsMessage, SmsSettings, SmsRuleSuggestion


def refresh_suggestions_action(modeladmin, request, queryset):
    """Admin action to manually trigger suggestion refresh for selected households."""
    from sms_ingestion.suggestions import refresh_suggestions_for_sender
    household_ids = list(queryset.values_list('household_id', flat=True).distinct())
    if not household_ids:
        return "No suggestions selected."
    
    refreshed_count = 0
    skipped_count = 0
    
    for hid in household_ids:
        try:
            from core.models import Household
            household = Household.objects.get(id=hid)
            # Count pending before refresh
            pending_before = SmsRuleSuggestion.objects.filter(household=household, status='pending').count()
            refresh_suggestions_for_sender(household.id)
            pending_after = SmsRuleSuggestion.objects.filter(household=household, status='pending').count()
            refreshed_count += (pending_before - pending_after) if pending_before > pending_after else 0
        except Household.DoesNotExist:
            skipped_count += 1
    
    return format_html(
        "Refreshed {} suggestions. {} households processed.",
        refreshed_count, skipped_count
    )


refresh_suggestions_action.short_description = "Refresh auto-suggested rules"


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
    list_display = ['sender', 'household', 'owner', 'received_at', 'status', 'imported_target_type', 'auto_approved']
    list_filter = ['household', 'status', 'imported_target_type', 'auto_approved']
    search_fields = ['sender', 'body']
    readonly_fields = ['raw_payload', 'created_at', 'updated_at']


@admin.register(PendingTransaction)
class PendingTransactionAdmin(admin.ModelAdmin):
    list_display = ['tx_date', 'household', 'source', 'direction', 'amount', 'account', 'status', 'auto_approved', 'user_edited']
    list_filter = ['household', 'source', 'status', 'auto_approved', 'user_edited']
    search_fields = ['description', 'external_reference', 'raw_summary']


@admin.register(SmsRuleSuggestion)
class SmsRuleSuggestionAdmin(admin.ModelAdmin):
    list_display = ['sender', 'household', 'observation_count', 'status', 'created_at']
    list_filter = ['household', 'status']
    search_fields = ['sender']
    actions = [refresh_suggestions_action]

