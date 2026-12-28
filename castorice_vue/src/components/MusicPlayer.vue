<template>
  <audio ref="audioRef" preload="none" loop src="/media/Castorice.mp3" @play="isPlaying=true" @pause="isPlaying=false" @error="failed=true" />
  <button class="hub-square" :title="failed?'音乐暂不可用':isPlaying?'暂停音乐':'播放音乐'" :aria-pressed="isPlaying" @click="toggle"><HubIcon :name="isPlaying?'pause':'music'"/></button>
</template>
<script setup>
import {ref,inject,watch} from 'vue'
import HubIcon from './HubIcon.vue'
const appearance=inject('appAppearance'),audioRef=ref(),isPlaying=ref(false),failed=ref(false)
watch(()=>appearance.value.music_volume,v=>{if(audioRef.value)audioRef.value.volume=v})
async function toggle(){
  const audio=audioRef.value
  if(!audio.paused) return audio.pause()
  audio.volume=appearance.value.music_volume
  try {await audio.play();failed.value=false} catch {failed.value=true}
}
</script>