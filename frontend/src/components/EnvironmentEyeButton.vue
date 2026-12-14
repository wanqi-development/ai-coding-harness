<script setup lang="ts">
defineProps<{ shown: boolean; label: string; disabled?: boolean }>()
const emit = defineEmits<{ toggle: [] }>()
</script>

<template>
  <button type="button" class="btn environment-eye" :aria-label="label" :title="label"
    :aria-expanded="shown" :disabled="disabled" @click="emit('toggle')">
    <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
      stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M2 12s3.6-6 10-6 10 6 10 6-3.6 6-10 6S2 12 2 12Z" />
      <circle cx="12" cy="12" r="2.5" />
      <path v-if="!shown" d="m3 3 18 18" />
    </svg>
  </button>
</template>

<style scoped>
.environment-eye {
  display: inline-grid;
  place-items: center;
  min-width: 32px;
  min-height: 32px;
  padding: 4px;
}
</style>
