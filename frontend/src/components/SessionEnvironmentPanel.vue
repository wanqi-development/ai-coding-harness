<script setup lang="ts">
import { ref } from 'vue'
import type { SessionRepository } from '../lib/api'
import EnvironmentEyeButton from './EnvironmentEyeButton.vue'
import EnvironmentVariables from './EnvironmentVariables.vue'

defineProps<{ sessionId: string; repositories: SessionRepository[]; repositoryError?: string }>()
const visible = ref(false)
</script>

<template>
  <section class="session-environment">
    <header>
      <h2>环境变量</h2>
      <EnvironmentEyeButton :shown="visible" :label="visible ? '收起环境变量' : '显示环境变量'"
        @toggle="visible = !visible" />
    </header>
    <template v-if="visible">
      <EnvironmentVariables group-title="公共配置" :target="{ kind: 'session', id: sessionId }" />
      <p v-if="repositoryError" class="modal-error" role="alert">{{ repositoryError }}</p>
      <EnvironmentVariables v-for="repo in repositories" :key="repo.id"
        :group-title="repo.url.replace(/\.git$/, '').replace(/^https?:\/\//, '')"
        :target="{ kind: 'session', id: sessionId, sessionRepositoryId: repo.id }" />
    </template>
  </section>
</template>

<style scoped>
.session-environment > header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: var(--s-3);
}

.session-environment h2 {
  margin: 0;
  font-size: 15px;
}

.session-environment > section {
  border-top: 1px solid var(--border);
}
</style>
