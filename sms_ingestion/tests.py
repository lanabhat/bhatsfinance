from datetime import date, datetime, timezone
from decimal import Decimal

from django.test import TestCase

from core.models import Household, Member
from instruments.models import Account
from sms_ingestion.extract import extract_sms, normalize_sender
from sms_ingestion.models import SmsMessage, SmsRule

RECEIVED = date(2026, 10, 3)


def x(body, sender='AD-TEST-S'):
    return extract_sms(body, sender, RECEIVED)


class ExtractSmsTests(TestCase):
    """Formats taken from real alerts (numbers changed)."""

    def test_federal_upi_debit(self):
        r = x('Debited Rs 1227.00 from a/c X3422 on 26Sep26 23:40 via UPI to ANNAPPA. Ref 382727552218.Bal Rs 54513.42. Not you?Call 18004251199 -Federal Bank')
        self.assertEqual((r['kind'], r['direction'], r['amount']), ('debit', 'outflow', Decimal('1227.00')))
        self.assertEqual((r['account_hint'], r['counterparty'], r['reference']), ('3422', 'ANNAPPA', '382727552218'))
        self.assertEqual((r['balance'], r['tx_date']), (Decimal('54513.42'), date(2026, 9, 26)))

    def test_federal_neft_received_by_payee_is_a_debit(self):
        r = x('Kotak Mutual Fund has received Rs 100.00 from your A/c 3422 via NEFT on 03-Oct-2026 09:04:06. Ref no. FBBT262764612066 - Federal Bank')
        self.assertEqual((r['kind'], r['direction'], r['amount']), ('debit', 'outflow', Decimal('100.00')))
        self.assertEqual((r['counterparty'], r['reference']), ('Kotak Mutual Fund', 'FBBT262764612066'))

    def test_sbi_credit_with_indian_grouping(self):
        r = x('Your A/C XXXXX914252 Credited INR 10,590.18 on 17/09/26 -Deposit by transfer from Mrs. E DEVAKIKUMAR. Avl Bal INR 24,12,937.20-SBI')
        self.assertEqual((r['kind'], r['direction'], r['amount']), ('credit', 'inflow', Decimal('10590.18')))
        self.assertEqual((r['account_hint'], r['balance'], r['tx_date']), ('4252', Decimal('2412937.20'), date(2026, 9, 17)))
        self.assertEqual(r['counterparty'], 'E DEVAKIKUMAR')

    def test_dbs_debit_balance_without_space(self):
        r = x('Dear Customer, Your account no XXXXXXXX7799 is debited with INR 100.00 on 17-Sep-2026. Current Balance is INR10971.14.')
        self.assertEqual((r['kind'], r['amount'], r['account_hint'], r['balance']), ('debit', Decimal('100.00'), '7799', Decimal('10971.14')))

    def test_hdfc_upi_sent_and_imps_to_own_account(self):
        r = x('Sent Rs.942.50\nFrom HDFC Bank A/C *8196\nTo HINDUSTAN PETROLEUM CORPO\nOn 06/09/26\nRef 315385837816')
        self.assertEqual((r['kind'], r['amount'], r['account_hint'], r['counterparty']), ('debit', Decimal('942.50'), '8196', 'HINDUSTAN PETROLEUM CORPO'))
        r = x('IMPS INR 10,000.00 sent from HDFC Bank A/c XX8196 on 20-09-26 To A/c xxxxxxxxxx7799 Ref-620148884803')
        self.assertEqual((r['account_hint'], r['to_account_hint']), ('8196', '7799'))

    def test_hdfc_daily_balance(self):
        r = x('Available Bal in HDFC Bank A/c XX8196 as on yesterday:29-SEP-26 is INR 2,08,316.85. Cheques are subject to clearing.')
        self.assertEqual((r['kind'], r['balance'], r['balance_date']), ('balance', Decimal('208316.85'), date(2026, 9, 29)))

    def test_cards(self):
        r = x('Hi! Your txn of ₹1,574.00 at Kaveri Milk Parlour on your Scapia Federal RuPay credit card was successful.')
        self.assertEqual((r['kind'], r['amount'], r['counterparty']), ('card_spend', Decimal('1574.00'), 'Kaveri Milk Parlour'))
        r = x('Spent INR 8778 Axis Bank Card no. XX2133 23-09-26 07:16:48 IST Axis Bill p Avl Limit: INR 271465 Not you?')
        self.assertEqual((r['kind'], r['account_hint'], r['balance']), ('card_spend', '2133', None))
        r = x('Payment of INR 1878 has been received towards your Axis Bank Credit Card XX2133 on 08-09-26 - Axis Bank')
        self.assertEqual((r['kind'], r['direction']), ('cc_payment', 'inflow'))
        r = x('Bill Paid: FederaBaCC Bill 7760823455 of Rs. 30600.26 paid on 10-Sep-2026 from HDFC Bank Account xx8196 via SmartPay.')
        self.assertEqual((r['kind'], r['account_hint']), ('cc_bill_paid', '8196'))

    def test_non_transactions(self):
        self.assertEqual(x('Payment of INR 1878 for Axis Bank Credit Card no. XX2133 is due on 11-09-26. Ignore if paid.')['kind'], 'reminder')
        self.assertEqual(x('your payment of Rs. 39 for your PREPAID 7760823455 was unsuccessful.')['kind'], 'failed')
        self.assertEqual(x('Get a Personal Loan at 10.49%. Click https://x.in/abc')['kind'], 'promotion')
        r = x('Purchase in Folio 1050928014 in ABSL Nifty Midcap 150 Index Direct-Growth for Rs.100.00, NAV 24.9765 / Trade date 28-Sep-2026 is processed & 4.004 units allotted.')
        self.assertEqual((r['kind'], r['amount']), ('mf_purchase', Decimal('100.00')))

    def test_sender_normalized(self):
        self.assertEqual({normalize_sender(s) for s in ('AD-FEDBNK-S', 'VA-FEDBNK', 'FEDBNK-T')}, {'FEDBNK'})


