import { getJson, patchJson, postJson, toQueryString, unwrapList } from './http'
import type { ApiListResponse, PendingTransaction } from '../types/domain'

export type PendingTransactionPatch = Partial<Pick<
  PendingTransaction,
  | 'member' | 'account' | 'instrument' | 'tx_date' | 'amount' | 'quantity'
  | 'fees' | 'taxes' | 'currency' | 'direction' | 'transaction_type'
  | 'classification' | 'spend_category' | 'description' | 'external_reference'
  | 'notes' | 'affects_balance' | 'tags'
>>

export type FetchFromSmsResult = {
  scanned: number
  created: number
  ready: number
  duplicates: number
  skipped_non_tx: number
}

export type PendingBulkApproveResult = {
  eligible?: number
  total?: number
  approved?: number
  skipped_duplicates?: number
  skipped_incomplete?: number
  errors?: { id: number; error: string }[]
}

export const pendingTransactionApi = {
  list: (householdId: number, params: { status?: string; ready?: boolean; source?: string } = {}) =>
    getJson<ApiListResponse<PendingTransaction>>(
      `/api/pending-transactions/?${toQueryString({ household: householdId, status: params.status ?? 'pending', ready: params.ready, source: params.source })}`,
    ).then(unwrapList),

  update: (id: number, data: PendingTransactionPatch) =>
    patchJson<PendingTransaction>(`/api/pending-transactions/${id}/`, data),

  approve: (id: number, overrides: PendingTransactionPatch = {}) =>
    postJson<PendingTransaction & { transaction_id: number }>(`/api/pending-transactions/${id}/approve/`, overrides),

  reject: (id: number) =>
    postJson<PendingTransaction>(`/api/pending-transactions/${id}/reject/`, {}),

  bulkApprove: (payload: { ids?: number[]; all_ready?: boolean; dry_run?: boolean }) =>
    postJson<PendingBulkApproveResult>('/api/pending-transactions/bulk-approve/', payload),

  fetchFromSms: (rereadFirst = false) =>
    postJson<FetchFromSmsResult>('/api/pending-transactions/fetch-from-sms/', { reread_first: rereadFirst }),
}
