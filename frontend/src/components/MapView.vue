<template>
  <div style="position:relative;height:100%;width:100%">
    <div id="map" ref="mapEl"></div>
    <div v-if="isLoadingCoverage" class="coverage-loading-badge">
      <span class="spinner-border spinner-border-sm me-1" role="status"></span>
      {{ $t('map.loading_coverage') }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, watch, ref, computed } from 'vue'
import { useI18n } from 'vue-i18n'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'
import GeoRasterLayer from 'georaster-layer-for-leaflet'
import parseGeoraster from 'georaster'
import type { HopInfo, MeshNode, PathResult } from '../types'
import { getAccessToken } from '../auth'
import { useAuthStore } from '../stores/auth'
import { useUIStore } from '../stores/ui'
import { formatCoord, fuzzCoords, offsetsRevision } from '../utils/privacy'
import { coverageColor } from '../utils/raster'

// We use custom divIcons for all markers so no default icon fix is needed

const props = defineProps<{
  nodes: MeshNode[]
  pathResult: PathResult | null
  visibleCoverage: Set<string>   // node ids whose coverage overlay is shown
  pathPickMode: boolean
  ghostPosition?: { lat: number; lon: number } | null
}>()

const emit = defineEmits<{
  nodeClick: [id: string]
  mapClick: [lat: number, lon: number]
  loginRequest: []
}>()

const authStore = useAuthStore()
const uiStore = useUIStore()
const { t } = useI18n()
const mapEl = ref<HTMLElement>()
let map: L.Map
let markersLayer: L.LayerGroup
let pathLayer: L.LayerGroup
const rasters = new Map<string, any>()          // id → parsed raster, at its real position
const rasterLayers = new Map<string, any>()     // id → active Leaflet layer on map
const loadingIds = ref(new Set<string>())        // ids currently being fetched
const isLoadingCoverage = computed(() => loadingIds.value.size > 0)
const loads = new Map<string, { version: string | null }>()   // id → load done or in flight
let hasAutoFit = false
let fittedView: { center: L.LatLng; zoom: number } | null = null   // last view set by fitNodes

// ── Icons ───────────────────────────────────────────────────────────────────

function makeIcon(color: string) {
  return L.divIcon({
    html: `<div style="
      width:20px;height:20px;border-radius:50% 50% 50% 0;
      background:${color};border:2px solid white;
      transform:rotate(-45deg);box-shadow:0 2px 6px rgba(0,0,0,.4)">
    </div>`,
    iconSize: [20, 20],
    iconAnchor: [10, 20],
    className: '',
  })
}

const deployedIcon = makeIcon('#198754')   // green
const plannedIcon  = makeIcon('#fd7e14')   // orange
const draftIcon    = makeIcon('#6c757d')   // muted gray — creator-only draft
const ghostIcon    = makeIcon('#9e9e9e')   // gray — pending/unsaved position

// ── Lifecycle ───────────────────────────────────────────────────────────────

onMounted(() => {
  map = L.map(mapEl.value!, { zoom: 10, zoomControl: false })
  map.setView([42.35, 14.1], 10)   // Pescara, Abruzzo

  L.control.zoom({ position: 'bottomleft' }).addTo(map)

  const osm = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '© OpenStreetMap contributors',
  })
  const topo = L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png', {
    attribution: 'Map data: © OpenStreetMap, SRTM | OpenTopoMap',
  })
  const satellite = L.tileLayer(
    'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
    { attribution: 'Tiles © Esri' }
  )

  osm.addTo(map)
  L.control.layers({ OSM: osm, Topo: topo, Satellite: satellite }, {}, { position: 'bottomleft' }).addTo(map)

  markersLayer = L.layerGroup().addTo(map)
  pathLayer = L.layerGroup().addTo(map)

  map.on('click', (e) => {
    emit('mapClick', e.latlng.lat, e.latlng.lng)
  })

  renderMarkers()
})

// ── Watchers ─────────────────────────────────────────────────────────────────

watch(() => props.nodes, (nodes) => {
  renderMarkers()
  // Auto-fit when nodes first load (map was at default center before)
  if (nodes.length > 0 && !hasAutoFit) {
    hasAutoFit = true
    fitNodes()
  }
}, { deep: true })
watch(() => props.pathResult, renderPath, { deep: true })
// Watch a serialized snapshot so Vue correctly detects Set mutations
watch(
  () => [...props.visibleCoverage].sort().map(id => `${id}:${isComputed(id)}:${rasterVersion(id)}`).join(','),
  () => syncCoverage(),
)
watch(() => [uiStore.privacyMode, uiStore.privacyLocked, offsetsRevision.value], () => {
  renderMarkers()
  renderPath()
  for (const id of rasters.keys()) drawRaster(id)
  updateGhostCoords()
})
watch(() => uiStore.privacyMode, (on) => { if (on) hideRealCenter() })

