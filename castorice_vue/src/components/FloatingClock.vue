<template><time class="hub-clock" :datetime="now.toISOString()">{{label}}</time></template>
<script setup>
import { computed, inject, onMounted, onBeforeUnmount, ref } from 'vue'
const lang=inject('currentLang'),now=ref(new Date())
const label=computed(()=>new Intl.DateTimeFormat(lang.value,{month:'long',day:'numeric',weekday:'long',hour:'2-digit',minute:'2-digit',hour12:false}).format(now.value))
let timer
function tick(){clearTimeout(timer);if(!document.hidden){now.value=new Date();timer=setTimeout(tick,60010-Date.now()%60000)}}
onMounted(()=>{tick();document.addEventListener('visibilitychange',tick)})
onBeforeUnmount(()=>{clearTimeout(timer);document.removeEventListener('visibilitychange',tick)})
</script>