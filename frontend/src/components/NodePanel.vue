<template>
  <div class="node-panel d-flex flex-column h-100">
    <!-- Header -->
    <div class="px-3 pt-3 pb-2 border-bottom">
      <div class="d-flex justify-content-between align-items-center mb-2">
        <span class="fw-semibold">{{ $t('tabs.nodes') }}</span>
        <button v-if="!readOnly" class="btn btn-primary btn-sm" @click="addNew">+ {{ $t('common.add') }}</button>
        <span v-else class="badge bg-secondary" style="font-size:.7rem">{{ $t('common.read_only') }}</span>
      </div>
      <input
        v-model="search"
        class="form-control form-control-sm mb-1"
        :placeholder="$t('node.filter_placeholder')"
      />
      <div class="d-flex gap-1" role="group" :aria-label="t('node.aria.filter_status')">
        <button
          v-for="f in statusFilters"
          :key="f.value"
          class="btn btn-filter flex-fill"
          :class="activeFilter === f.value ? f.activeClass : 'btn-outline-secondary'"
          :style="statusCounts[f.value] === 0 ? 'opacity:.4' : ''"
          @click="activeFilter = activeFilter === f.value ? null : f.value"
        >{{ f.label }} <span class="filter-count">{{ statusCounts[f.value] }}</span></button>
      </div>
    </div>

    <!-- Node form (write-mode only) -->
    <div v-if="showForm && !readOnly" class="border-bottom bg-light">
      <NodeForm
        :node="editingNode"
        :hardware="hardware"
        :prefill-lat="prefillLat"
        :prefill-lon="prefillLon"
        @save="onSave"
        @cancel="onCancel"
      />
    </div>

    <!-- List -->
    <div class="flex-fill overflow-auto">
      <div v-if="loading" class="text-center text-muted py-4">{{ $t('common.loading') }}</div>
      <div v-else-if="filtered.length === 0 && props.nodes.length === 0" class="text-center text-muted py-4">{{ $t('node.no_nodes') }}</div>
      <div v-else-if="filtered.length === 0" class="text-center text-muted py-4">
        {{ $t('node.no_matches') }}
        <br>
        <button class="btn btn-link btn-sm p-0 mt-1" style="font-size:.8rem" @click="search = ''; activeFilter = null">{{ $t('node.clear_filters') }}</button>
      </div>
      <div
        v-for="node in filtered"
        :key="node.id"
        class="node-item px-3 py-2 border-bottom"
        :class="{ 'node-item--active': selectedId === node.id }"
        @click="emit('select', node.id)"
      >
        <div class="d-flex align-items-start justify-content-between">
          <div class="flex-fill me-2" style="min-width:0">
            <div class="d-flex align-items-center gap-2 mb-1">
              <span
                class="badge"
                :class="node.status === 'deployed' ? 'bg-success' : node.status === 'planned' ? 'badge--planned' : 'bg-secondary'"
                style="font-size:.65rem"
              >
                {{ node.status === 'deployed' ? $t('node.status.deployed_badge') : node.status === 'planned' ? $t('node.status.planned_badge') : $t('node.status.draft_badge') }}
              </span>
              <span class="fw-semibold text-truncate" style="font-size:.85rem">{{ node.name }}</span>
            </div>
            <div class="text-muted" style="font-size:.75rem">
              {{ node.hardware.manufacturer }} {{ node.hardware.name }}
            </div>
            <div class="text-muted" style="font-size:.72rem">
              {{ formatCoord(node.lat, uiStore.privacyMode) }}, {{ formatCoord(node.lon, uiStore.privacyMode) }} &nbsp;|&nbsp; {{ node.height_m }}m AGL
            </div>
            <div v-if="!readOnly && node.coverage_status === 'failed'" class="text-danger" style="font-size:.72rem">
              ⚠ {{ $t('node.messages.comp_failed') }}
            </div>
          </div>

          <!-- Actions -->
          <div class="node-actions" @click.stop>
            <button
              v-if="!readOnly"
              class="action-btn coverage-btn"
              :class="{ 'coverage-btn--active': visibleCoverage.has(node.id) }"
              :title="coverageAriaLabel(node)"
              :aria-label="coverageAriaLabel(node)"
              @click="onCoverageClick(node, $event)"
            >
              {{ coverageLabel(node) }}
            </button>

            <div v-if="!readOnly" class="menu-wrap">
              <button
                class="action-btn menu-trigger"
                :aria-label="t('common.more_actions')"
                @click="openMenu = openMenu === node.id ? null : node.id"
              >⋮</button>
              <Transition name="menu-fade">
                <div v-if="openMenu === node.id" v-click-outside="() => openMenu = null" class="action-menu">
                  <button class="action-menu-item" @click="startEdit(node); openMenu = null">{{ $t('common.edit') }}</button>
                  <button
                    v-if="node.coverage_status === 'completed' || node.coverage_status === 'failed'"
                    class="action-menu-item"
                    @click="recompute(node); openMenu = null"
                  >{{ $t('node.actions.recompute_coverage') }}</button>
                  <div v-if="confirmDeleteId === node.id" class="action-menu-item action-menu-item--danger d-flex align-items-center gap-2">
                    <span style="font-size:.78rem">{{ $t('common.confirm_delete') }}</span>
                    <button class="btn btn-danger btn-sm" style="font-size:.7rem;padding:1px 8px" @click="confirmDelete(node.id)">{{ $t('common.yes') }}</button>
                    <button class="btn btn-outline-secondary btn-sm" style="font-size:.7rem;padding:1px 8px" @click="confirmDeleteId = null">{{ $t('common.no') }}</button>
                  </div>
                  <button v-else class="action-menu-item action-menu-item--danger" @click="promptDelete(node.id)">{{ $t('common.delete') }}</button>
                </div>
              </Transition>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Legend (write-mode only — coverage controls are hidden in read-only) -->
    <div v-if="!readOnly" class="px-3 py-2 border-top bg-light" style="font-size:.75rem">
      <div class="d-flex flex-wrap column-gap-3 text-muted" style="font-size:.7rem">
        <span>◉ {{ $t('node.legend.visible') }}</span>
        <span>◎ {{ $t('node.legend.computed') }}</span>
        <span>○ {{ $t('node.legend.not_computed') }}</span>
        <span>⏳ {{ $t('node.legend.computing') }}</span>
        <span>⚠ {{ $t('node.legend.failed') }}</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onUnmounted, type Directive } from 'vue'
