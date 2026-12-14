<script setup lang="ts">
import { computed, ref } from 'vue'
import type { CredentialMode, GitApprovalInfo } from '../lib/api'
import EnvironmentEyeButton from './EnvironmentEyeButton.vue'

const props = defineProps<{ info: GitApprovalInfo; busy: boolean }>()
const emit = defineEmits<{
  submit: [mode: CredentialMode, values: Record<string, string>]
  cancel: []
  close: []
}>()
const names = computed(() => props.info.details.missing_env ?? [])
const hints = computed(() => props.info.details.env_hints)
const values = ref<Record<string, string>>(Object.create(null))
const hiddenNames = ref(new Set<string>())
const mode = ref<CredentialMode>('command')
const allOptional = computed(() => names.value.length > 0 && names.value.every(isOptional))
const hasValues = computed(() => names.value.some((name) => !!values.value[name]))

function isOptional(name: string) {
  return hints.value?.[name]?.optional === true
}

function skipOptional() {
  if (!props.busy && allOptional.value) emit('submit', 'command', {})
}

function toggleVisibility(name: string) {
  if (hiddenNames.value.has(name)) hiddenNames.value.delete(name)
  else hiddenNames.value.add(name)
}

function submit() {
  if (props.busy || !names.value.length || names.value.some((name) => !isOptional(name) && !values.value[name])) return
  const filled = names.value.filter((name) => !!values.value[name])
  if (!filled.length) return skipOptional()
  emit('submit', mode.value, Object.fromEntries(filled.map((name) => [name, values.value[name]!])))
}
</script>

<template>
  <div class="modal-mask" @click.self="!busy && emit('close')" @keydown.esc.stop="!busy && emit('close')">
    <form class="modal" role="dialog" aria-modal="true" aria-label="补充命令凭证" @submit.prevent="submit">
      <header class="modal-head"><h2>补充命令凭证</h2></header>
      <div class="modal-body credential-request-fields">
        <p class="hint">命令已暂停。{{ allOptional ? '以下变量均可跳过。' : '填齐必填项后即可继续。' }}</p>
        <div v-for="name in names" :key="name" class="credential-value">
          <label>
            <span>{{ name }} <span v-if="isOptional(name)" class="hint">（选填）</span></span>
            <input v-model="values[name]" :type="hiddenNames.has(name) ? 'password' : 'text'"
              :required="!isOptional(name)" maxlength="8192" autocomplete="new-password" spellcheck="false"
              autocapitalize="off" :disabled="busy"
              :aria-describedby="hints?.[name]?.description || hints?.[name]?.example ? `credential-hint-${name}` : undefined" />
          </label>
          <EnvironmentEyeButton :shown="!hiddenNames.has(name)"
            :label="hiddenNames.has(name) ? `显示 ${name}` : `隐藏 ${name}`"
            @toggle="toggleVisibility(name)" />
          <div v-if="hints?.[name]?.description || hints?.[name]?.example" :id="`credential-hint-${name}`" class="credential-hint hint">
            <div v-if="hints[name]?.description">用途：{{ hints[name]?.description }}</div>
            <div v-if="hints[name]?.example">示例：<code>{{ hints[name]?.example }}</code></div>
          </div>
        </div>
        <label>有效范围
          <select v-model="mode" :disabled="busy">
            <option value="command">仅本次命令</option>
            <option v-if="info.details.task_available" value="task">当前任务</option>
          </select>
        </label>
      </div>
      <footer class="modal-foot">
        <button class="btn" type="button" :disabled="busy" @click="emit('close')">稍后填写</button>
        <button class="btn" type="button" :disabled="busy" @click="emit('cancel')">取消本次命令</button>
        <button v-if="allOptional" class="btn" type="button" :disabled="busy" @click="skipOptional">跳过并继续</button>
        <button class="primary" type="submit" :disabled="busy || (allOptional && !hasValues)">
          {{ allOptional ? '填写后继续' : '继续执行' }}
        </button>
      </footer>
    </form>
  </div>
</template>

<style scoped>
.credential-request-fields,
.credential-request-fields label {
  display: grid;
  gap: var(--s-2);
}

.credential-request-fields .hint {
  margin: 0;
}

.credential-value {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: end;
  gap: var(--s-2);
}

.credential-value input {
  width: 100%;
}

.credential-hint {
  grid-column: 1 / -1;
  overflow-wrap: anywhere;
}

.modal-foot {
  flex-wrap: wrap;
}
</style>
