<script setup lang="ts">
import { computed, ref } from 'vue'
import type { RegisteredRepository } from '../lib/api'

const selection = defineModel<number>({ required: true })
const props = defineProps<{
  repositories: RegisteredRepository[]
  label: string
  usedIds: number[]
  disabled?: boolean
}>()
const search = ref('')
const matches = computed(() => {
  const term = search.value.trim().toLowerCase()
  return props.repositories.filter((repo) =>
    repo.repository_id === selection.value ||
    `${repo.display_name} ${repo.url}`.toLowerCase().includes(term),
  )
})
</script>

<template>
  <div class="repository-picker">
    <input v-model="search" type="search" :aria-label="`搜索${label}`"
      placeholder="搜索名称、组织或平台" :disabled="disabled" />
    <select v-model="selection" :aria-label="label" :disabled="disabled">
      <option :value="0" disabled>{{ matches.length ? `选择${label}` : '没有匹配的仓库' }}</option>
      <option v-for="repo in matches" :key="repo.repository_id" :value="repo.repository_id"
        :disabled="usedIds.includes(repo.repository_id)">
        {{ repo.display_name }} · {{ repo.url.replace('https://', '') }}{{ usedIds.includes(repo.repository_id) ? '（已添加）' : '' }}
      </option>
    </select>
  </div>
</template>

<style scoped>
.repository-picker {
  display: grid;
  gap: var(--s-2);
  min-width: 0;
  width: 100%;
}

.repository-picker select {
  width: 100%;
}
</style>
