<script setup lang="ts">
import { onMounted, ref } from 'vue'
import {
  deleteEnvironmentVariable, listEnvironmentVariables, saveEnvironmentVariable,
  type EnvironmentTarget, type EnvironmentVariableDraft, type EnvironmentVariableItem,
} from '../lib/api'
import EnvironmentEyeButton from './EnvironmentEyeButton.vue'
import EnvironmentValueFields from './EnvironmentValueFields.vue'

const props = defineProps<{ target: EnvironmentTarget; groupTitle?: string }>()
const emit = defineEmits<{ changed: [] }>()
const items = ref<EnvironmentVariableItem[]>([])
const visible = ref(false)
const loading = ref(true)
const busy = ref(false)
const loadError = ref('')
const actionError = ref('')
const draft = ref<EnvironmentVariableDraft | null>(null)
const editing = ref(false)
const deleting = ref<string | null>(null)

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    items.value = await listEnvironmentVariables(props.target)
  } catch (error) {
    loadError.value = (error as Error).message
  } finally {
    loading.value = false
  }
}

function edit(item?: EnvironmentVariableItem) {
  actionError.value = ''
  deleting.value = null
  editing.value = Boolean(item)
  draft.value = { name: item?.name ?? '', description: item?.description ?? '', value: '' }
}

function toggleVisibility() {
  visible.value = !visible.value
  if (!visible.value) {
    draft.value = null
    deleting.value = null
    actionError.value = ''
  }
}

async function mutate(operation: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  try {
    await operation()
    draft.value = null
    deleting.value = null
    emit('changed')
    await load()
  } catch (error) {
    actionError.value = (error as Error).message
  } finally {
    busy.value = false
  }
}

function save() {
  const current = draft.value
  if (!current) return
  if (!editing.value && items.value.some((item) => item.name === current.name)) {
    actionError.value = '该变量已配置，请通过「修改」替换。'
    return
  }
  void mutate(() => saveEnvironmentVariable(props.target, current))
}

function remove(name: string) {
  void mutate(() => deleteEnvironmentVariable(props.target, name))
}

onMounted(load)
</script>

<template>
  <section class="environment-panel">
    <header class="environment-toolbar">
      <div>
        <h3 v-if="groupTitle">{{ groupTitle }}</h3>
        <h2 v-else>环境变量</h2>
        <span v-if="!loading && !loadError" class="hint">已配置 {{ items.length }} 项</span>
      </div>
      <div class="environment-actions">
        <EnvironmentEyeButton v-if="!groupTitle" :shown="visible" :disabled="busy"
          :label="visible ? '收起变量列表' : '显示变量列表'" @toggle="toggleVisibility" />
        <button type="button" class="btn" :disabled="loading || busy || !!loadError"
          @click="visible = true; edit()">添加</button>
      </div>
    </header>
    <p v-if="loading" class="hint">正在读取环境变量…</p>
    <div v-else-if="loadError" role="alert">
      <p>{{ loadError }}</p>
      <button type="button" class="btn" @click="load">重试</button>
    </div>
    <template v-if="visible || groupTitle">
      <ul v-if="items.length" class="environment-list">
        <li v-for="item in items" :key="item.name">
          <div>
            <strong>{{ item.name }}</strong>
            <div v-if="item.description" class="hint">{{ item.description }}</div>
          </div>
          <div v-if="deleting === item.name" class="environment-actions">
            <button type="button" class="btn" :disabled="busy" @click="deleting = null">取消</button>
            <button type="button" class="btn" :disabled="busy" @click="remove(item.name)">确认删除</button>
          </div>
          <div v-else class="environment-actions">
            <button type="button" class="btn" :disabled="busy" @click="edit(item)">修改</button>
            <button type="button" class="btn" :disabled="busy"
              @click="draft = null; actionError = ''; deleting = item.name">删除</button>
          </div>
        </li>
      </ul>
      <p v-else-if="!loading && !loadError && !draft" class="hint">还没有配置环境变量。</p>
      <form v-if="draft" class="environment-editor" @submit.prevent="save">
        <EnvironmentValueFields v-model="draft" :fixed-name="editing" :disabled="busy" />
        <div class="environment-actions">
          <button type="button" class="btn" :disabled="busy" @click="draft = null; actionError = ''">取消</button>
          <button class="primary" type="submit" :disabled="busy">保存变量</button>
        </div>
      </form>
      <p v-if="actionError" class="modal-error" role="alert">{{ actionError }}</p>
    </template>
  </section>
</template>

<style scoped>
.environment-panel {
  padding: var(--s-3);
}

.environment-toolbar,
.environment-list li {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: var(--s-2);
}

.environment-toolbar h2,
.environment-toolbar h3 {
  margin: 0;
  font-size: 15px;
}

.environment-actions {
  display: flex;
  align-items: center;
  gap: var(--s-2);
}

.environment-list {
  list-style: none;
  padding: 0;
}

.environment-list li {
  border-bottom: 1px solid var(--border);
  padding-block: var(--s-2);
  overflow-wrap: anywhere;
}

.environment-editor {
  display: grid;
  gap: var(--s-3);
  padding-block: var(--s-3);
}
</style>
