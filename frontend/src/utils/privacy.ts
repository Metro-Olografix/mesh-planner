import { ref } from 'vue'

const STORAGE_KEY = 'meshplanner_privacy_offsets'
const MAX_OFFSET = 0.005   // degrees, ~500 m

type Offset = [lat: number, lon: number]

const offsets = new Map<string, Offset>()

/** Changes when another tab's offsets replaced some in use here: redraw what depends on them. */
export const offsetsRevision = ref(0)

function isOffset(value: unknown): value is Offset {
  return Array.isArray(value) && value.length === 2 &&
    value.every(v => typeof v === 'number' && Math.abs(v) <= MAX_OFFSET)
}

/**
 * Merge the stored offsets into memory. Stored ones win, so that all tabs agree.
 * Missing or corrupt data is ignored.
 */
function loadOffsets(): Set<string> {
  const stored = new Set<string>()
  let replaced = false
  try {
    const entries: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? '[]')
    if (!Array.isArray(entries)) return stored
    for (const entry of entries) {
      if (!Array.isArray(entry)) continue
      const [id, offset] = entry
      if (typeof id !== 'string' || !isOffset(offset)) continue
      const known = offsets.get(id)
      if (known && (known[0] !== offset[0] || known[1] !== offset[1])) replaced = true
      offsets.set(id, offset)
      stored.add(id)
    }
  } catch {}
  if (replaced) offsetsRevision.value++
  return stored
}

function saveOffsets() {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify([...offsets]))
  } catch {
    // storage unavailable: offsets stay stable until the page is reloaded
  }
}

window.addEventListener('storage', (e) => {
  if (e.key !== STORAGE_KEY && e.key !== null) return
  // Read the current value: e.newValue may already be outdated
  const stored = loadOffsets()
  // Two tabs writing at once can lose entries: put back the ones only known here
  if ([...offsets.keys()].some(id => !stored.has(id))) saveOffsets()
})

function randomOffset(): Offset {
  const [a, b] = crypto.getRandomValues(new Uint32Array(2))
  const scale = (n: number) => (n / 0xffffffff) * 2 * MAX_OFFSET - MAX_OFFSET
  return [scale(a), scale(b)]
}

/**
 * Apply a random offset to coordinates (~500 m).
 * Each id gets one offset, kept in localStorage: markers don't jump around, and
 * averaging the positions seen over several reloads doesn't reveal the real one.
 */
export function fuzzCoords(lat: number, lon: number, id: string): { lat: number; lon: number } {
  // On a miss, re-read storage first: another tab may have added offsets
  if (!offsets.has(id)) loadOffsets()
  let offset = offsets.get(id)
  if (!offset) {
    offset = randomOffset()
    offsets.set(id, offset)
    saveOffsets()
  }
  return { lat: lat + offset[0], lon: lon + offset[1] }
}

/** Format a coordinate value — masked when privacy mode is on. */
export function formatCoord(value: number, privacyOn: boolean): string {
  return privacyOn ? '*****' : value.toFixed(5)
}
