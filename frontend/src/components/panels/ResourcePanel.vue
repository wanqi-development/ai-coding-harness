<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import MarkdownContent from '../MarkdownContent.vue'
import { getResource, type ChangesInfo, type ResourcePreview } from '../../lib/api'
import type { ResourceLink } from '../../lib/resourceLinks'

const props = defineProps<{
  sessionId: string
  link: ResourceLink
  active: boolean
  revision: number
}>()
const emit = defineEmits<{
  title: [title: string]
  changes: [changes: ChangesInfo]
}>()
const resource = ref<ResourcePreview | null>(null)
const loading = ref(false)
const error = ref('')
const viewer = ref<HTMLElement | null>(null)
const moreButton = ref<HTMLButtonElement | null>(null)
let request: AbortController | null = null
let scrollArea: Element | null = null
let loadedRevision = -1
let readingPosition = 0

const lines = computed(() => resource.value?.content.split('\n') ?? [])

async function locateLine() {
  await nextTick()
  if (props.active && props.link.line) {
    viewer.value?.querySelector(`[data-line="${props.link.line}"]`)
      ?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }
}

function containsLine(line: number): boolean {
  const first = resource.value?.first_line ?? 1
  return line >= first && line < first + lines.value.length
}

async function load(more = false, activating = false) {
  const previous = more ? resource.value : null
  if (more && previous?.next_offset == null) return
  request?.abort()
  const controller = new AbortController()
  request = controller
  loading.value = true
  error.value = ''
  const revision = props.revision
  const position = activating ? readingPosition : scrollArea?.scrollTop ?? readingPosition
  try {
    const page = await getResource(props.sessionId, props.link, {
      offset: previous?.next_offset ?? undefined, version: previous?.version ?? undefined,
      signal: controller.signal,
    })
    if (controller.signal.aborted) return
    resource.value = previous
      ? { ...previous, content: previous.content + page.content, next_offset: page.next_offset }
      : page
    loadedRevision = revision
    emit('title', page.title)
    if (!more) {
      await nextTick()
      if (props.active && request === controller && scrollArea) scrollArea.scrollTop = position
      if (request === controller) void locateLine()
    }
  } catch (failure) {
    if (!controller.signal.aborted) {
      if (!more) resource.value = null
      error.value = (failure as Error).message
    }
  } finally {
    if (request === controller) {
      loading.value = false
      request = null
    }
  }
}

watch(() => props.link.line, (line) => {
  if (!props.active) return
  if (line && resource.value && !containsLine(line) &&
      (resource.value.next_offset !== null || resource.value.first_line > 1)) {
    void load()
  } else {
    void locateLine()
  }
})
watch(() => [props.active, props.revision] as const, ([active], old) => {
  if (!active) {
    if (old?.[0]) readingPosition = scrollArea?.scrollTop ?? 0
    request?.abort()
    return
  }
  if (!old?.[0]) {
    void nextTick(() => {
      if (props.active && scrollArea) scrollArea.scrollTop = readingPosition
    })
  }
  if (loadedRevision !== props.revision || props.link.kind === 'memory') void load(false, !old?.[0])
  else void locateLine()
}, { immediate: true })
function loadNearBottom() {
  if (!props.active || loading.value || error.value || !moreButton.value || !scrollArea) return
  if (moreButton.value.getBoundingClientRect().top <= scrollArea.getBoundingClientRect().bottom) {
    void load(true)
  }
}
onMounted(() => {
  scrollArea = viewer.value?.closest('.panel-body') ?? null
  scrollArea?.addEventListener('scroll', loadNearBottom, { passive: true })
})
onBeforeUnmount(() => {
  request?.abort()
  scrollArea?.removeEventListener('scroll', loadNearBottom)
})
</script>

<template>
  <section ref="viewer" class="resource-preview" :aria-busy="loading">
    <header v-if="resource" class="resource-header">
      <h3>{{ resource.title }}</h3>
      <div v-if="resource.download_url || resource.changes || (link.kind === 'pr' && resource.source_url)"
        class="resource-actions">
        <a v-if="resource.download_url" :href="resource.download_url" download>下载</a>
        <button v-if="resource.changes" type="button" @click="emit('changes', resource.changes)">查看改动</button>
        <a v-if="link.kind === 'pr' && resource.source_url" :href="resource.source_url"
          target="_blank" rel="noopener noreferrer" data-open-original>平台上的 PR</a>
      </div>
    </header>
    <p v-if="loading && !resource" role="status">正在读取资源…</p>
    <div v-if="error" class="resource-error" role="alert">
      <p>{{ error }}</p>
      <button type="button" @click="load()">重新加载</button>
    </div>
    <template v-if="resource">
      <p v-if="resource.message" class="resource-note">{{ resource.message }}</p>
      <img v-if="resource.format === 'image' && resource.source_url"
        :src="resource.source_url" :alt="resource.title" class="resource-image" />
      <MarkdownContent v-else-if="resource.format === 'markdown' && !link.line && resource.content"
        :source="resource.content" />
      <div v-else-if="resource.format === 'text' || (resource.format === 'markdown' && link.line)"
        class="resource-code" tabindex="0" :aria-label="resource.title">
        <div v-for="(text, index) in lines" :key="index" class="resource-line"
          :class="{ selected: resource.first_line + index === link.line }"
          :data-line="resource.first_line + index">
          <span class="resource-line-number" aria-hidden="true">{{ resource.first_line + index }}</span>
          <code>{{ text || ' ' }}</code>
        </div>
      </div>
      <p v-else-if="!resource.message && resource.format === 'binary'" class="resource-note">
        {{ resource.download_url ? '该文件可下载后查看。' : '该文件暂时无法预览。' }}
      </p>
      <p v-else-if="!resource.content && !resource.message && resource.format === 'markdown'"
        class="resource-note">资源内容为空。</p>
      <button v-if="resource.next_offset !== null && !error" ref="moreButton" type="button"
        class="resource-more" :disabled="loading" @click="load(true)">
        {{ loading ? '正在读取…' : '加载后续内容' }}
      </button>
    </template>
  </section>
</template>

<style scoped>
.resource-preview { min-width: 0; overflow-wrap: anywhere; }
.resource-header { margin-bottom: var(--s-3); }
.resource-header h3 { margin: 0 0 var(--s-2); font-size: 15px; }
.resource-actions { display: flex; flex-wrap: wrap; gap: var(--s-2); }
.resource-actions a, .resource-actions button, .resource-more, .resource-error button {
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  background: var(--surface);
  color: var(--text);
  font: inherit;
  font-size: 12px;
  padding: var(--s-1) var(--s-2);
  text-decoration: none;
  cursor: pointer;
}
.resource-actions a:hover, .resource-actions button:hover, .resource-more:hover {
  color: var(--accent);
}
.resource-preview :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.resource-error { color: var(--danger-text); }
.resource-note { color: var(--text-muted); }
.resource-image { display: block; max-width: 100%; height: auto; }
.resource-code { overflow: auto; background: var(--surface); border-radius: var(--r-sm); }
.resource-line { display: flex; width: max-content; min-width: 100%; font-size: 12px; line-height: 1.65; }
.resource-line.selected { background: var(--accent-soft); }
.resource-line-number { min-width: 3.5em; padding: 0 var(--s-2); color: var(--text-muted); text-align: right; user-select: none; }
.resource-line code { padding-right: var(--s-2); white-space: pre; }
.resource-more { margin-top: var(--s-2); }
</style>
