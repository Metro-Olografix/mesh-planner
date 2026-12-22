/** Pixel value of areas without signal. The rest, 0 to 254, are palette indexes. */
const NO_DATA = 255
const MAX_INDEX = 254

// Scale of node coverage rasters: must match COVERAGE_*_DBM in backend/app/services/pathfinder.py
const COVERAGE_MIN_DBM = -150
const COVERAGE_MAX_DBM = -57

/** Width of the colour scale, starting at the sensitivity of the hardware. */
const DISPLAY_RANGE_DB = 50

type Color = number[] | null
type Palette = number[][]

/** Colours for a raster whose own scale is the one to display. */
export function paletteColor(palette: Palette): (values: number[]) => Color {
  return ([value]) => (value === NO_DATA ? null : palette[value] ?? null)
}

/**
 * Colours for a node's coverage raster, which reaches below what its hardware can
 * receive: show only what a device with this sensitivity would hear.
 */
export function coverageColor(palette: Palette, sensitivityDbm: number): (values: number[]) => Color {
  return ([value]) => {
    if (value === NO_DATA) return null
    const dbm = COVERAGE_MIN_DBM + (value / MAX_INDEX) * (COVERAGE_MAX_DBM - COVERAGE_MIN_DBM)
    if (!(dbm >= sensitivityDbm)) return null
    const index = Math.round(((dbm - sensitivityDbm) / DISPLAY_RANGE_DB) * MAX_INDEX)
    return palette[Math.min(index, MAX_INDEX)] ?? null
  }
}
