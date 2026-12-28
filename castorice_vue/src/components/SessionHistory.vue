<template>
  <ConversationHistory ref="history" :inert="inert" :messages="messages"
    @load-session="emit('load-session', $event)" @clear-session="emit('clear-messages')"
    @new-session="emit('clear-messages')" @recent="emit('recent', $event)" />
</template>

<script setup>
import { ref } from 'vue'
import ConversationHistory from './ConversationHistory.vue'
defineProps({ messages: Array, inert: Boolean })
const emit = defineEmits(['load-session', 'clear-messages', 'recent'])
const history = ref(null)
defineExpose({
  startNewSession: () => history.value?.startNewSession(),
  endCurrentSession: () => history.value?.endCurrentSession(),
  openRecord: id => history.value?.openRecord(id)
})
</script>
