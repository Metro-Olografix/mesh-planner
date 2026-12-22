<template>
  <div class="try-layout">
    <!-- Top bar -->
    <nav class="try-nav">
      <a href="/" class="try-nav-back">
        ← {{ $t('try.back_to_planner') }}
      </a>
      <span class="try-nav-title">
        <span aria-hidden="true">📡</span> {{ $t('try.page_title') }}
      </span>
      <button class="try-nav-lang" @click="toggleLanguage">{{ locale.toUpperCase() }}</button>
    </nav>

    <!-- Body: map + wizard -->
    <div class="try-body">
      <!-- Map -->
      <div id="try-map" ref="mapEl" class="try-map"></div>

      <!-- Loading badge for coverage -->
      <div v-if="loadingCoverage" class="coverage-loading-badge">
        <span class="spinner-border spinner-border-sm me-1" role="status"></span>
        {{ $t('map.loading_coverage') }}
      </div>

      <!-- Click-to-place hint (step 1) -->
      <div v-if="showClickHint && pickedLat === undefined" class="map-click-hint">
        {{ $t('try.location.instruction') }}
      </div>

      <!-- Wizard panel -->
      <div class="wizard-panel">
        <TryWizard
          :picked-lat="pickedLat"
          :picked-lon="pickedLon"
          :max-radius-km="MAX_RADIUS_KM"
          :initial-hardware-id="initialForm.hardware_id"
          :initial-height-m="initialForm.height_m"
          :initial-environment="initialForm.environment"
          :initial-lora-preset="initialForm.lora_preset"
          :auto-run="autoRun"
          :shareable-url="shareableUrl"
          @coverage-ready="onCoverageReady"
          @coverage-cleared="clearCoverage"
          @params-ready="onParamsReady"
          @reset="onReset"
        />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute } from 'vue-router'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'
import GeoRasterLayer from 'georaster-layer-for-leaflet'
import parseGeoraster from 'georaster'
import { setLanguage } from '../i18n'
import TryWizard from '../components/try/TryWizard.vue'
import { paletteColor } from '../utils/raster'

const { locale } = useI18n()
const route = useRoute()

const MAX_RADIUS_KM = 3 // matches backend default

// ── Map state ────────────────────────────────────────────────────────────────
const mapEl = ref<HTMLElement>()
let map: L.Map
let pickedMarker: L.Marker | null = null
let rasterLayer: any = null

const pickedLat = ref<number | undefined>()
const pickedLon = ref<number | undefined>()
const loadingCoverage = ref(false)
const showClickHint = ref(true)

// ── Pre-fill from URL query params ───────────────────────────────────────────
interface InitialForm {
  hardware_id?: string
  height_m?: number
  environment?: string
  lora_preset?: string
}
const initialForm = ref<InitialForm>({})
const autoRun = ref(false)

/** Runs before the wizard is created, since it copies these values only once. */
function readQuery() {
  const param = (key: string) => {
    const value = route.query[key]
    return typeof value === 'string' ? value : ''
  }
  const lat = parseFloat(param('lat'))
  const lon = parseFloat(param('lon'))
  const h = parseFloat(param('h'))
  const env = param('env')
  const preset = param('preset')

  if (lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180) {
    pickedLat.value = lat
    pickedLon.value = lon
    showClickHint.value = false
  }
  const form: InitialForm = {}
  if (param('hw')) form.hardware_id = param('hw')
  if (h >= 1 && h <= 30) form.height_m = h
  if (['auto', 'urban', 'suburban', 'rural', 'open'].includes(env)) form.environment = env
  if (['SHORT_FAST', 'SHORT_SLOW', 'MEDIUM_FAST', 'MEDIUM_SLOW', 'LONG_FAST', 'LONG_SLOW', 'VERY_LONG_SLOW'].includes(preset)) {
    form.lora_preset = preset
  }
  initialForm.value = form

  // Run at once if the link is complete
  autoRun.value = pickedLat.value !== undefined && Object.keys(form).length === 4
}
readQuery()

// ── Shareable URL ────────────────────────────────────────────────────────────
const lastParams = ref<Record<string, string>>({})

const shareableUrl = computed(() => {
  if (pickedLat.value === undefined || pickedLon.value === undefined || !lastParams.value.hw) return ''
  const q = new URLSearchParams({
    lat: pickedLat.value.toFixed(6),
    lon: pickedLon.value.toFixed(6),
    ...lastParams.value,
  })
  return `${window.location.origin}/try?${q.toString()}`
})

