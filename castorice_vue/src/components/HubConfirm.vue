<template>
  <Teleport to="body">
    <dialog ref="box" class="hub-question" :class="{present}" aria-labelledby="q-title" aria-describedby="q-body"
      @cancel.prevent="finish(false)" @keydown.esc.stop.prevent="finish(false)" @click.self="finish(false)">
      <div class="question-content">
        <div class="question-symbol" :class="{danger:question.danger}"><HubIcon :name="question.danger?'alert':'shield'" :size="22" /></div>
        <div><h3 id="q-title">{{question.title || '请确认'}}</h3><p id="q-body">{{question.body}}</p></div>
        <footer><button ref="cancel" autofocus @click="finish(false)">{{question.cancel || '取消'}}</button>
          <button :class="question.danger ? 'danger':'approve'" @click="finish(true)">{{question.ok || '确定'}}</button></footer>
      </div>
    </dialog>
  </Teleport>
</template>
<script setup>
import {ref, nextTick, onBeforeUnmount} from 'vue'
import HubIcon from './HubIcon.vue'
const box=ref(), cancel=ref(), present=ref(false), question=ref({})
let settle, exit, frame, leaving=false
function ask(options) {
  if(settle) return Promise.resolve(false)
  question.value=options
  return new Promise(resolve=>{
    settle=resolve
    nextTick(()=>{
      if(!box.value) return
      box.value.showModal()
      cancel.value.focus({preventScroll:true})
      frame=requestAnimationFrame(()=>{ if(!leaving) present.value=true })
    })
  })
}
function finish(value) {
  if(!settle || leaving) return
  leaving=true
  present.value=false
  exit=setTimeout(()=>{
    box.value?.close()
    const done=settle
    settle=undefined
    leaving=false
    done(value)
  }, document.documentElement.classList.contains('reduce-motion') || matchMedia('(prefers-reduced-motion:reduce)').matches ? 0 : 220)
}
onBeforeUnmount(()=>{ cancelAnimationFrame(frame); clearTimeout(exit); settle?.(false) })
defineExpose({ask})
</script>
<style scoped>
.hub-question{padding:0;width:min(425px,92vw);color:var(--hub-text);background:rgba(26,30,53,.9);backdrop-filter:blur(27px);border:1px solid var(--hub-edge);border-radius:22px;box-shadow:0 18px 90px #04091973;opacity:0;transform:translateY(10px) scale(.98);transition:opacity .22s,transform .32s var(--hub-ease)}
.hub-question::backdrop{background:#06081769;transition:opacity .22s;opacity:0}
.hub-question.present,.hub-question.present::backdrop{opacity:1;transform:none}
.question-content{padding:24px;display:grid;grid-template-columns:auto minmax(0,1fr);gap:16px}
.question-symbol{display:grid;place-items:center;color:var(--hub-accent);background:var(--hub-hover);border-radius:13px;width:40px;height:40px}
h3{margin:5px 0 9px;font-size:17px}p{margin:0;font-size:14px;color:var(--hub-muted);white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.7}
footer{grid-column:1/-1;display:flex;justify-content:flex-end;gap:10px;margin-top:6px}
button{border-radius:11px;border:1px solid var(--hub-line);padding:8px 18px;background:transparent;color:inherit}
button:hover{background:var(--hub-hover)}.danger{color:#ffbfc8;background:#ffa4b015;border-color:#ff9eaa75}.approve{background:#ab9cee32;border-color:var(--hub-edge)}
</style>