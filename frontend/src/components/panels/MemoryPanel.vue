<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  getMemory,
  getMemoryDocument,
  type MemorySnapshot,
} from '../../lib/api'
import {
  buildMemoryTree,
  flattenMemoryTree,
  memoryFolderKeys,
  type MemoryTreeRow,
} from '../../lib/memoryTree'
import MarkdownContent from '../MarkdownContent.vue'

const props = defineProps<{ sessionId: string; repositoryId: number; active: boolean; revision: number }>()

const snapshot = ref<MemorySnapshot | null>(null)
const selectedPath = ref('')
const selectedContent = ref('')
const documentLoading = ref(false)
const expandedFolders = ref<Set<string>>(new Set())
const memoryTree = computed(() => buildMemoryTree(snapshot.value?.documents ?? []))
const visibleRows = computed(() => flattenMemoryTree(memoryTree.value, expandedFolders.value))
const error = ref('')
const loading = ref(false)

const content = ref<HTMLElement | null>(null)
const labels = {
  empty: '未初始化', initializing: '初始化中', ready: '已发布', refreshing: '刷新中',
  stale: '上次刷新失败', conflict: '基准冲突', unavailable: '暂不可用',
}
const timestamp = computed(() => snapshot.value?.refreshed_at
  ? new Date(snapshot.value.refreshed_at).toLocaleString('zh-CN', { hour12: false }) : '')
let generation = 0

function openIndex() {
  generation++
  documentLoading.value = false
  selectedPath.value = ''
  selectedContent.value = ''
  error.value = ''
  if (content.value) content.value.scrollTop = 0
}

async function load() {
  if (!props.active || !props.sessionId) return
  const ticket = ++generation
  const { sessionId, repositoryId } = props
  const path = selectedPath.value
  const position = content.value?.scrollTop ?? 0
  loading.value = true
  documentLoading.value = false
  error.value = ''
  try {
    for (let attempt = 0; attempt < 2; attempt++) {
      const result = await getMemory(sessionId, repositoryId)
      if (ticket !== generation) return
      const retain = result.content !== null && path && result.documents.some(item => item.path === path)
      const detail = retain ? await getMemoryDocument(sessionId, path, repositoryId) : null
      if (ticket !== generation) return
      if (retain && (!detail || detail.refreshed_at !== result.refreshed_at || detail.content === null)) {
        if (!attempt) continue
        if (detail) throw new Error('目录或文档已发生变化，请重新读取。')
      }
      const oldFolders = new Set(memoryFolderKeys(memoryTree.value))
      const folders = memoryFolderKeys(buildMemoryTree(result.documents))
      expandedFolders.value = new Set(folders.filter(key => !oldFolders.has(key) || expandedFolders.value.has(key)))
      snapshot.value = result
      selectedPath.value = detail ? path : ''
      selectedContent.value = detail?.content ?? ''
      await nextTick()
      if (ticket === generation && content.value) content.value.scrollTop = path && !detail ? 0 : position
      return
    }
  } catch (failure) {
    if (ticket === generation) {
      snapshot.value = null
      error.value = (failure as Error).message || '记忆加载失败'
    }
  } finally {
    if (ticket === generation) loading.value = false
  }
}

async function openDocument(path: string) {
  if (!props.active || !path || (path === selectedPath.value && !error.value && !documentLoading.value)) return
  const ticket = ++generation
  documentLoading.value = true
  error.value = ''
  try {
    const result = await getMemoryDocument(props.sessionId, path, props.repositoryId)
    if (ticket !== generation) return
    if (!result || result.content === null || result.refreshed_at !== snapshot.value?.refreshed_at) {
      selectedPath.value = result?.content != null ? path : ''
      selectedContent.value = ''
      await load()
      return
    }
    selectedPath.value = path
    selectedContent.value = result.content
    if (content.value) content.value.scrollTop = 0
  } catch (failure) {
    if (ticket === generation) error.value = (failure as Error).message || '记忆文档加载失败'
  } finally {
    if (ticket === generation) documentLoading.value = false
  }
}

function toggleFolder(row: MemoryTreeRow<{ path: string }>) {
  const next = new Set(expandedFolders.value)
  if (next.has(row.key)) next.delete(row.key)
  else next.add(row.key)
  expandedFolders.value = next
}

function rowPadding(row: MemoryTreeRow<{ path: string }>): string {
  return `${8 + row.depth * 15}px`
}

watch(() => [props.sessionId, props.repositoryId, props.active, props.revision] as const, (now, old) => {
  generation++
  loading.value = documentLoading.value = false
  if (old && (old[0] !== now[0] || old[1] !== now[1])) {
    snapshot.value = null
    openIndex()
    expandedFolders.value.clear()
  }
  if (props.active) void load()
}, { immediate: true })
onBeforeUnmount(() => { generation++ })
</script>

