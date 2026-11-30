<script setup lang="ts">
defineProps<{ id: string; label: string; text: string; active: boolean; expanded: boolean }>()
const emit = defineEmits<{ toggle: [id: string, event: MouseEvent] }>()
</script>

<template>
  <div class="ai-part reasoning-inline" :class="{ expanded }">
    <button
      type="button"
      class="reasoning-inline-head"
      :aria-expanded="expanded"
      :aria-controls="id"
      @click="emit('toggle', id, $event)"
    >
      <span class="reasoning-inline-caret" aria-hidden="true"></span>
      <span>{{ active ? '正在思考' : '思考过程' }} · {{ label }}</span>
      <span class="reasoning-inline-action" aria-hidden="true">{{ expanded ? '收起' : '展开' }}</span>
    </button>
    <div v-show="expanded" :id="id" class="reasoning-inline-text">{{ expanded ? text : '' }}</div>
  </div>
</template>