// ── Privacy ──────────────────────────────────────────────────────────────────

/** Position to draw on the map: fuzzed in privacy mode. */
function displayPos(lat: number, lon: number, id: string): L.LatLngTuple {
  if (!uiStore.privacyMode) return [lat, lon]
  const pos = fuzzCoords(lat, lon, id)
  return [pos.lat, pos.lon]
}

function nodePos(node: MeshNode): L.LatLngTuple {
  // Guests get no created_by, and coordinates already fuzzed by the server
  if (node.created_by === undefined) return [node.lat, node.lon]
  return displayPos(node.lat, node.lon, node.id)
}

function hopPos(hop: HopInfo) {
  // A hop must share its node's offset, or the two markers would give two samples of one position
  const id = hop.node_id ?? props.nodes.find(n => n.lat === hop.lat && n.lon === hop.lon)?.id
  return displayPos(hop.lat, hop.lon, id ?? hop.name)
}

// ── Rendering ────────────────────────────────────────────────────────────────

function el(tag: string, text = '') {
  const element = document.createElement(tag)
  element.textContent = text
  return element
}

/** Popup built from DOM nodes: strings are added as text, never parsed as HTML. */
function popupContent(...parts: (string | HTMLElement)[]) {
  const content = document.createElement('div')
  content.append(...parts)
  return content
}

function renderMarkers() {
  if (!markersLayer) return
  markersLayer.clearLayers()
  for (const node of props.nodes) {
    const icon = node.status === 'deployed' ? deployedIcon : node.status === 'planned' ? plannedIcon : draftIcon
    const marker = L.marker(nodePos(node), { icon, alt: `${node.name} (${node.status})` })
    marker.bindPopup(popupContent(
      el('strong', node.name), el('br'),
      node.hardware.name, el('br'),
      `${t('node.status.label')}: `, el('em', t(`node.status.${node.status}`)), el('br'),
      `TX: ${node.hardware.tx_power_dbm} dBm \u00a0|\u00a0 ${node.hardware.frequency_mhz} MHz`,
      ...(node.notes ? [el('br'), el('small', node.notes)] : []),
    ))
    marker.on('click', () => emit('nodeClick', node.id))
    markersLayer.addLayer(marker)
  }
}

function renderPath() {
  if (!pathLayer) return
  pathLayer.clearLayers()
  if (!props.pathResult?.found) return

  const coords = props.pathResult.hops.map(hopPos)
  L.polyline(coords, { color: '#0d6efd', weight: 3, dashArray: '8 4' }).addTo(pathLayer)

  props.pathResult.hops.forEach((hop, i) => {
    const label = i === 0 ? 'A' : i === props.pathResult!.hops.length - 1 ? 'B' : `R${i}`
    const icon = L.divIcon({
      html: `<div style="background:#0d6efd;color:#fff;border-radius:50%;width:22px;height:22px;
              display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:bold;
             box-shadow:0 2px 4px rgba(0,0,0,.4)">${label}</div>`,
      iconSize: [22, 22],
      iconAnchor: [11, 11],
      className: '',
    })
    const snrText = hop.snr_db !== null ? `${t('path.snr_to_next')}: ${hop.snr_db} dB` : ''
    L.marker(coords[i], { icon })
      .bindPopup(popupContent(el('strong', hop.name), ...(snrText ? [el('br'), snrText] : [])))
      .addTo(pathLayer)
  })
}

function rasterVersion(id: string) {
  return props.nodes.find(n => n.id === id)?.coverage_computed_at ?? null
}

function isComputed(id: string) {
  return props.nodes.some(n => n.id === id && n.coverage_status === 'completed')
}

function dropRaster(id: string) {
  rasters.delete(id)
  rasterLayers.get(id)?.remove()
  rasterLayers.delete(id)
}

function syncCoverage() {
  if (!map) return

  const desired = new Set(props.visibleCoverage)

  // Remove layers and cancel any in-flight loads for ids no longer desired
  for (const id of new Set([...loads.keys(), ...rasterLayers.keys()])) {
    if (desired.has(id)) continue
    loads.delete(id)
    loadingIds.value.delete(id)
    dropRaster(id)
  }

  // Load what is not on the map or in flight yet, or was recomputed since
  for (const id of desired) {
    if (isComputed(id) && loads.get(id)?.version !== rasterVersion(id)) loadRaster(id)
  }
}

