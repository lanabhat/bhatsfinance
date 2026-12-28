import { useCallback, useEffect, useState } from 'react'
import { ArrowUpRight, CheckCircle2, Edit3, RefreshCw, XCircle } from 'lucide-react'
import { pendingTransactionApi } from '../../api/pendingTransactionApi'
import type { PendingTransactionPatch } from '../../api/pendingTransactionApi'
import { normalizeApiError } from '../../hooks/errorUtils'
import { accountsLink, ledgerLink } from '../../lib/deepLinks'
import { fmtCount } from '../../lib/fmt'
import type { ExpenseCategory, OptionItem, PendingTransaction, Tag, TransactionClassification } from '../../types/domain'
import { Amount } from '../ui/Amount'
import { Badge } from '../ui/Badge'
import { Button } from '../ui/Button'
import { Card } from '../ui/Card'
import { DateText } from '../ui/DateText'
import { EmptyState } from '../ui/EmptyState'
import { Field, Input, Select } from '../ui/Input'
import { Notice } from '../ui/Notice'
import { Sheet } from '../ui/Sheet'

type Props = {
  householdId: number
  memberOptions: OptionItem[]
  accountOptions: OptionItem[]
  instrumentOptions: OptionItem[]
  spendCategories: ExpenseCategory[]
  tags: Tag[]
  canWrite: boolean
  initialOpenId?: number | null
  onChanged: () => void | Promise<void>
  onCountChange?: (count: number) => void
}

const TX_TYPE_OPTIONS = [
  'withdrawal', 'deposit', 'cc_bill_payment', 'buy', 'sell', 'dividend',
  'interest', 'salary', 'emi', 'premium', 'tax_payment', 'tax_refund', 'other',
]

const KIND_LABELS: Record<string, string> = {
  debit: 'Money out', credit: 'Money in', card_spend: 'Card spend', card_refund: 'Card refund',
  cc_payment: 'Card bill received', cc_bill_paid: 'Card bill paid', mf_purchase: 'Fund purchase',
  investment_debit: 'Investment debit',
}