import { useI18n } from 'vue-i18n'
import type { HardwareProfile, MeshNode, NodeCreate, NodeUpdate } from '../types'
import NodeForm from './NodeForm.vue'
import { ApiError, useNodesStore } from '../stores/nodes'
import { useUIStore } from '../stores/ui'
import { formatCoord } from '../utils/privacy'

const { t } = useI18n()

// Click-outside directive for closing the dropdown
const vClickOutside: Directive = {
  mounted(el, binding) {
    (el as any).__clickOutside = (e: Event) => {
      if (!el.contains(e.target as Node)) binding.value()
    }
    setTimeout(() => document.addEventListener('click', (el as any).__clickOutside), 0)
  },
  unmounted(el) {
    document.removeEventListener('click', (el as any).__clickOutside)
  },
}

const props = defineProps<{
  nodes: MeshNode[]
  hardware: HardwareProfile[]
  loading: boolean
  selectedId: string | null
  visibleCoverage: Set<string>
  prefillLat?: number
  prefillLon?: number
  readOnly?: boolean
}>()

const emit = defineEmits<{
  select: [id: string]
  toggleCoverage: [id: string]
  cancel: []
  saved: []
}>()

const store = useNodesStore()
const uiStore = useUIStore()
const search = ref('')
const showForm = ref(false)
const editingNode = ref<MeshNode | null>(null)
const activeFilter = ref<string | null>(null)
const openMenu = ref<string | null>(null)
const confirmDeleteId = ref<string | null>(null)
let confirmTimeout: ReturnType<typeof setTimeout> | null = null

const statusFilters = computed(() => [
  { value: 'planned',  label: t('node.status.planned'),  activeClass: 'btn-warning' },
  { value: 'deployed', label: t('node.status.deployed'), activeClass: 'btn-success' },
  { value: 'draft',    label: t('node.status.draft'),    activeClass: 'btn-secondary' },
] as const)

const filtered = computed(() => {
  const q = search.value.toLowerCase()
  return props.nodes.filter(n => {
    if (activeFilter.value && n.status !== activeFilter.value) return false
    return !q || n.name.toLowerCase().includes(q) || n.hardware.name.toLowerCase().includes(q)
  })
})

const statusCounts = computed(() => {
  const q = search.value.toLowerCase()
  const matchesSearch = (n: (typeof props.nodes)[0]) =>
    !q || n.name.toLowerCase().includes(q) || n.hardware.name.toLowerCase().includes(q)
  return {
    planned:  props.nodes.filter(n => n.status === 'planned'  && matchesSearch(n)).length,
    deployed: props.nodes.filter(n => n.status === 'deployed' && matchesSearch(n)).length,
    draft:    props.nodes.filter(n => n.status === 'draft'    && matchesSearch(n)).length,
  }
})

