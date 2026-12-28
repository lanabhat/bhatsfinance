import { useMemo, useState } from 'react'
import { ArrowUpRight, BarChart3, ChevronRight } from 'lucide-react'
import { cn } from '../../lib/cn'
import { analyticsLink } from '../../lib/deepLinks'
import { fmtCount } from '../../lib/fmt'
import { seriesVar } from '../../lib/palette'
import type { SeriesSlot } from '../../lib/palette'
import { assetClassColor } from '../analytics/dashboard/facts'
import type { Fact } from '../analytics/dashboard/facts'
import { Amount } from '../ui/Amount'
import { Card } from '../ui/Card'
import { EmptyState } from '../ui/EmptyState'
import { Skeleton } from '../ui/Skeleton'

type Props = {
  facts: Fact[]
  loading?: boolean
}

type HoldingRow = {
  key: string
  name: string
  caption: string
  value: number
}

type CapGroup = {
  key: string
  filterValue: string
  label: string
  total: number
  stocks: number
  funds: number
  holdings: HoldingRow[]
}

type ClassGroup = {
  key: string
  total: number
  percent: number
  color: string
  holdings: HoldingRow[]
  caps: CapGroup[]
}

const CAP_ORDER = [
  { raw: 'Large Cap', label: 'Large Cap', slot: 1 as SeriesSlot },
  { raw: 'Mid Cap', label: 'Mid Cap', slot: 2 as SeriesSlot },
  { raw: 'Small Cap', label: 'Small Cap', slot: 3 as SeriesSlot },
  { raw: 'Multi-cap', label: 'Multi-cap / other equity', slot: 4 as SeriesSlot },
  { raw: '—', label: 'Not classified', slot: 'other' as SeriesSlot },
]

const capColor = (raw: string) => seriesVar(CAP_ORDER.find((c) => c.raw === raw)?.slot ?? 'other')

function aggregateHoldings(rows: Fact[]): HoldingRow[] {
  const map = new Map<string, HoldingRow>()
  for (const r of rows) {
    const key = `${r.holding}|${r.type}`
    const caption = r.classification && r.classification !== '—' && r.classification !== r.asset_class
      ? `${r.type} · ${r.classification}`
      : r.type
    const cur = map.get(key)
    if (cur) cur.value += r.value
    else map.set(key, { key, name: r.holding, caption, value: r.value })
  }
  return [...map.values()].sort((a, b) => b.value - a.value)
}

function isStockLike(r: Fact): boolean {
  return r.instrument_type === 'equity' || r.instrument_type === 'etf' || r.type === 'Stock' || r.type === 'ETF'
}

/**
 * Full-portfolio breakdown by asset class with Equity market-cap sub-rows (Large / Mid /
 * Small / Multi-cap / Not classified) and expandable holdings for every class.
 */
