import { useMemo, useState } from 'react'
import { Cell, Pie, PieChart, ResponsiveContainer, Tooltip } from 'recharts'
import { useMaskedFmt } from '../common/Money'
import { analyticsLink } from '../../lib/deepLinks'
import { assetTypeColor } from '../../lib/palette'
import { assetClassColor } from '../analytics/dashboard/facts'
import type { Fact } from '../analytics/dashboard/facts'
import { ChartCard, ChartLegend } from '../charts/ChartCard'
import { ChartTooltip, useChartTheme } from '../charts/chartTheme'
import { SectionLink } from '../ui/SectionHeader'
import { Tabs } from '../ui/Tabs'

type Mode = 'class' | 'type' | 'category'

type Props = {
  facts: Fact[]
  loading?: boolean
}

const TAB_STORAGE_KEY = 'hw_home_allocation_tab'

function loadMode(): Mode {
  try {
    const raw = localStorage.getItem(TAB_STORAGE_KEY)
    if (raw === 'class' || raw === 'type' || raw === 'category') return raw
  } catch { /* default below */ }
  return 'class'
}

function saveMode(m: Mode) {
  try { localStorage.setItem(TAB_STORAGE_KEY, m) } catch { /* not persisted */ }
}

const SUBTITLES: Record<Mode, string> = {
  class: 'By asset class · includes bank balances',
  type: 'By investment type · includes bank balances',
  category: 'By category · includes bank balances',
}

/**
 * Allocation donut with three ways to slice the portfolio (including positive bank balances):
 * Asset class (default), Investment type, and user Category. Every legend row drills through
 * to Analytics with that dimension pre-filtered.
 */
export function AllocationCard({ facts, loading }: Props) {
  const fmt = useMaskedFmt()
  const ct = useChartTheme()
  const [mode, setMode] = useState<Mode>(loadMode)

  const selectMode = (next: Mode) => {
    setMode(next)
    saveMode(next)
  }

  const data = useMemo(() => {
    const map = new Map<string, { label: string; value: number; color: string; href: string; hrefLabel: string }>()
    for (const f of facts) {
      if (f.value <= 0) continue
      if (mode === 'class') {
        const key = f.asset_class || 'Other'
        const cur = map.get(key) ?? {
          label: key,
          value: 0,
          color: assetClassColor(key),
          href: analyticsLink({ asset_class: [key] }),
          hrefLabel: `View ${key} in Analytics`,
        }
        cur.value += f.value
        map.set(key, cur)
      } else if (mode === 'type') {
        const key = f.type || 'Other'
        const rawType = f.instrument_type === 'account_cash' ? 'cash' : (f.instrument_type ?? '')
        const cur = map.get(key) ?? {
          label: key,
          value: 0,
          color: assetTypeColor(rawType),
          href: analyticsLink({ type: [key] }),
          hrefLabel: `View ${key} in Analytics`,
        }
        cur.value += f.value
        map.set(key, cur)
      } else {
        const key = f.category || 'Uncategorised'
        const color = f.category_color || (key === 'Savings & Cash' ? assetTypeColor('cash') : 'var(--series-other)')
        const cur = map.get(key) ?? {
          label: key,
          value: 0,
          color,
          href: analyticsLink({ category: [key] }),
          hrefLabel: `View ${key} in Analytics`,
        }
        cur.value += f.value
        map.set(key, cur)
      }
    }
    const total = [...map.values()].reduce((s, d) => s + d.value, 0)
    return [...map.entries()]
      .map(([key, d]) => ({
        key,
        ...d,
        percent: total > 0 ? (d.value / total) * 100 : 0,
      }))
      .sort((a, b) => b.value - a.value)
  }, [facts, mode])

  return (
    <ChartCard
      title="Allocation"
      subtitle={SUBTITLES[mode]}
      loading={loading}
      action={(
        <div className="flex flex-wrap items-center gap-2">
          <Tabs
            size="sm"
            label="Allocation grouping"
            active={mode}
            onChange={selectMode}
            tabs={[
              { key: 'class', label: 'Asset class' },
              { key: 'type', label: 'Type' },
              { key: 'category', label: 'Category' },
            ]}
          />
          <SectionLink href="#/analytics" />
        </div>
      )}
      empty={data.length === 0 ? { title: 'No allocation yet', description: 'Add holdings or bank accounts to see your mix.' } : null}
    >
      <div className="flex min-w-0 flex-col items-center gap-4 sm:flex-row sm:items-start">
        <div className="h-40 w-40 shrink-0" role="img" aria-label={`Allocation: ${data.map((d) => `${d.label} ${d.percent.toFixed(0)}%`).join(', ')}`}>
          <ResponsiveContainer width="100%" height="100%" minWidth={0}>
            <PieChart>
              <Pie data={data} dataKey="value" nameKey="label" innerRadius={52} outerRadius={78} paddingAngle={1} stroke={ct.surface} strokeWidth={2} isAnimationActive={false}>
                {data.map((d) => <Cell key={d.key} fill={d.color} />)}
              </Pie>
              <Tooltip content={(p) => <ChartTooltip {...p} fmt={fmt} />} />
            </PieChart>
          </ResponsiveContainer>
        </div>
        <div className="w-full min-w-0 flex-1 [&>ul]:mt-0">
          <ChartLegend items={data} />
        </div>
      </div>
    </ChartCard>
  )
}