async function loadRaster(id: string) {
  const load = { version: rasterVersion(id) }
  loads.set(id, load)
  const isSuperseded = () => loads.get(id) !== load
  loadingIds.value.add(id)
  try {
    const token = await getAccessToken()
    const res = await fetch(`/api/coverage/${id}/geotiff`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
    if (res.status === 404 && !isSuperseded()) dropRaster(id)
    if (!res.ok) throw new Error(`${res.status}`)
    const raster = await parseGeoraster(await res.arrayBuffer())
    if (isSuperseded()) return
    rasters.set(id, raster)
    drawRaster(id)
  } catch {
    // coverage not ready yet: allow another attempt
    if (!isSuperseded()) loads.delete(id)
  } finally {
    if (!loads.has(id) || !isSuperseded()) loadingIds.value.delete(id)
  }
}

/** Draw a loaded raster with the same offset as its node, replacing its current layer. */
function drawRaster(id: string) {
  const raster = rasters.get(id)
  const node = props.nodes.find(n => n.id === id)
  if (!node) return
  const [dLat, dLon] = displayPos(0, 0, id)
  // Shift a copy, so that offsets never add up on the original
  const shifted = Object.assign(Object.create(Object.getPrototypeOf(raster)), raster, {
    xmin: raster.xmin + dLon,
    xmax: raster.xmax + dLon,
    ymin: raster.ymin + dLat,
    ymax: raster.ymax + dLat,
  })
  // No caching: the library shares its tile cache between all layers, whatever their raster
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const layer = new GeoRasterLayer({
    georaster: shifted,
    opacity: 0.65,
    noDataValue: 255,
    resolution: 256,
    caching: false,
    pixelValuesToColorFn: coverageColor(raster.palette, node.hardware.rx_sensitivity_dbm),
  } as any)
  rasterLayers.get(id)?.remove()
  layer.addTo(map)
  rasterLayers.set(id, layer)
}

// ── Ghost marker ─────────────────────────────────────────────────────────────

let ghostMarker: L.Marker | null = null
const ghostCoords = el('small')
ghostCoords.style.color = '#666'

function updateGhostCoords() {
  const pos = props.ghostPosition
  if (!pos) return
  ghostCoords.textContent =
    `${formatCoord(pos.lat, uiStore.privacyMode)}, ${formatCoord(pos.lon, uiStore.privacyMode)}`
}

watch(() => props.ghostPosition, (pos) => {
  if (!map) return
  if (ghostMarker) {
    map.removeLayer(ghostMarker)
    ghostMarker = null
  }
  if (pos) {
    ghostMarker = L.marker([pos.lat, pos.lon], { icon: ghostIcon })
    updateGhostCoords()
    const title = el('strong', t('map.new_node_here'))
    title.style.color = '#333'
    const content = popupContent(title, el('br'), ghostCoords)
    if (!authStore.isAuthenticated) {
      const loginBtn = el('button', t('map.login_to_save'))
      loginBtn.style.cssText = `margin-top:6px;padding:4px 10px;font-size:.8rem;border:1px solid #0d6efd;
        background:#0d6efd;color:#fff;border-radius:4px;cursor:pointer`
      loginBtn.addEventListener('click', () => emit('loginRequest'))
      content.append(el('br'), loginBtn)
    }
    ghostMarker.bindPopup(content)
    ghostMarker.addTo(map)
    ghostMarker.openPopup()
  }
})

// ── Public API ───────────────────────────────────────────────────────────────

function fitNodes() {
  if (!map || props.nodes.length === 0) return
  const bounds = L.latLngBounds(props.nodes.map(nodePos))
  map.once('moveend', () => { fittedView = { center: map.getCenter(), zoom: map.getZoom() } })
  // Not animated, or a node selected meanwhile would be recorded as the fitted view
  map.fitBounds(bounds, { padding: [40, 40], maxZoom: 14, animate: false })
}

/** When privacy is switched on, don't leave the view centred on real positions. */
function hideRealCenter() {
  if (!map) return
  if (fittedView && map.getZoom() === fittedView.zoom && map.getCenter().equals(fittedView.center)) {
    fitNodes()
    return
  }
  const middle = map.getSize().divideBy(2)
  const distance = (n: MeshNode) => map.latLngToContainerPoint([n.lat, n.lon]).distanceTo(middle)
  const nearest = [...props.nodes].sort((a, b) => distance(a) - distance(b))[0]
  if (nearest && distance(nearest) < 50) map.setView(nodePos(nearest), map.getZoom())
}

function centerOn(id: string) {
  if (!map) return
  const node = props.nodes.find(n => n.id === id)
  if (!node) return
  map.setView(nodePos(node), Math.max(map.getZoom(), 13))
}

defineExpose({ fitNodes, centerOn })
</script>

<style scoped>
#map {
  height: 100%;
  width: 100%;
}
.coverage-loading-badge {
  position: absolute;
  top: 10px;
  right: 10px;
  z-index: 1000;
  background: rgba(255,255,255,.92);
  border: 1px solid #dee2e6;
  border-radius: 6px;
  padding: 6px 12px;
  font-size: .8rem;
  color: #495057;
  box-shadow: 0 2px 8px rgba(0,0,0,.1);
  display: flex;
  align-items: center;
}
</style>