function onParamsReady(params: {
  hardware_id: string
  height_m: number
  environment: string
  lora_preset: string
}) {
  lastParams.value = {
    hw: params.hardware_id,
    h: String(params.height_m),
    env: params.environment,
    preset: params.lora_preset,
  }
  // Update browser URL without a navigation so the link is shareable
  if (pickedLat.value !== undefined && pickedLon.value !== undefined) {
    const q = new URLSearchParams({
      lat: pickedLat.value.toFixed(6),
      lon: pickedLon.value.toFixed(6),
      ...lastParams.value,
    })
    history.replaceState(null, '', `/try?${q.toString()}`)
  }
}

// ── Language ──────────────────────────────────────────────────────────────────
function toggleLanguage() {
  const next = locale.value === 'en' ? 'it' : 'en'
  setLanguage(next)
}

// ── Marker icon ───────────────────────────────────────────────────────────────
const pickedIcon = L.divIcon({
  html: `<div style="
    width:22px;height:22px;border-radius:50% 50% 50% 0;
    background:#0d6efd;border:3px solid white;
    transform:rotate(-45deg);box-shadow:0 2px 8px rgba(0,0,0,.4)">
  </div>`,
  iconSize: [22, 22],
  iconAnchor: [11, 22],
  className: '',
})

// ── Map lifecycle ─────────────────────────────────────────────────────────────
onMounted(() => {
  map = L.map(mapEl.value!, { zoom: 9, zoomControl: false })
  map.setView([42.35, 14.1], 9)

  L.control.zoom({ position: 'bottomright' }).addTo(map)

  const osm = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '© OpenStreetMap contributors',
  })
  const topo = L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png', {
    attribution: 'Map data: © OpenStreetMap, SRTM | OpenTopoMap',
  })
  const satellite = L.tileLayer(
    'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
    { attribution: 'Tiles © Esri' },
  )

  osm.addTo(map)
  L.control.layers({ OSM: osm, Topo: topo, Satellite: satellite }, {}, { position: 'bottomright' }).addTo(map)

  map.on('click', (e) => {
    pickedLat.value = e.latlng.lat
    pickedLon.value = e.latlng.lng
    showClickHint.value = false
    placeMarker(e.latlng.lat, e.latlng.lng)
    // Clear stale shared URL when user picks a new location manually
    lastParams.value = {}
    history.replaceState(null, '', '/try')
  })

  if (pickedLat.value !== undefined && pickedLon.value !== undefined) {
    placeMarker(pickedLat.value, pickedLon.value)
    map.setView([pickedLat.value, pickedLon.value], 12)
  }
})

onUnmounted(() => {
  rasterId++
  map?.remove()
})

// ── Marker management ─────────────────────────────────────────────────────────
function placeMarker(lat: number, lon: number) {
  if (pickedMarker) {
    pickedMarker.setLatLng([lat, lon])
  } else {
    pickedMarker = L.marker([lat, lon], { icon: pickedIcon }).addTo(map)
  }
}

// ── Coverage rendering ────────────────────────────────────────────────────────
let rasterId = 0   // identifies the latest raster, to discard one still being parsed

async function onCoverageReady(buf: ArrayBuffer) {
  clearCoverage()
  const id = rasterId
  loadingCoverage.value = true
  try {
    const gr = await parseGeoraster(buf)
    if (id !== rasterId) return
    // No caching: the library shares its tile cache between all layers, whatever their raster
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    rasterLayer = new GeoRasterLayer({
      georaster: gr,
      opacity: 0.7,
      noDataValue: 255,
      resolution: 256,
      caching: false,
      pixelValuesToColorFn: paletteColor(gr.palette),
    } as any)
    rasterLayer.addTo(map)
    // Derive zoom target from the simulation point + radius rather than the
    // GeoTIFF extent, which can span full terrain tiles and cause a zoom-out.
    const latDelta = MAX_RADIUS_KM / 111
    const lngDelta = MAX_RADIUS_KM / (111 * Math.cos((pickedLat.value ?? 0) * Math.PI / 180))
    const bounds = L.latLngBounds(
      [pickedLat.value! - latDelta, pickedLon.value! - lngDelta],
      [pickedLat.value! + latDelta, pickedLon.value! + lngDelta],
    )
    // Offset padding to account for the wizard panel overlay so that
    // flyToBounds targets only the visible map area:
    //   mobile  → bottom sheet covers ~55 vh → add bottom padding
    //   desktop → left sidebar 360 px + 12 px margin → add left padding
    const isMobile = window.innerWidth < 768
    const pad = 8
    const panelOffset = isMobile
      ? Math.round(window.innerHeight * 0.55)
      : 372 // 360 px panel + 12 px margin
    map.flyToBounds(bounds, {
      paddingTopLeft: [isMobile ? pad : panelOffset, pad],
      paddingBottomRight: [pad, isMobile ? panelOffset : pad],
      duration: 1.2,
    })
  } catch {
    // parse failure — coverage just won't appear, not fatal
  } finally {
    if (id === rasterId) loadingCoverage.value = false
  }
}