// The node being edited was deleted or became someone else's draft
watch(
  () => !!editingNode.value && !isListed(editingNode.value.id),
  (gone) => {
    if (!gone) return
    onCancel()
    uiStore.showToast(t('node.messages.edit_node_gone'), 'info')
  },
)

// Reads the store because props are only updated on the next render
function isListed(id: string) {
  return store.nodes.some(n => n.id === id)
}

/** The node was deleted or became private: the store has removed it already. */
function isGone(id: string, err: unknown) {
  return (err instanceof ApiError && err.status === 404) || !isListed(id)
}

function addNew() {
  editingNode.value = null
  showForm.value = true
}

function onCancel() {
  const wasNew = !editingNode.value
  showForm.value = false
  editingNode.value = null
  if (wasNew) emit('cancel')
}

function startEdit(node: MeshNode) {
  editingNode.value = node
  showForm.value = true
}

async function onSave(payload: NodeCreate | NodeUpdate) {
  const wasNew = !editingNode.value
  const id = editingNode.value?.id
  try {
    if (id) await store.updateNode(id, payload as NodeUpdate)
    else await store.createNode(payload as NodeCreate)
  } catch (err) {
    // If the node is gone, the watcher above closes the form and says so
    if (!id || !isGone(id, err)) uiStore.showToast(t('node.messages.save_failed', { err }), 'danger')
    return
  }
  showForm.value = false
  editingNode.value = null
  if (wasNew) emit('saved')
}

function promptDelete(id: string) {
  confirmDeleteId.value = id
  if (confirmTimeout) clearTimeout(confirmTimeout)
  confirmTimeout = setTimeout(() => { confirmDeleteId.value = null }, 5000)
}

async function confirmDelete(id: string) {
  confirmDeleteId.value = null
  if (confirmTimeout) clearTimeout(confirmTimeout)
  openMenu.value = null
  if (editingNode.value?.id === id) onCancel()
  await store.deleteNode(id)
}

async function onCoverageClick(node: MeshNode, event: MouseEvent) {
  console.log('[coverage] click', node.name, 'status=', node.coverage_status, 'shift=', event.shiftKey, 'visible=', props.visibleCoverage.has(node.id))
  if (event.shiftKey) {
    await recompute(node)
    return
  }
  if (props.visibleCoverage.has(node.id)) {
    console.log('[coverage] toggling off', node.name)
    emit('toggleCoverage', node.id)
    return
  }
  // A failed run is only retried on request
  if (node.coverage_status === 'failed') {
    await recompute(node)
    return
  }
  // Auto-trigger computation if not ready
  if (!node.coverage_status || node.coverage_status === 'none' || node.coverage_status === 'invalidated') {
    console.log('[coverage] triggering compute for', node.name)
    try {
      await store.triggerCoverage(node.id)
      console.log('[coverage] compute triggered, starting poll for', node.name)
      pollUntilReady(node.id)
    } catch (err) {
      if (isGone(node.id, err)) return
      console.error('[coverage] triggerCoverage failed for', node.name, err)
      uiStore.showToast(t('node.messages.trigger_failed', { err }), 'danger')
    }
  } else if (node.coverage_status === 'processing') {
    console.log('[coverage] already processing', node.name)
    if (!polls.has(node.id)) pollUntilReady(node.id)
    uiStore.showToast(t('node.messages.still_computing'), 'info')
  } else {
    console.log('[coverage] toggling on', node.name, 'status=', node.coverage_status)
    emit('toggleCoverage', node.id)
  }
}

async function recompute(node: MeshNode) {
  console.log('[coverage] recompute', node.name, 'status=', node.coverage_status)
  if (node.coverage_status === 'processing') {
    uiStore.showToast(t('node.messages.still_computing'), 'info')
    return
  }
  try {
    await store.invalidateAndRecompute(node.id)
    console.log('[coverage] invalidate+recompute triggered for', node.name)
    pollUntilReady(node.id)
  } catch (err) {
    if (isGone(node.id, err)) return
    console.error('[coverage] invalidateAndRecompute failed for', node.name, err)
    uiStore.showToast(t('node.messages.recompute_failed', { err }), 'danger')
  }
}

const polls = new Map<string, symbol>()   // id → its only active poll
onUnmounted(() => polls.clear())

