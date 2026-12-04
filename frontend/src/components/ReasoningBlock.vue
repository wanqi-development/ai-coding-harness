<script setup lang="ts">
defineProps<{ label: string; text: string }>()
</script>

<template>
  <div class="ai-part reasoning-inline">
    <div class="reasoning-inline-agent">{{ label }}</div>
    <div class="reasoning-inline-text">{{ text }}</div>
  </div>
</template>
