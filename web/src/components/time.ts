/** `datetime-local` helpers (local wall time <-> epoch seconds). */
const pad = (n: number) => String(n).padStart(2, '0')

export function toLocalInput(epoch: number): string {
  const d = new Date(epoch * 1000)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** NaN when the field is empty or invalid. */
export function fromLocalInput(v: string): number {
  return v ? new Date(v).getTime() / 1000 : NaN
}

export const HOUR = 3600
export const DURATIONS: { label: string; seconds: number }[] = [
  { label: '1 hour', seconds: HOUR },
  { label: '8 hours', seconds: 8 * HOUR },
  { label: '1 day', seconds: 24 * HOUR },
]
