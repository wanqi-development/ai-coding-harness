<script setup lang="ts">
import { ref } from 'vue'
import EnvironmentEyeButton from './EnvironmentEyeButton.vue'
import type { EnvironmentVariableDraft } from '../lib/api'

const draft = defineModel<EnvironmentVariableDraft>({ required: true })
defineProps<{ fixedName?: boolean; disabled?: boolean }>()
const showValue = ref(false)
</script>

<template>
  <div class="environment-fields">
    <label>变量名
      <input v-model="draft.name" required pattern="[A-Za-z_][A-Za-z0-9_]{0,127}" maxlength="128"
        autocomplete="off" :readonly="fixedName" :disabled="disabled" placeholder="TEST_TOKEN" />
    </label>
    <label>用途说明
      <input v-model="draft.description" maxlength="500" :disabled="disabled" placeholder="选填" />
    </label>
    <div class="environment-value">
      <label>{{ fixedName ? '新值' : '值' }}
        <input v-model="draft.value" :type="showValue ? 'text' : 'password'" required maxlength="8192"
          autocomplete="new-password" :disabled="disabled" />
      </label>
      <EnvironmentEyeButton :shown="showValue" :label="showValue ? '隐藏输入值' : '显示输入值'"
        :disabled="disabled" @toggle="showValue = !showValue" />
    </div>
  </div>
</template>

<style scoped>
.environment-fields,
.environment-fields label {
  display: grid;
  gap: var(--s-2);
  margin: 0;
  min-width: 0;
}

.environment-fields input {
  width: 100%;
}

.environment-value {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: end;
  gap: var(--s-2);
}
</style>