<template>
  <div class="memory-panel" :aria-busy="loading || documentLoading">
    <div class="memory-bar">
      <span v-if="snapshot?.base_ref" class="memory-path" :title="snapshot.base_ref">{{ snapshot.base_ref }}</span>
      <code v-if="snapshot?.commit_sha" :title="snapshot.commit_sha">{{ snapshot.commit_sha.slice(0, 8) }}</code>
      <span class="memory-status" :data-state="snapshot?.status" role="status">
        {{ loading ? '读取中…' : error ? '读取失败' : snapshot ? labels[snapshot.status] : '' }}
      </span>
      <button type="button" class="memory-reload" :disabled="loading" @click="load">重新读取</button>
    </div>
    <p v-if="timestamp" class="memory-time">最近发布于 {{ timestamp }}</p>
    <p v-if="error" class="repo-error" role="alert">{{ error }}</p>
    <p v-if="snapshot?.status === 'empty'" class="repo-hint">
      仓库记忆尚未初始化。对话首次使用时会自动生成，也可以在对话中要求刷新仓库记忆。
    </p>
    <p v-else-if="snapshot?.notice" class="repo-hint">{{ snapshot.notice }}</p>
    <template v-if="snapshot && snapshot.content !== null">
      <div class="memory-layout">
        <aside class="memory-tree" role="tree" aria-label="仓库记忆目录">
          <button
            class="memory-node memory-index" :disabled="loading"
            :class="{ active: !selectedPath }"
            type="button"
            role="treeitem"
            aria-level="1"
            :aria-selected="!selectedPath"
            @click="openIndex"
          >
            <span class="memory-node-icon">◆</span>
            index.md
          </button>
          <button
            v-for="row in visibleRows"
            :key="`${row.kind}:${row.key}`"
            class="memory-node"
            :class="{
              active: row.kind === 'file' && selectedPath === row.document?.path,
              folder: row.kind === 'folder',
            }"
            :style="{ paddingLeft: rowPadding(row) }"
            :title="row.document?.summary || row.label"
            :disabled="row.kind === 'file' && loading"
            type="button"
            role="treeitem"
            :aria-level="row.depth + 1"
            :aria-expanded="row.kind === 'folder' ? row.expanded : undefined"
            :aria-selected="
              row.kind === 'file' ? selectedPath === row.document?.path : undefined
            "
            @click="
              row.kind === 'folder'
                ? toggleFolder(row)
                : openDocument(row.document?.path || '')
            "
          >
            <span class="memory-chevron" aria-hidden="true">
              {{ row.kind === 'folder' ? (row.expanded ? '▾' : '▸') : '·' }}
            </span>
            <span class="memory-node-label">{{ row.label }}</span>
          </button>
        </aside>
        <section ref="content" class="memory-content">
          <MarkdownContent
            class="memory-body"
            :source="selectedPath ? selectedContent : snapshot.content"
          />
        </section>
      </div>
    </template>
  </div>
</template>

<style scoped>
.memory-bar { flex-wrap: wrap; font-size: 12px; }
.memory-bar code, .memory-time { color: var(--text-muted); font-size: 11px; }
.memory-time { margin: 0; }
.memory-status { color: var(--text-muted); margin-left: auto; }
.memory-status[data-state="ready"] { color: var(--accent); }
.memory-status:is([data-state="stale"], [data-state="conflict"], [data-state="unavailable"]) {
  color: var(--danger, #b45309);
}

.memory-layout {
  display: grid;
  grid-template-columns: minmax(145px, 0.8fr) minmax(0, 2.2fr);
  min-height: 0;
  flex: 1;
}

.memory-tree {
  overflow: auto;
  padding: 10px 8px 18px;
  border-right: 1px solid var(--border);
  background: color-mix(in srgb, var(--surface) 82%, transparent);
}

.memory-node {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 6px 8px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--text);
  text-align: left;
  cursor: pointer;
}

.memory-node:hover {
  background: color-mix(in srgb, var(--accent) 7%, transparent);
}

.memory-node.active {
  background: color-mix(in srgb, var(--accent) 13%, transparent);
  color: var(--accent);
}

.memory-index {
  padding-left: 8px;
  font-family: var(--font-mono);
  font-weight: 600;
}

.memory-chevron {
  display: inline-grid;
  place-items: center;
  width: 14px;
  flex: none;
  color: var(--text-muted);
  font-family: var(--font-mono);
  font-size: 11px;
}

.memory-node.folder {
  color: var(--text);
  font-weight: 550;
}

.memory-node-label {
  overflow: hidden;
  font-family: var(--font-mono);
  font-size: 11px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.memory-content {
  min-width: 0;
  overflow: auto;
}

.memory-node:disabled {
  cursor: wait;
  opacity: 0.7;
}
</style>
