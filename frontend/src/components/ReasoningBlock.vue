<script setup lang="ts">
import { onMounted, onUnmounted, ref, useId, watch } from 'vue'

const props = defineProps<{ label: string; text: string }>()

const HOVER_DELAY_MS = 2000
const bodyId = useId()
const canExpand = ref(false)
const expanded = ref(false)
const preview = ref<HTMLButtonElement | null>(null)
const summary = ref<HTMLElement | null>(null)
let mouseOver = false
let hoverTimer: number | null = null
let resizeObserver: ResizeObserver | undefined

function cancelHover() {
  if (hoverTimer === null) return
  window.clearTimeout(hoverTimer)
  hoverTimer = null
}

function scheduleHover() {
  if (!mouseOver || !canExpand.value || expanded.value || hoverTimer !== null) return
  hoverTimer = window.setTimeout(() => {
    hoverTimer = null
    expanded.value = true
  }, HOVER_DELAY_MS)
}

function updateCanExpand() {
  const line = summary.value
  if (!line) return
  const hasHiddenContent = /[\r\n]/.test(props.text.trim()) || line.scrollWidth > line.clientWidth
  if (canExpand.value === hasHiddenContent) return
  canExpand.value = hasHiddenContent
  if (hasHiddenContent) {
    scheduleHover()
  } else {
    cancelHover()
    expanded.value = false
  }
}

onMounted(() => {
  resizeObserver = new ResizeObserver(updateCanExpand)
  if (summary.value) resizeObserver.observe(summary.value)
  updateCanExpand()
})
watch(() => props.text, updateCanExpand, { flush: 'post' })
onUnmounted(() => {
  cancelHover()
  resizeObserver?.disconnect()
})

function setMouseOver(event: PointerEvent, over: boolean) {
  if (event.pointerType !== 'mouse') return
  mouseOver = over
  if (over) {
    scheduleHover()
  } else {
    cancelHover()
    expanded.value = false
  }
}

function toggle(event: MouseEvent) {
  const fromMouse = 'pointerType' in event ? event.pointerType === 'mouse' : mouseOver
  if (!canExpand.value || (mouseOver && fromMouse && event.detail > 0)) return
  cancelHover()
  expanded.value = !expanded.value
}

function dismiss(event: KeyboardEvent) {
  cancelHover()
  if (!expanded.value) return
  event.preventDefault()
  event.stopPropagation()
  preview.value?.focus({ preventScroll: true })
  expanded.value = false
}
</script>

<template>
  <div
    class="ai-part reasoning-inline"
    @pointerenter="setMouseOver($event, true)"
    @pointerleave="setMouseOver($event, false)"
    @keydown.esc="dismiss"
  >
    <button
      ref="preview"
      class="reasoning-inline-preview"
      type="button"
      :disabled="!canExpand"
      :aria-label="canExpand ? `${label} 思考内容` : undefined"
      :aria-controls="canExpand ? bodyId : undefined"
      :aria-expanded="canExpand ? expanded : undefined"
      @click="toggle"
    >
      <span class="reasoning-inline-agent">{{ label }}</span>
      <span ref="summary" class="reasoning-inline-summary">{{ text }}</span>
    </button>
    <div v-show="expanded" :id="bodyId" class="reasoning-inline-text" tabindex="0">{{ text }}</div>
  </div>
</template>