async function pollUntilReady(id: string) {
  const token = Symbol(id)
  polls.set(id, token)   // replaces a poll still running for this node
  const maxAttempts = 60  // 2 min timeout
  console.log('[coverage] starting poll for', id)
  try {
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      await new Promise(resolve => setTimeout(resolve, 2000))
      if (polls.get(id) !== token) return
      let outdated = false
      try {
        const res = await store.fetchCoverageStatus(id)
        // The node was edited during the run, so its result was discarded
        outdated = res.status === 'failed' && !!res.invalidated
      } catch (err) {
        if (isGone(id, err)) return
        console.error('[coverage] poll error for', id, err)
      }
      if (polls.get(id) !== token) return
      // The store may have a newer status than this response, received as an event
      const status = store.nodes.find(n => n.id === id)?.coverage_status
      console.log(`[coverage] poll #${attempt} for ${id}: status=${status}`)
      if (status === 'processing' || status === 'pending') continue
      if (status === 'completed') {
        if (!props.visibleCoverage.has(id)) emit('toggleCoverage', id)
      } else if (status === 'failed') {
        if (outdated) uiStore.showToast(t('node.messages.comp_outdated'), 'warning')
        else uiStore.showToast(t('node.messages.comp_failed'), 'danger')
      }
      // Any other status (e.g. invalidated by an edit) needs a new request from the user
      return
    }
    console.error('[coverage] poll timeout for', id)
    uiStore.showToast(t('node.messages.comp_timeout'), 'warning')
  } finally {
    if (polls.get(id) === token) polls.delete(id)
  }
}

function coverageLabel(node: MeshNode): string {
  if (props.visibleCoverage.has(node.id)) return '◉ ' + t('common.on')
  if (node.coverage_status === 'processing') return '⏳'
  if (node.coverage_status === 'completed') return '◎'
  if (node.coverage_status === 'failed') return '⚠'
  return '○'
}

function coverageAriaLabel(node: MeshNode): string {
  if (props.visibleCoverage.has(node.id)) return t('node.actions.hide_coverage')
  if (node.coverage_status === 'processing') return t('node.actions.computing_coverage', { name: node.name })
  if (node.coverage_status === 'completed') return t('node.actions.show_coverage')
  if (node.coverage_status === 'failed') return t('node.actions.recompute_coverage')
  return t('node.actions.compute_show_coverage', { name: node.name })
}
</script>

<style scoped>
.node-item { cursor: pointer; transition: background .15s; }
.node-item:hover { background: #f8f9fa; }
.node-item--active { background: #e7f3ff; }
.dot { display:inline-block; width:10px; height:10px; border-radius:50%; margin-right:4px; }
.dot--planned { display:inline-block; width:10px; height:10px; border-radius:50%; margin-right:4px; background:#e67e00; }
.btn-filter { font-size:.7rem; padding:2px 7px; }
.filter-count { font-size:.65rem; opacity:.75; }
.badge--planned { background-color:#e67e00; color:#fff; }

/* ── Node actions ─────────────────────────────────────────── */
.node-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.action-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid #dee2e6;
  border-radius: 6px;
  background: #fff;
  color: #495057;
  font-size: .72rem;
  padding: 3px 8px;
  min-height: 28px;
  cursor: pointer;
  transition: all .15s;
}
.action-btn:hover {
  background: #f0f0f0;
  border-color: #adb5bd;
}
.coverage-btn--active {
  background: #0dcaf0;
  border-color: #0dcaf0;
  color: #fff;
}
.coverage-btn--active:hover {
  background: #31d2f2;
  border-color: #31d2f2;
}
.menu-wrap {
  position: relative;
}
.menu-trigger {
  font-weight: bold;
  letter-spacing: 1px;
  padding: 3px 6px;
  border: none;
  background: transparent;
  color: #6b7280;
  font-size: .9rem;
}
.menu-trigger:hover {
  background: #f3f4f6;
  color: #374151;
  border: none;
}
.action-menu {
  position: absolute;
  right: 0;
  top: calc(100% + 4px);
  z-index: 50;
  min-width: 160px;
  background: #fff;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  box-shadow: 0 4px 16px rgba(0,0,0,.12);
  padding: 4px 0;
  display: flex;
  flex-direction: column;
}
.action-menu-item {
  background: none;
  border: none;
  text-align: left;
  padding: 7px 14px;
  font-size: .8rem;
  color: #374151;
  cursor: pointer;
  transition: background .1s;
}
.action-menu-item:hover {
  background: #f3f4f6;
}
.action-menu-item--danger {
  color: #dc3545;
}
.action-menu-item--danger:hover {
  background: #fef2f2;
}

/* Dropdown transition */
.menu-fade-enter-active,
.menu-fade-leave-active {
  transition: opacity .12s ease, transform .12s ease;
}
.menu-fade-enter-from,
.menu-fade-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}
</style>
