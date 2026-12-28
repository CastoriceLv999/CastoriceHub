<template>
  <ConversationHistory ref="history" agent :inert="inert" :messages="sessionData?.messages"
    :last-tool="sessionData?.lastTool" :last-prompt="sessionData?.lastPrompt"
    @load-session="emit('load-session', $event)" @clear-session="emit('clear-session')"
    @new-session="emit('new-session')" @recent="emit('recent', $event)" />
</template>

<script setup>
import { ref } from 'vue'
import ConversationHistory from './ConversationHistory.vue'
defineProps({ sessionData: Object, inert: Boolean })
const emit = defineEmits(['load-session', 'clear-session', 'new-session', 'recent'])
const history = ref(null)
defineExpose({
  startNewSession: () => history.value?.startNewSession(),
  endCurrentSession: () => history.value?.endCurrentSession(),
  openRecord: id => history.value?.openRecord(id)
})
</script>