class ProcessMessageTests(TestCase):
    def setUp(self):
        self.household = Household.objects.create(name='Rao Family')
        self.anu = Member.objects.create(household=self.household, full_name='Anushree L')
        self.ln = Member.objects.create(household=self.household, full_name='Lakshminarayana K G')
        self.federal = Account.objects.create(household=self.household, name='LN Federal (3422)', account_type='bank',
                                              institution_name='Federal Bank', primary_member=self.ln)
        self.dbs = Account.objects.create(household=self.household, name='Anu DBS', account_type='bank', primary_member=self.anu)
        self.scapia = Account.objects.create(household=self.household, name='LN Scapia credit card', account_type='credit_card',
                                             institution_name='Federal Bank')

    def _msg(self, body, sender='AD-FEDBNK-S', when=datetime(2026, 9, 26, 18, 0, tzinfo=timezone.utc)):
        return SmsMessage.objects.create(household=self.household, sender=sender, body=body, received_at=when, raw_payload={})

    def _process(self, msg, rules=None):
        from sms_ingestion.autofill import process_message
        parsed = process_message(msg, rules or [])
        msg.save()
        return parsed

    def test_account_owner_and_balance_filled_from_text(self):
        from valuations.models import ValuationSnapshot
        msg = self._msg('Debited Rs 1227.00 from a/c X3422 on 26Sep26 23:40 via UPI to ANNAPPA. Ref 382727552218.Bal Rs 54513.42. -Federal Bank')
        parsed = self._process(msg)
        self.assertEqual((parsed['account'], parsed['member'], parsed['classification']), (str(self.federal.id), str(self.ln.id), 'spend'))
        self.assertEqual(msg.confidence, 1.0)
        snap = ValuationSnapshot.objects.get(account=self.federal)
        self.assertEqual((snap.balance, snap.valuation_date), (Decimal('54513.42'), date(2026, 9, 26)))

    def test_balance_never_overrides_a_newer_or_manual_reading(self):
        from valuations.models import ValuationSnapshot
        ValuationSnapshot.objects.create(household=self.household, account=self.federal, balance=Decimal('100'),
                                         valuation_date=date(2026, 9, 26), source='manual')
        self._process(self._msg('Debited Rs 10.00 from a/c X3422 on 26Sep26 via UPI to A B. Bal Rs 90.00. -Federal Bank'))
        self.assertEqual(ValuationSnapshot.objects.get(account=self.federal).balance, Decimal('100'))

    def test_transfer_to_family_member_is_internal(self):
        msg = self._msg('Debited Rs 25000.00 from a/c X3422 on 26Sep26 via UPI to ANUSHREE L. Ref 565311987471. -Federal Bank')
        self.assertEqual(self._process(msg)['classification'], 'internal_transfer')

    def test_investment_payee(self):
        msg = self._msg('Kotak Mutual Fund has received Rs 100.00 from your A/c 3422 via NEFT on 26-Sep-2026 09:04:06. Ref no. FBBT1 - Federal Bank')
        parsed = self._process(msg)
        self.assertEqual((parsed['kind'], parsed['transaction_type']), ('investment_debit', 'buy'))

    def test_card_sms_without_digits_uses_the_only_card_at_that_bank(self):
        msg = self._msg('Hi! Your txn of ₹50.00 at Bhats Shop on your Scapia Federal RuPay credit card was successful.', sender='VM-FEDSCP-S')
        self.assertEqual(self._process(msg)['account'], str(self.scapia.id))

    def test_unknown_digits_learned_on_approval(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from core.models import UserProfile
        user = get_user_model().objects.create_user(username='sms-admin', password='x')
        UserProfile.objects.create(user=user, household=self.household, role='admin', status='approved')
        client = APIClient()
        client.force_authenticate(user=user)

        dbs_sms = 'Dear Customer, Your account no XXXXXXXX7799 is debited with INR 100.00 on 26-Sep-2026. Current Balance is INR10971.14.'
        first = self._msg(dbs_sms, sender='JM-DBSBNK-S')
        self.assertNotIn('account', self._process(first))
        response = client.post(f'/api/sms-messages/{first.id}/approve/', {'account': str(self.dbs.id)}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.dbs.refresh_from_db()
        self.assertEqual(self.dbs.sms_identifiers, '7799')

        second = self._msg(dbs_sms.replace('100.00', '55.00'), sender='JM-DBSBNK-S', when=datetime(2026, 9, 27, tzinfo=timezone.utc))
        self.assertEqual(self._process(second)['account'], str(self.dbs.id))

    def test_message_direction_beats_a_per_sender_rule(self):
        rule = SmsRule.objects.create(household=self.household, name='Federal', conditions={'field': 'sender', 'op': 'contains', 'value': 'FEDBNK'},
                                      direction='outflow', spend_category='groceries')
        msg = self._msg('Your A/c X3422 is credited with INR 500.00 on 26-Sep-2026 from SOMEONE. -Federal Bank')
        parsed = self._process(msg, [rule])
        self.assertEqual((parsed['direction'], parsed['spend_category'], msg.raw_payload['matched_rule_name']), ('inflow', 'groceries', 'Federal'))


class SmsMessageDetailTests(TestCase):
    def test_review_page_can_load_one_message_with_what_was_read(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from core.models import UserProfile
        from sms_ingestion.autofill import process_message
        household = Household.objects.create(name='Pai Family')
        user = get_user_model().objects.create_user(username='sms-viewer', password='x')
        UserProfile.objects.create(user=user, household=household, role='admin', status='approved')
        client = APIClient()
        client.force_authenticate(user=user)
        msg = SmsMessage.objects.create(household=household, sender='AD-FEDBNK-S', received_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
                                        body='Debited Rs 12.00 from a/c X3422 on 26Sep26 via UPI to A SHOP. Ref 123456789. -Federal Bank', raw_payload={})
        process_message(msg, [])
        msg.save()
        response = client.get(f'/api/sms-messages/{msg.id}/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['parsed_tx']['kind'], response.data['parsed_tx']['account_hint']), ('debit', '3422'))


class HdfcFormatTests(TestCase):
    def test_hdfc_formats(self):
        r = x('Update! INR 2,07,555.00 deposited in HDFC Bank A/c XX8196 on 25-SEP-26 for NEFT Cr-CHAS0INBX01-NEXTHINK INDIA')
        self.assertEqual((r['kind'], r['direction'], r['amount'], r['account_hint']), ('credit', 'inflow', Decimal('207555.00'), '8196'))
        r = x('UPI ATM Withdrawal:Rs.10000 From:HDFC Bank A/c 8196 At:HDFC ATM ATM UPI RRN:371632189728 on 27/09/26')
        self.assertEqual((r['kind'], r['amount'], r['account_hint']), ('debit', Decimal('10000'), '8196'))
        r = x('Payment Successful! Rs. 10000.00 from A/c **********8196 to RAZPBSEINDIACOM via HDFC Bank NetBanking.')
        self.assertEqual((r['kind'], r['amount'], r['account_hint']), ('debit', Decimal('10000.00'), '8196'))
        r = x('HDFC Bank:Rs. 1000.00 debited from a/c *8196 on 27/09/26 to a/c **1901 (UPI Ref No. 730933769053). Not you? Call on 18002586161 to report')
        self.assertEqual((r['counterparty'], r['to_account_hint']), ('', '1901'))
        r = x('Toll Paid!  Rs.15 for KA03AE2739  At Brahamarakotlu Toll Plaza  On 2026-09-05 22:59:42  Wallet Bal: Rs.413.35')
        self.assertEqual((r['kind'], r['amount']), ('debit', Decimal('15')))
        r = x('Sent Rs.34932.07 From HDFC Bank A/C *8196 To CRED On 05/09/26 Ref 652215737479')
        self.assertEqual(r['kind'], 'cc_bill_paid')


class SmsBalanceVsDailyCopyTests(TestCase):
    """The daily job writes 'Carried forward' copies of every account balance; an
    SMS balance must replace them, not be blocked by them."""

    def setUp(self):
        from valuations.models import ValuationSnapshot
        self.household = Household.objects.create(name='Hegde Family')
        self.hdfc = Account.objects.create(household=self.household, name='LN HDFC (8196)', account_type='bank')
        for d, note in ((date(2026, 9, 30), 'Carried forward from 2026-09-29'), (date(2026, 10, 1), 'Carried forward from 2026-09-30'),
                        (date(2026, 10, 2), 'Carried forward from 2026-10-01')):
            ValuationSnapshot.objects.create(household=self.household, account=self.hdfc, balance=Decimal('361393'),
                                             valuation_date=d, source='api', notes=note)

    def test_sms_balance_replaces_copy_and_updates_later_copies(self):
        from insights.services import compute_household_accounts
        from ledger.models import Transaction
        from sms_ingestion.autofill import process_message
        from valuations.models import ValuationSnapshot
        Transaction.objects.create(household=self.household, account=self.hdfc, tx_date=date(2026, 10, 2),
                                   amount=Decimal('1000'), direction='outflow', transaction_type='withdrawal')
        msg = SmsMessage.objects.create(
            household=self.household, sender='AD-HDFCBK-S', received_at=datetime(2026, 10, 2, 2, 32, tzinfo=timezone.utc), raw_payload={},
            body='Available Bal in HDFC Bank A/c XX8196 as on yesterday:01-OCT-26 is INR 1,03,239.85. Cheques are subject to clearing.',
        )
        process_message(msg, [])
        on_day = ValuationSnapshot.objects.get(account=self.hdfc, valuation_date=date(2026, 10, 1))
        self.assertEqual((on_day.balance, on_day.notes.startswith('From SMS')), (Decimal('103239.85'), True))
        self.assertEqual(ValuationSnapshot.objects.get(account=self.hdfc, valuation_date=date(2026, 10, 2)).balance, Decimal('102239.85'))
        balance = next(a['balance'] for a in compute_household_accounts(self.household.id, date(2026, 10, 2)) if a['account_id'] == self.hdfc.id)
        self.assertEqual(balance, '102239.85')

    def test_manual_reading_still_wins(self):
        from sms_ingestion.autofill import process_message
        from valuations.models import ValuationSnapshot
        ValuationSnapshot.objects.create(household=self.household, account=self.hdfc, balance=Decimal('5'),
                                         valuation_date=date(2026, 10, 1), source='manual')
        msg = SmsMessage.objects.create(
            household=self.household, sender='AD-HDFCBK-S', received_at=datetime(2026, 10, 2, 2, 32, tzinfo=timezone.utc), raw_payload={},
            body='Available Bal in HDFC Bank A/c XX8196 as on yesterday:01-OCT-26 is INR 1,03,239.85.',
        )
        process_message(msg, [])
        self.assertFalse(ValuationSnapshot.objects.filter(account=self.hdfc, notes__startswith='From SMS').exists())


class SmsAutomationAndPendingTransactionTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from core.models import UserProfile
        from sms_ingestion.models import SmsApiKey

        self.household = Household.objects.create(name='Auto Family')
        self.member = Member.objects.create(household=self.household, full_name='Aarav Rao')
        self.bank = Account.objects.create(
            household=self.household, name='Aarav HDFC (8196)', account_type='bank',
            institution_name='HDFC Bank', primary_member=self.member,
        )
        self.api_key = SmsApiKey.objects.create(household=self.household, label='Phone')
        self.user = get_user_model().objects.create_user(username='auto-admin', password='x')
        UserProfile.objects.create(user=self.user, household=self.household, role='admin', status='approved')
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _ingest(self, body, sender='AD-HDFCBK-S', ts='2026-10-05T10:00:00Z'):
        from rest_framework.test import APIClient
        device = APIClient()
        device.credentials(HTTP_AUTHORIZATION=f'Bearer {self.api_key.token}')
        return device.post('/api/sms/ingest', {'sender': sender, 'body': body, 'timestamp': ts}, format='json')

    def test_ingest_creates_pending_transaction_without_touching_ledger(self):
        from ledger.models import PendingTransaction, Transaction
        resp = self._ingest('Sent Rs.450.00\nFrom HDFC Bank A/C *8196\nTo ZOMATO\nOn 05/10/26\nRef 998877665544')
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data['status'], 'pending')
        self.assertEqual(Transaction.objects.count(), 0)
        pending = PendingTransaction.objects.get(sms_message_id=resp.data['id'])
        self.assertEqual((pending.amount, pending.account_id, pending.direction, pending.is_ready),
                         (Decimal('450.00'), self.bank.id, 'outflow', True))
        self.assertEqual(resp.data['pending_transaction_id'], pending.pk)

    def test_two_way_approve_from_pending_transaction_syncs_sms(self):
        from ledger.models import PendingTransaction, Transaction
        resp = self._ingest('Sent Rs.250.00\nFrom HDFC Bank A/C *8196\nTo CAFE\nOn 05/10/26\nRef 112233445566')
        pending_id = resp.data['pending_transaction_id']

        # Edit draft before approving
        patch = self.client.patch(f'/api/pending-transactions/{pending_id}/',
                                  {'spend_category': 'food', 'amount': '260.00'}, format='json')
        self.assertEqual(patch.status_code, 200, patch.data)
        self.assertTrue(patch.data['user_edited'])

        # Re-read rules must NOT clobber user_edited draft
        reapply = self.client.post('/api/sms-messages/reapply-rules/', {'ids': [resp.data['id']]}, format='json')
        self.assertEqual(reapply.status_code, 200)
        self.assertEqual(PendingTransaction.objects.get(pk=pending_id).amount, Decimal('260.00'))

        # Approve from PendingTransaction side
        app = self.client.post(f'/api/pending-transactions/{pending_id}/approve/', {}, format='json')
        self.assertEqual(app.status_code, 200, app.data)
        tx = Transaction.objects.get(pk=app.data['transaction_id'])
        self.assertEqual((tx.amount, tx.spend_category, tx.idempotency_key), (Decimal('260.00'), 'food', f'sms:{resp.data["id"]}'))

        msg = SmsMessage.objects.get(pk=resp.data['id'])
        self.assertEqual((msg.status, msg.imported_transaction_id, msg.imported_target_type),
                         ('approved', tx.pk, 'transaction'))

    def test_two_way_reject_from_sms_syncs_pending_transaction(self):
        from ledger.models import PendingTransaction
        resp = self._ingest('Sent Rs.99.00\nFrom HDFC Bank A/C *8196\nTo TEST SHOP\nOn 05/10/26\nRef 556677889900')
        rej = self.client.post(f'/api/sms-messages/{resp.data["id"]}/reject/', {}, format='json')
        self.assertEqual(rej.status_code, 200)
        self.assertEqual(PendingTransaction.objects.get(pk=resp.data['pending_transaction_id']).status, 'rejected')

    def test_fetch_from_waiting_sms_backfills_only_transactions(self):
        from ledger.models import PendingTransaction
        tx_sms = SmsMessage.objects.create(
            household=self.household, sender='AD-HDFCBK-S', received_at=datetime(2026, 10, 4, tzinfo=timezone.utc),
            body='Sent Rs.120.00\nFrom HDFC Bank A/C *8196\nTo BAKERY\nOn 04/10/26\nRef 223344556677', raw_payload={},
        )
        SmsMessage.objects.create(
            household=self.household, sender='AD-HDFCBK-S', received_at=datetime(2026, 10, 4, tzinfo=timezone.utc),
            body='Your OTP is 123456 for login.', raw_payload={},
        )
        res = self.client.post('/api/pending-transactions/fetch-from-sms/', {}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data['created'], res.data['skipped_non_tx']), (1, 1))
        self.assertTrue(PendingTransaction.objects.filter(sms_message=tx_sms).exists())

    def test_merchant_category_learning_and_duplicate_block_auto_approve(self):
        from ledger.models import Transaction
        from sms_ingestion.models import SmsSettings
        Transaction.objects.create(
            household=self.household, account=self.bank, tx_date=date(2026, 10, 1),
            amount=Decimal('500.00'), direction='outflow', transaction_type='withdrawal',
            classification='spend', spend_category='food', description='SWIGGY',
        )
        settings = SmsSettings.objects.create(household=self.household, auto_approve_transactions=True, auto_approve_balances=True)

        # Fresh Swiggy spend -> learns 'food' and auto-approves
        r1 = self._ingest('Sent Rs.310.00\nFrom HDFC Bank A/C *8196\nTo SWIGGY\nOn 05/10/26\nRef 887766554433')
        self.assertEqual((r1.data['status'], r1.data['auto_approved'], r1.data['imported_target_type']),
                         ('approved', True, 'transaction'))
        self.assertEqual(Transaction.objects.get(pk=r1.data['imported_transaction_id']).spend_category, 'food')

        # Duplicate within +/- 1 day -> blocked from auto-approval, flagged
        r2 = self._ingest('Sent Rs.500.00\nFrom HDFC Bank A/C *8196\nTo SWIGGY\nOn 02/10/26\nRef 111122223333',
                          ts='2026-10-02T10:00:00Z')
        self.assertEqual(r2.data['status'], 'pending')
        self.assertIsNotNone(r2.data['duplicate_transaction_id'])

        # Balance-only SMS -> auto-approves with target_type=balance_snapshot
        r3 = self._ingest('Available Bal in HDFC Bank A/c XX8196 as on yesterday:04-OCT-26 is INR 50,000.00.',
                          ts='2026-10-05T08:00:00Z')
        self.assertEqual((r3.data['status'], r3.data['auto_approved'], r3.data['imported_target_type']),
                         ('approved', True, 'balance_snapshot'))

        # MF purchase -> never auto-approved
        r4 = self._ingest('Kotak Mutual Fund has received Rs 100.00 from your A/c 8196 via NEFT on 05-Oct-2026 09:04:06. Ref no. FBBT99',
                          ts='2026-10-05T09:05:00Z')
        self.assertEqual(r4.data['status'], 'pending')
        settings.refresh_from_db()

    def test_settings_endpoint_and_bulk_approve(self):
        # Defaults to off
        get_res = self.client.get(f'/api/sms-settings/?household={self.household.id}')
        self.assertEqual(get_res.status_code, 200)
        self.assertFalse(get_res.data['auto_approve_transactions'])
        patch_res = self.client.patch('/api/sms-settings/', {'auto_approve_balances': True}, format='json')
        self.assertTrue(patch_res.data['auto_approve_balances'])

        self._ingest('Sent Rs.150.00\nFrom HDFC Bank A/C *8196\nTo METRO\nOn 05/10/26\nRef 776655443322')
        dry = self.client.post('/api/pending-transactions/bulk-approve/', {'all_ready': True, 'dry_run': True}, format='json')
        self.assertEqual(dry.data['eligible'], 1)
        live = self.client.post('/api/pending-transactions/bulk-approve/', {'all_ready': True}, format='json')
        self.assertEqual(live.data['approved'], 1)

    def test_per_rule_auto_approve(self):
        SmsRule.objects.create(
            household=self.household, name='Auto HDFC Coffee', is_active=True, auto_approve=True,
            conditions={'field': 'body', 'op': 'contains', 'value': 'STARBUCKS'},
            spend_category='food',
        )
        res = self._ingest('Sent Rs.420.00\nFrom HDFC Bank A/C *8196\nTo STARBUCKS\nOn 05/10/26\nRef 445566778899')
        self.assertEqual((res.data['status'], res.data['auto_approved']), ('approved', True))
