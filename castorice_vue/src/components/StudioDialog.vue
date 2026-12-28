<template>
  <Teleport to="body">
    <dialog ref="dialog" :class="['studio-dialog', {present, large}]" :aria-label="title"
      @click.self="close" @keydown.esc.stop.prevent="close" @cancel.prevent="close">
      <section v-if="mounted" class="dialog-content">
        <header>
          <HubIcon :name="icon" :size="19" />
          <h2>{{ title }}</h2>
          <slot name="tools" />
          <button class="dismiss" type="button" autofocus :aria-label="language==='en-US'?'Close':'关闭'" @click="close">
            <HubIcon name="x" :size="18" />
          </button>
        </header>
        <slot />
      </section>
    </dialog>
  </Teleport>
</template>

<script setup>
import { inject, nextTick, onBeforeUnmount, ref } from 'vue'
import HubIcon from './HubIcon.vue'
defineProps({ title: String, icon: String, large: Boolean })
const emit = defineEmits(['closing','closed'])
const language = inject('currentLang', ref('zh-CN'))
const dialog = ref()
const mounted = ref(false)
const present = ref(false)
let frame, timer

async function open() {
  clearTimeout(timer)
  cancelAnimationFrame(frame)
  mounted.value = true
  await nextTick()
  if (!dialog.value) return
  if (!dialog.value.open) dialog.value.showModal()
  frame = requestAnimationFrame(() => { present.value = true })
}
function close() {
  if (!mounted.value || !dialog.value?.open) return
  cancelAnimationFrame(frame)
  clearTimeout(timer)
  present.value = false
  emit('closing')
  const reduced = document.documentElement.classList.contains('reduce-motion') || window.matchMedia?.('(prefers-reduced-motion:reduce)').matches
  timer = setTimeout(() => {
    dialog.value?.close()
    mounted.value = false
    emit('closed')
  }, reduced ? 0 : 260)
}
onBeforeUnmount(() => {
  clearTimeout(timer)
  cancelAnimationFrame(frame)
  dialog.value?.close()
})
defineExpose({ open, close })
</script>

<style scoped>
.studio-dialog {
  box-sizing:border-box; margin:auto; padding:0; overflow:hidden; color:var(--hub-text);
  background:linear-gradient(135deg,#968ee61e,transparent 65%),rgba(17,22,46,.85);
  border:1px solid var(--hub-edge); backdrop-filter:blur(28px) saturate(118%);
  border-radius:22px; box-shadow:0 22px 80px #03071b70,inset 0 1px 0 #ffffff0d;
  width:min(670px,94vw); max-width:94vw; max-height:90dvh;
  opacity:0; transform:translateY(12px) scale(.98);
  transition:opacity .25s ease, transform .3s var(--hub-ease);
}
.studio-dialog.large { width:fit-content; min-width:min(320px,94vw); }
.studio-dialog::backdrop { background:#05081975; opacity:0; transition:opacity .25s ease; }
.studio-dialog.present,.studio-dialog.present::backdrop { opacity:1; transform:none; }
.dialog-content { display:flex; flex-direction:column; min-height:0; max-height:calc(90dvh - 2px); }
header {
  flex:none; display:flex; gap:10px; align-items:center; padding:13px 16px 13px 21px;
  border-bottom:1px solid var(--hub-edge); color:var(--hub-accent);
}
h2 { flex:1; margin:0; font-size:16px; font-weight:600; color:var(--hub-text); }
.dismiss {
  display:grid; width:32px; height:32px; place-items:center; padding:0; border:0; border-radius:10px;
  color:var(--hub-muted); background:none; cursor:pointer; transition:background .2s,color .2s;
}
.dismiss:hover { color:var(--hub-text); background:var(--hub-hover); }
@media (prefers-reduced-motion: reduce) { .studio-dialog,.studio-dialog::backdrop { transition:none; } }
</style>
