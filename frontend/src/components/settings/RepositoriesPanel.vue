<script setup lang="ts">
import { onMounted, ref } from 'vue'
import {
  listRegisteredRepositories, saveRegisteredRepository,
  type EnvironmentVariableDraft, type RegisteredRepository,
} from '../../lib/api'
import EnvironmentVariables from '../EnvironmentVariables.vue'
import EnvironmentValueFields from '../EnvironmentValueFields.vue'

const repositories = ref<RegisteredRepository[]>([])
const loading = ref(true)
const loadError = ref('')
const draft = ref<{ id?: number; url: string; name: string; environment: { id: number; fields: EnvironmentVariableDraft }[] } | null>(null)
let nextVariableId = 0
const saving = ref(false)
const error = ref('')

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    repositories.value = await listRegisteredRepositories()
  } catch (err) {
    loadError.value = (err as Error).message
  } finally {
    loading.value = false
  }
}

function edit(repo?: RegisteredRepository) {
  error.value = ''
  draft.value = { id: repo?.repository_id, url: repo?.url ?? '', name: repo?.display_name ?? '', environment: [] }
}

function close() {
  if (!saving.value) draft.value = null
}

function addVariable() {
  draft.value?.environment.push({ id: ++nextVariableId, fields: { name: '', description: '', value: '' } })
}

async function save() {
  const current = draft.value
  if (!current || saving.value) return
  saving.value = true
  error.value = ''
  try {
    await saveRegisteredRepository({
      display_name: current.name.trim(),
      ...(current.id === undefined ? { url: current.url.trim(), environment: current.environment.map((item) => item.fields) } : {}),
    }, current.id)
    draft.value = null
    await load()
  } catch (err) {
    error.value = (err as Error).message
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="repository-settings">
    <header>
      <h2>仓库</h2>
      <button class="primary" type="button" @click="edit()">新增仓库</button>
    </header>
    <p v-if="loading" class="hint">正在加载仓库…</p>
    <div v-else-if="loadError" role="alert">
      <p>{{ loadError }}</p>
      <button class="btn" type="button" @click="load">重试</button>
    </div>
    <p v-else-if="!repositories.length" class="hint">还没有登记仓库。</p>
    <ul v-else class="repository-settings-list">
      <li v-for="repo in repositories" :key="repo.repository_id">
        <div>
          <strong>{{ repo.display_name }}</strong>
          <div class="hint">{{ repo.url }} · {{ repo.environment_count }} 个环境变量</div>
        </div>
        <button class="btn" type="button" @click="edit(repo)">编辑</button>
      </li>
    </ul>

    <Teleport to="body">
      <div v-if="draft" class="modal-mask repository-drawer-mask" @click.self="close" @keydown.esc.stop="close">
        <section class="modal repository-drawer" role="dialog" aria-modal="true"
          aria-labelledby="repository-drawer-title">
          <header class="modal-head">
            <h2 id="repository-drawer-title">{{ draft.id === undefined ? '新增仓库' : '编辑仓库' }}</h2>
          </header>
          <div class="modal-body repository-dialog-fields">
            <form id="repository-registration" @submit.prevent="save">
              <label>仓库地址<input v-model="draft.url" type="url" required maxlength="2048"
                placeholder="https://github.com/owner/repo" :readonly="draft.id !== undefined" :disabled="saving" /></label>
              <label>仓库名称<input v-model="draft.name" maxlength="120" :required="draft.id !== undefined"
                placeholder="默认使用 Git 仓库名" :disabled="saving" /></label>
              <details v-if="draft.id === undefined" class="initial-environment">
                <summary>环境变量（选填）</summary>
                <div v-for="(variable, index) in draft.environment" :key="variable.id" class="initial-variable">
                  <EnvironmentValueFields v-model="variable.fields" :disabled="saving" />
                  <button type="button" class="btn" :disabled="saving"
                    @click="draft.environment.splice(index, 1)">移除此变量</button>
                </div>
                <button type="button" class="btn" :disabled="saving || draft.environment.length >= 50"
                  @click="addVariable">添加变量</button>
              </details>
              <p v-if="error" class="modal-error" role="alert">{{ error }}</p>
            </form>
            <EnvironmentVariables v-if="draft.id !== undefined" :key="draft.id"
              :target="{ kind: 'repository', id: draft.id }" @changed="load" />
          </div>
          <footer class="modal-foot">
            <button class="btn" type="button" :disabled="saving" @click="close">取消</button>
            <button class="primary" form="repository-registration" type="submit" :disabled="saving">保存仓库</button>
          </footer>
        </section>
      </div>
    </Teleport>
  </section>
</template>

<style scoped>
.repository-settings header,
.repository-settings-list li {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--s-3);
}

.repository-settings-list {
  padding: 0;
  list-style: none;
}

.repository-settings-list li {
  padding: var(--s-3) 0;
  border-bottom: 1px solid var(--border);
  overflow-wrap: anywhere;
}

.initial-environment,
.initial-variable {
  margin-block: var(--s-3);
}

.initial-environment summary {
  cursor: pointer;
  margin-block-end: var(--s-2);
}

.initial-variable {
  display: grid;
  gap: var(--s-2);
  padding-block: var(--s-2);
  border-bottom: 1px solid var(--border);
}

.initial-variable > button {
  justify-self: start;
}

.repository-drawer-mask {
  justify-content: flex-end;
  padding: 0;
}

.repository-drawer {
  align-self: stretch;
  width: min(440px, 100%);
  max-height: none;
  border-radius: 0;
}
</style>