export function PendingTransactionsPanel({
  householdId, memberOptions, accountOptions, instrumentOptions, spendCategories, tags,
  canWrite, initialOpenId, onChanged, onCountChange,
}: Props) {
  const [rows, setRows] = useState<PendingTransaction[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [rereadFirst, setRereadFirst] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [editing, setEditing] = useState<PendingTransaction | null>(null)
  const [confirmApproveAll, setConfirmApproveAll] = useState<{ eligible: number } | null>(null)

  const load = useCallback(async () => {
    if (!householdId) return
    setLoading(true)
    setError('')
    try {
      const list = await pendingTransactionApi.list(householdId, { status: 'pending' })
      setRows(list)
      onCountChange?.(list.length)
      if (initialOpenId) {
        const match = list.find((r) => r.id === initialOpenId)
        if (match) setEditing(match)
      }
    } catch (e) {
      setError(normalizeApiError(e))
    } finally {
      setLoading(false)
    }
  }, [householdId, initialOpenId, onCountChange])

  useEffect(() => { void load() }, [load])

  const fetchFromSms = async () => {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const res = await pendingTransactionApi.fetchFromSms(rereadFirst)
      setNotice(
        `Scanned ${fmtCount(res.scanned)} waiting SMS: ${fmtCount(res.created)} draft${res.created === 1 ? '' : 's'} created (${fmtCount(res.ready)} ready, ${fmtCount(res.duplicates)} possible duplicate${res.duplicates === 1 ? '' : 's'}, ${fmtCount(res.skipped_non_tx)} non-transaction).`,
      )
      await load()
    } catch (e) {
      setError(normalizeApiError(e))
    } finally {
      setBusy(false)
    }
  }

  const startApproveAll = async () => {
    setBusy(true)
    setError('')
    try {
      const preview = await pendingTransactionApi.bulkApprove({ all_ready: true, dry_run: true })
      setConfirmApproveAll({ eligible: preview.eligible ?? 0 })
    } catch (e) {
      setError(normalizeApiError(e))
    } finally {
      setBusy(false)
    }
  }

  const runApproveAll = async () => {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const res = await pendingTransactionApi.bulkApprove({ all_ready: true })
      setConfirmApproveAll(null)
      setNotice(
        `Approved ${fmtCount(res.approved ?? 0)} transaction${res.approved === 1 ? '' : 's'}` +
        ((res.skipped_duplicates ?? 0) > 0 ? `, skipped ${fmtCount(res.skipped_duplicates ?? 0)} duplicate${res.skipped_duplicates === 1 ? '' : 's'}` : '') +
        ((res.skipped_incomplete ?? 0) > 0 ? `, ${fmtCount(res.skipped_incomplete ?? 0)} incomplete` : '') + '.',
      )
      await load()
      await onChanged()
    } catch (e) {
      setError(normalizeApiError(e))
    } finally {
      setBusy(false)
    }
  }

  const approveOne = async (row: PendingTransaction) => {
    setBusy(true)
    setError('')
    try {
      await pendingTransactionApi.approve(row.id)
      setNotice(`Approved draft #${row.id} and synced linked SMS.`)
      await load()
      await onChanged()
    } catch (e) {
      setError(normalizeApiError(e))
    } finally {
      setBusy(false)
    }
  }

  const rejectOne = async (row: PendingTransaction) => {
    setBusy(true)
    setError('')
    try {
      await pendingTransactionApi.reject(row.id)
      setNotice(`Rejected draft #${row.id} and linked SMS.`)
      await load()
    } catch (e) {
      setError(normalizeApiError(e))
    } finally {
      setBusy(false)
    }
  }

  const readyCount = rows.filter((r) => r.is_ready).length

  return (
    <div className="grid gap-4">
      <Card
        title="Pending review"
        subtitle="Draft transactions created from SMS. Edit any field before approving — nothing affects balances or reports until approved."
        actions={canWrite ? (
          <div className="flex flex-wrap items-center gap-2">
            <label className="inline-flex items-center gap-2 text-xs text-ink-muted">
              <input type="checkbox" checked={rereadFirst} onChange={(e) => setRereadFirst(e.target.checked)} />
              Re-read rules
            </label>
            <Button size="sm" variant="secondary" loading={busy} icon={<RefreshCw className="h-3.5 w-3.5" />} onClick={() => void fetchFromSms()}>
              Fetch from waiting SMS
            </Button>
            {readyCount > 0 && (
              <Button size="sm" variant="primary" loading={busy} onClick={() => void startApproveAll()}>
                Approve all ready ({fmtCount(readyCount)})
              </Button>
            )}
          </div>
        ) : undefined}
        flush={rows.length > 0}
      >
        {(notice || error) && (
          <div className="px-4 pb-3 md:px-6">
            {error && <Notice tone="danger" title={error} />}
            {!error && notice && <Notice tone="success" title={notice} />}
          </div>
        )}

        {confirmApproveAll && (
          <div className="px-4 pb-3 md:px-6">
            <Notice
              tone="info"
              title={`Approve ${fmtCount(confirmApproveAll.eligible)} ready transaction${confirmApproveAll.eligible === 1 ? '' : 's'}?`}
              action={(
                <div className="flex items-center gap-2">
                  <Button size="sm" variant="secondary" onClick={() => setConfirmApproveAll(null)}>Cancel</Button>
                  <Button size="sm" variant="primary" loading={busy} onClick={() => void runApproveAll()}>Confirm approve</Button>
                </div>
              )}
            >
              Duplicates, transfers, investment debits and incomplete drafts are skipped automatically.
            </Notice>
          </div>
        )}

        {loading ? (
          <p className="px-4 py-8 text-center text-sm text-ink-muted md:px-6">Loading pending transactions…</p>
        ) : rows.length === 0 ? (
          <EmptyState
            icon={<CheckCircle2 />}
            title="No pending transactions"
            description="New bank/card SMS create drafts here automatically. Use “Fetch from waiting SMS” to scan older pending messages."
          />
        ) : (
          <ul className="m-0 list-none divide-y divide-line p-0">
            {rows.map((row) => (
              <li key={row.id} className="grid gap-3 px-4 py-3 md:grid-cols-[minmax(0,1fr)_auto] md:items-center md:px-6">
                <div className="min-w-0 grid gap-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-ink">
                      {row.description || KIND_LABELS[row.kind] || 'SMS transaction'}
                    </span>
                    {row.tx_date && <span className="text-xs text-ink-muted"><DateText value={row.tx_date} format="short" /></span>}
                    {row.is_ready && <Badge tone="success">Ready</Badge>}
                    {row.duplicate_transaction_id && (
                      <a href={ledgerLink({ open: row.duplicate_transaction_id })} className="inline-flex items-center gap-1">
                        <Badge tone="warning">Duplicate #{row.duplicate_transaction_id}</Badge>
                      </a>
                    )}
                    {row.user_edited && <Badge tone="info">Edited</Badge>}
                    {!row.account && <Badge tone="warning">Needs account</Badge>}
                    {(row.kind === 'mf_purchase' || row.kind === 'investment_debit') && !row.instrument && <Badge tone="info">Pick fund</Badge>}
                  </div>
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ink-muted">
                    {row.account ? (
                      <a href={accountsLink({}, row.account)} className="inline-flex items-center gap-1 text-accent hover:underline">
                        {row.account_name || `Account #${row.account}`} <ArrowUpRight className="h-3 w-3" aria-hidden />
                      </a>
                    ) : (
                      <span>{row.account_hint ? `Account •••${row.account_hint}` : 'No account matched'}</span>
                    )}
                    {row.member_name && <span>{row.member_name}</span>}
                    {row.classification && <span>{row.classification.replace('_', ' ')}</span>}
                    {row.spend_category && <span>{row.spend_category}</span>}
                    {row.external_reference && <span>Ref {row.external_reference}</span>}
                    {row.sms_message && (
                      <a href={`#/sms/${row.sms_message}`} className="inline-flex items-center gap-1 text-accent hover:underline">
                        SMS {row.sms_sender || `#${row.sms_message}`} <ArrowUpRight className="h-3 w-3" aria-hidden />
                      </a>
                    )}
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 md:justify-end">
                  {row.amount ? (
                    <Amount
                      value={row.direction === 'outflow' ? -Number(row.amount) : Number(row.amount)}
                      signed
                      tone={row.direction === 'inflow' ? 'credit' : 'debit'}
                      className="text-sm font-semibold"
                    />
                  ) : (
                    <span className="text-xs text-ink-muted">No amount</span>
                  )}
                  {canWrite && (
                    <div className="flex items-center gap-1">
                      <Button size="sm" variant="secondary" icon={<Edit3 className="h-3.5 w-3.5" />} onClick={() => setEditing(row)}>
                        Edit
                      </Button>
                      <Button
                        size="sm"
                        variant={row.duplicate_transaction_id ? 'secondary' : 'primary'}
                        disabled={busy || !row.account || !row.amount || !row.direction || !row.tx_date}
                        onClick={() => void approveOne(row)}
                      >
                        Approve
                      </Button>
                      <Button size="sm" variant="ghost" aria-label={`Reject draft ${row.id}`} onClick={() => void rejectOne(row)}>
                        <XCircle className="h-4 w-4 text-danger" aria-hidden />
                      </Button>
                    </div>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>

      {editing && (
        <PendingEditSheet
          row={editing}
          memberOptions={memberOptions}
          accountOptions={accountOptions}
          instrumentOptions={instrumentOptions}
          spendCategories={spendCategories}
          tags={tags}
          onClose={() => setEditing(null)}
          onSaved={async (msg) => {
            setEditing(null)
            setNotice(msg)
            await load()
            await onChanged()
          }}
        />
      )}
    </div>
  )
}

function PendingEditSheet({
  row, memberOptions, accountOptions, instrumentOptions, spendCategories, tags, onClose, onSaved,
}: {
  row: PendingTransaction
  memberOptions: OptionItem[]
  accountOptions: OptionItem[]
  instrumentOptions: OptionItem[]
  spendCategories: ExpenseCategory[]
  tags: Tag[]
  onClose: () => void
  onSaved: (message: string) => Promise<void>
}) {
  const [account, setAccount] = useState(row.account ? String(row.account) : '')
  const [member, setMember] = useState(row.member ? String(row.member) : '')
  const [instrument, setInstrument] = useState(row.instrument ? String(row.instrument) : '')
  const [direction, setDirection] = useState<'inflow' | 'outflow'>(row.direction === 'inflow' ? 'inflow' : 'outflow')
  const [amount, setAmount] = useState(row.amount ?? '')
  const [txDate, setTxDate] = useState(row.tx_date ?? '')
  const [txType, setTxType] = useState(row.transaction_type || 'other')
  const [classification, setClassification] = useState<TransactionClassification>(row.classification || '')
  const [spendCategory, setSpendCategory] = useState(row.spend_category || '')
  const [description, setDescription] = useState(row.description || '')
  const [reference, setReference] = useState(row.external_reference || '')
  const [notes, setNotes] = useState(row.notes || '')
  const [quantity, setQuantity] = useState(row.quantity ?? '')
  const [affectsBalance, setAffectsBalance] = useState(row.affects_balance)
  const [tagIds, setTagIds] = useState<number[]>(row.tags ?? [])
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const payload = (): PendingTransactionPatch => ({
    account: account ? Number(account) : null,
    member: member ? Number(member) : null,
    instrument: instrument ? Number(instrument) : null,
    direction,
    amount: amount || null,
    tx_date: txDate || null,
    transaction_type: txType,
    classification,
    spend_category: classification === 'spend' ? spendCategory : '',
    description,
    external_reference: reference,
    notes,
    quantity: instrument && quantity ? quantity : null,
    affects_balance: affectsBalance,
    tags: tagIds,
  })

  const save = async (andApprove: boolean) => {
    setSaving(true)
    setError('')
    try {
      if (andApprove) {
        await pendingTransactionApi.approve(row.id, payload())
        await onSaved(`Approved transaction from draft #${row.id} and synced SMS.`)
      } else {
        await pendingTransactionApi.update(row.id, payload())
        await onSaved(`Saved changes to draft #${row.id}.`)
      }
    } catch (e) {
      setError(normalizeApiError(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Sheet
      title={`Edit draft #${row.id}`}
      subtitle={row.sms_sender ? `From SMS · ${row.sms_sender}` : undefined}
      onClose={onClose}
      wide
      footer={(
        <div className="flex w-full items-center justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>Cancel</Button>
          <Button variant="secondary" loading={saving} onClick={() => void save(false)}>Save draft</Button>
          <Button variant="primary" loading={saving} onClick={() => void save(true)}>Save &amp; approve</Button>
        </div>
      )}
    >
      <div className="grid gap-4">
        {row.sms_body && (
          <div className="rounded-[var(--radius-md)] border border-line bg-surface-2 p-3 text-sm text-ink-2">
            <p className="whitespace-pre-wrap">{row.sms_body}</p>
            {row.sms_message && (
              <a href={`#/sms/${row.sms_message}`} className="mt-2 inline-flex items-center gap-1 text-xs font-medium text-accent hover:underline">
                Open SMS review <ArrowUpRight className="h-3.5 w-3.5" aria-hidden />
              </a>
            )}
          </div>
        )}
        {row.duplicate_transaction_id && (
          <Notice
            tone="warning"
            title={`Possible duplicate of transaction #${row.duplicate_transaction_id}`}
            action={<a href={ledgerLink({ open: row.duplicate_transaction_id })} className="text-xs font-medium text-accent hover:underline">Inspect</a>}
          >
            Saving &amp; approving will still record this transaction if you confirm it is distinct.
          </Notice>
        )}
        {error && <Notice tone="danger" title={error} />}

        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Account">
            <Select value={account} onChange={(e) => setAccount(e.target.value)}>
              <option value="">— select —</option>
              {accountOptions.map((a) => <option key={a.id} value={String(a.id)}>{a.label}</option>)}
            </Select>
          </Field>
          <Field label="Member">
            <Select value={member} onChange={(e) => setMember(e.target.value)}>
              <option value="">— none —</option>
              {memberOptions.map((m) => <option key={m.id} value={String(m.id)}>{m.label}</option>)}
            </Select>
          </Field>
          <Field label="Amount (₹)">
            <Input type="number" step="0.01" min="0.01" value={amount} onChange={(e) => setAmount(e.target.value)} />
          </Field>
          <Field label="Date">
            <Input type="date" value={txDate} onChange={(e) => setTxDate(e.target.value)} />
          </Field>
          <Field label="Direction">
            <Select value={direction} onChange={(e) => setDirection(e.target.value as 'inflow' | 'outflow')}>
              <option value="outflow">Money out (outflow)</option>
              <option value="inflow">Money in (inflow)</option>
            </Select>
          </Field>
          <Field label="Transaction type">
            <Select value={txType} onChange={(e) => setTxType(e.target.value)}>
              {TX_TYPE_OPTIONS.map((t) => <option key={t} value={t}>{t.replace(/_/g, ' ')}</option>)}
            </Select>
          </Field>
          <Field label="Classification">
            <Select value={classification} onChange={(e) => setClassification(e.target.value as TransactionClassification)}>
              <option value="">— none —</option>
              <option value="spend">Spend</option>
              <option value="income">Income</option>
              <option value="internal_transfer">Internal transfer</option>
              <option value="tracking">Tracking only</option>
            </Select>
          </Field>
          {classification === 'spend' && (
            <Field label="Spend category">
              <Select value={spendCategory} onChange={(e) => setSpendCategory(e.target.value)}>
                <option value="">— select —</option>
                {spendCategories.map((c) => <option key={c.id} value={c.key}>{c.label}</option>)}
              </Select>
            </Field>
          )}
          <Field label="Instrument (optional)">
            <Select value={instrument} onChange={(e) => setInstrument(e.target.value)}>
              <option value="">— none —</option>
              {instrumentOptions.map((i) => <option key={i.id} value={String(i.id)}>{i.label}</option>)}
            </Select>
          </Field>
          {instrument && (
            <Field label="Units / quantity">
              <Input type="number" step="0.000001" value={quantity} onChange={(e) => setQuantity(e.target.value)} />
            </Field>
          )}
          <Field label="Description / merchant">
            <Input value={description} onChange={(e) => setDescription(e.target.value)} />
          </Field>
          <Field label="External reference">
            <Input value={reference} onChange={(e) => setReference(e.target.value)} />
          </Field>
        </div>

        <Field label="Notes">
          <Input value={notes} onChange={(e) => setNotes(e.target.value)} placeholder="Optional" />
        </Field>

        {tags.length > 0 && (
          <Field label="Tags">
            <div className="flex flex-wrap gap-2">
              {tags.map((t) => {
                const selected = tagIds.includes(t.id)
                return (
                  <Button
                    key={t.id}
                    type="button"
                    size="sm"
                    variant={selected ? 'primary' : 'secondary'}
                    onClick={() => setTagIds((prev) => (selected ? prev.filter((id) => id !== t.id) : [...prev, t.id]))}
                  >
                    #{t.name}
                  </Button>
                )
              })}
            </div>
          </Field>
        )}

        <label className="flex items-start gap-2 text-sm text-ink-2">
          <input type="checkbox" checked={affectsBalance !== undefined && affectsBalance} onChange={(e) => setAffectsBalance(e.target.checked)} className="mt-1" />
          <span>Count toward this account&apos;s balance</span>
        </label>
      </div>
    </Sheet>
  )
}