function clearCoverage() {
  rasterId++
  loadingCoverage.value = false
  if (rasterLayer) {
    map.removeLayer(rasterLayer)
    rasterLayer = null
  }
}

// ── Reset ─────────────────────────────────────────────────────────────────────
function onReset() {
  clearCoverage()
  if (pickedMarker) {
    map.removeLayer(pickedMarker)
    pickedMarker = null
  }
  pickedLat.value = undefined
  pickedLon.value = undefined
  showClickHint.value = true
  lastParams.value = {}
  autoRun.value = false
  history.replaceState(null, '', '/try')
}
</script>

<style scoped>
.try-layout {
  display: flex;
  flex-direction: column;
  height: 100vh;
  overflow: hidden;
}

/* ── Navbar ──────────────────────────────────────────────────────────────── */
.try-nav {
  display: flex;
  align-items: center;
  gap: 12px;
  height: 48px;
  padding: 0 16px;
  background: #212529;
  color: #fff;
  flex-shrink: 0;
}
.try-nav-back {
  color: rgba(255,255,255,.7);
  text-decoration: none;
  font-size: .8rem;
  white-space: nowrap;
  transition: color .15s;
}
.try-nav-back:hover { color: #fff; }
.try-nav-title {
  flex: 1;
  font-weight: 600;
  font-size: .9rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: center;
}
.try-nav-lang {
  background: transparent;
  border: 1px solid rgba(255,255,255,.3);
  color: rgba(255,255,255,.75);
  border-radius: 5px;
  font-size: .75rem;
  padding: 2px 8px;
  cursor: pointer;
  white-space: nowrap;
}
.try-nav-lang:hover { border-color: rgba(255,255,255,.6); color: #fff; }

/* ── Body ────────────────────────────────────────────────────────────────── */
.try-body {
  flex: 1;
  position: relative;
  overflow: hidden;
}

/* ── Map ─────────────────────────────────────────────────────────────────── */
.try-map {
  position: absolute;
  inset: 0;
  z-index: 0;
}

/* ── Overlays ────────────────────────────────────────────────────────────── */
.coverage-loading-badge {
  position: absolute;
  top: 12px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 500;
  background: rgba(255,255,255,.92);
  border: 1px solid #dee2e6;
  border-radius: 20px;
  padding: 5px 14px;
  font-size: .8rem;
  font-weight: 500;
  box-shadow: 0 2px 8px rgba(0,0,0,.12);
  display: flex;
  align-items: center;
  gap: 6px;
  pointer-events: none;
}

.map-click-hint {
  position: absolute;
  top: 12px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 500;
  background: rgba(13,110,253,.9);
  color: #fff;
  border-radius: 20px;
  padding: 6px 16px;
  font-size: .82rem;
  font-weight: 500;
  box-shadow: 0 2px 8px rgba(0,0,0,.2);
  pointer-events: none;
  white-space: nowrap;
}

/* ── Wizard panel ────────────────────────────────────────────────────────── */
.wizard-panel {
  position: absolute;
  z-index: 400;
  display: flex;
  flex-direction: column;
}

/* Desktop: left sidebar-style panel */
@media (min-width: 768px) {
  .wizard-panel {
    top: 12px;
    left: 12px;
    bottom: 12px;
    width: 360px;
  }
}

/* Mobile: bottom sheet */
@media (max-width: 767.98px) {
  .wizard-panel {
    left: 0;
    right: 0;
    bottom: 0;
    max-height: 55vh;
    border-bottom-left-radius: 0;
    border-bottom-right-radius: 0;
    border-top-left-radius: 12px;
    border-top-right-radius: 12px;
    box-shadow: 0 -4px 24px rgba(0,0,0,.15);
  }
}
</style>
