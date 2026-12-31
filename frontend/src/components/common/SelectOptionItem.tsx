export function SelectOptionItem({ label, id, household_id }: { label: string; id: number | null; household_id: number }) {
  return (
    <div data-value={id || 0} data-label={label} data-household-id={household_id || 0}>
      {label}
    </div>
  )
}