export function AssetBreakdownCard({ facts, loading }: Props) {
  const [openClass, setOpenClass] = useState<string | null>(null)
  const [openCap, setOpenCap] = useState<string | null>(null)

  const { total, groups } = useMemo(() => {
    const byClass = new Map<string, Fact[]>()
    let grandTotal = 0
    for (const r of facts) {
      if (r.value <= 0) continue
      const cls = r.asset_class || 'Other'
      grandTotal += r.value
      const list = byClass.get(cls) ?? []
      list.push(r)
      byClass.set(cls, list)
    }

    const built: ClassGroup[] = [...byClass.entries()].map(([cls, rows]) => {
      const classTotal = rows.reduce((s, r) => s + r.value, 0)
      const holdings = aggregateHoldings(rows)

      let caps: CapGroup[] = []
      if (cls === 'Equity') {
        const byCap = new Map<string, Fact[]>()
        for (const r of rows) {
          const rawCap = r.market_cap || '—'
          const list = byCap.get(rawCap) ?? []
          list.push(r)
          byCap.set(rawCap, list)
        }
        caps = CAP_ORDER
          .filter((c) => byCap.has(c.raw))
          .map((c) => {
            const capRows = byCap.get(c.raw)!
            let stocks = 0, funds = 0
            for (const r of capRows) {
              if (isStockLike(r)) stocks += r.value
              else funds += r.value
            }
            return {
              key: c.raw,
              filterValue: c.raw,
              label: c.label,
              total: stocks + funds,
              stocks,
              funds,
              holdings: aggregateHoldings(capRows),
            }
          })
      }

      return {
        key: cls,
        total: classTotal,
        percent: grandTotal > 0 ? (classTotal / grandTotal) * 100 : 0,
        color: assetClassColor(cls),
        holdings,
        caps,
      }
    })

    built.sort((a, b) => b.total - a.total)
    return { total: grandTotal, groups: built }
  }, [facts])

  if (loading) {
    return (
      <Card title="Asset breakdown" subtitle="All asset classes & equity cap">
        <Skeleton variant="card" />
      </Card>
    )
  }

  if (groups.length === 0) {
    return (
      <Card title="Asset breakdown" subtitle="All asset classes & equity cap">
        <EmptyState icon={<BarChart3 />} title="No breakdown yet" description="Add holdings or bank accounts to see every asset class here." />
      </Card>
    )
  }

  const toggleClass = (key: string) => {
    setOpenClass((prev) => (prev === key ? null : key))
    setOpenCap(null)
  }

  return (
    <Card
      title="Asset breakdown"
      subtitle={<>Total <Amount value={total} format="compact" /> · all classes &amp; equity cap</>}
    >
      <div
        className="flex h-3 gap-0.5 overflow-hidden rounded-full" /* ui-check-ignore: 2px surface gap between segments */
        role="img"
        aria-label={groups.map((g) => `${g.key} ${g.percent.toFixed(1)}%`).join(', ')}
      >
        {groups.map((g) => (
          <div
            key={g.key}
            title={`${g.key}: ${g.percent.toFixed(1)}%`}
            style={{ width: `${g.percent}%`, background: g.color }}
          />
        ))}
      </div>

      <ul className="m-0 mt-4 grid list-none gap-1 p-0">
        {groups.map((g) => {
          const isOpen = openClass === g.key
          const isEquity = g.key === 'Equity' && g.caps.length > 0
          return (
            <li key={g.key}>
              <button
                type="button"
                onClick={() => toggleClass(g.key)}
                aria-expanded={isOpen}
                className="flex min-h-11 w-full items-center gap-2 rounded-[var(--radius-md)] px-2 text-left hover:bg-surface-2"
              >
                <ChevronRight className={cn('h-4 w-4 shrink-0 text-ink-muted transition-transform', isOpen && 'rotate-90')} aria-hidden />
                <span className="h-2.5 w-2.5 shrink-0 rounded-sm" style={{ background: g.color }} aria-hidden />
                <span className="min-w-0 flex-1">
                  <span className="block text-sm font-medium text-ink">{g.key}</span>
                  <span className="block text-xs text-ink-muted">
                    {isEquity
                      ? `${fmtCount(g.caps.length)} cap bucket${g.caps.length === 1 ? '' : 's'} · ${fmtCount(g.holdings.length)} holding${g.holdings.length === 1 ? '' : 's'}`
                      : `${fmtCount(g.holdings.length)} holding${g.holdings.length === 1 ? '' : 's'}`}
                  </span>
                </span>
                <span className="text-right">
                  <Amount value={g.total} format="compact" className="block text-sm font-semibold text-ink" />
                  <span className="block text-xs tabular-nums text-ink-muted">{g.percent.toFixed(1)}%</span>
                </span>
              </button>

              {isOpen && (
                <div className="mb-2 ml-4 border-l border-line py-1 pl-3 sm:ml-6">
                  {isEquity ? (
                    <ul className="m-0 grid list-none gap-1 p-0">
                      {g.caps.map((cap) => {
                        const capOpen = openCap === cap.key
                        const pctOfEquity = g.total > 0 ? (cap.total / g.total) * 100 : 0
                        const pctOfTotal = total > 0 ? (cap.total / total) * 100 : 0
                        return (
                          <li key={cap.key}>
                            <button
                              type="button"
                              onClick={() => setOpenCap(capOpen ? null : cap.key)}
                              aria-expanded={capOpen}
                              className="flex min-h-10 w-full items-center gap-2 rounded-[var(--radius-sm)] px-2 text-left hover:bg-surface-2"
                            >
                              <ChevronRight className={cn('h-3.5 w-3.5 shrink-0 text-ink-muted transition-transform', capOpen && 'rotate-90')} aria-hidden />
                              <span className="h-2 w-2 shrink-0 rounded-sm" style={{ background: capColor(cap.key) }} aria-hidden />
                              <span className="min-w-0 flex-1">
                                <span className="block text-sm text-ink">{cap.label}</span>
                                <span className="block text-xs text-ink-muted">
                                  {cap.stocks > 0 && <>Stocks <Amount value={cap.stocks} format="compact" /></>}
                                  {cap.stocks > 0 && cap.funds > 0 && ' · '}
                                  {cap.funds > 0 && <>Funds <Amount value={cap.funds} format="compact" /></>}
                                </span>
                              </span>
                              <span className="text-right">
                                <Amount value={cap.total} format="compact" className="block text-sm font-medium text-ink" />
                                <span className="block text-xs tabular-nums text-ink-muted">
                                  {pctOfEquity.toFixed(1)}% eq · {pctOfTotal.toFixed(1)}%
                                </span>
                              </span>
                            </button>

                            {capOpen && (
                              <div className="mb-1 ml-6 border-l border-line py-1 pl-3">
                                <ul className="m-0 grid list-none gap-1 p-0">
                                  {cap.holdings.map((h) => (
                                    <li key={h.key} className="flex items-baseline justify-between gap-3 text-sm">
                                      <span className="min-w-0 truncate text-ink-2">
                                        {h.name} <span className="text-xs text-ink-muted">{h.caption}</span>
                                      </span>
                                      <Amount value={h.value} format="compact" className="shrink-0 text-ink-muted" />
                                    </li>
                                  ))}
                                </ul>
                                {cap.filterValue !== '—' && (
                                  <a
                                    href={analyticsLink({ asset_class: ['Equity'], market_cap: [cap.filterValue] })}
                                    className="mt-2 inline-flex items-center gap-1 text-xs font-medium text-accent hover:underline underline-offset-4"
                                  >
                                    Open {cap.label} in Analytics <ArrowUpRight className="h-3.5 w-3.5" aria-hidden />
                                  </a>
                                )}
                              </div>
                            )}
                          </li>
                        )
                      })}
                    </ul>
                  ) : (
                    <ul className="m-0 grid list-none gap-1 p-0">
                      {g.holdings.map((h) => (
                        <li key={h.key} className="flex items-baseline justify-between gap-3 px-2 py-1 text-sm">
                          <span className="min-w-0 truncate text-ink-2">
                            {h.name} <span className="text-xs text-ink-muted">{h.caption}</span>
                          </span>
                          <Amount value={h.value} format="compact" className="shrink-0 text-ink-muted" />
                        </li>
                      ))}
                    </ul>
                  )}

                  <a
                    href={analyticsLink({ asset_class: [g.key] })}
                    className="mt-2 inline-flex items-center gap-1 px-2 text-xs font-medium text-accent hover:underline underline-offset-4"
                  >
                    Open {g.key} in Analytics <ArrowUpRight className="h-3.5 w-3.5" aria-hidden />
                  </a>
                </div>
              )}
            </li>
          )
        })}
      </ul>

      <p className="mt-3 text-xs text-ink-muted">
        Equity cap uses SEBI bands (top 100 large, 101–250 mid, rest small) and fund categories.
        Includes positive bank &amp; savings balances; liabilities are excluded.
      </p>
    </Card>
  )
}
