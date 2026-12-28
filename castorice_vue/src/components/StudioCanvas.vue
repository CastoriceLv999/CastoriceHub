<template>
  <div class="creative-canvas">
    <div ref="stage" class="canvas-stage">
      <div v-if="session.generating" class="canvas-welcome" role="status">
        <span class="art-mark processing"><HubIcon name="sparkles" :size="36" /></span>
        <h2>{{ status || label('正在生成图片', 'Generating images') }}</h2>
        <p>{{ session.submitted }}</p>
        <div v-if="progress != null" class="canvas-progress">
          <progress :value="progress" max="100" :aria-label="status"></progress>{{ progress }}%
        </div>
      </div>
      <div v-else-if="session.results.length" class="output">
        <header>
          <p>{{ session.submitted }}</p>
          <button type="button" class="redo" :disabled="session.busy" @click="fill(session.submitted)">
            <HubIcon name="edit" :size="15" />{{ label('再编辑', 'Edit prompt') }}
          </button>
        </header>
        <div class="results" :class="{single:session.results.length===1 || video}">
          <div v-for="(url,index) in session.results" :key="index + url" class="output-item">
            <p v-if="failed.includes(url)" role="status">{{ label('暂时无法预览', 'Preview unavailable') }}</p>
            <video v-else-if="video" :src="url" controls playsinline preload="metadata" @error="failed.push(url)" @play="pauseOthers($event.target)" />
            <button v-else type="button" class="output-image" @click="open(url,'image')">
              <img :src="url" decoding="async" :alt="label('预览图片 ', 'Preview image ') + (index + 1)" @error="failed.push(url)" />
            </button>
            <a class="result-save" :href="url" target="_blank" rel="noreferrer noopener" download>
              <HubIcon name="download" :size="15" />{{ label('下载', 'Download') }}
            </a>
          </div>
        </div>
      </div>
      <div v-else class="canvas-welcome">
        <div class="art-mark">
          <HubIcon :name="video ? 'video' : 'image'" :size="35" />
          <HubIcon class="glint" name="sparkles" :size="20" />
        </div>
        <h2>{{ video ? label('让画面动起来', 'Bring a scene to life') : label('想画点什么？', 'What would you like to create?') }}</h2>
        <p>{{ description }}</p>
        <div class="ideas" v-if="!session.refs.length">
          <button type="button" v-for="idea in ideas" :key="idea[0]" :title="idea[1]"
            @click="fill(idea[1])" :disabled="externalDisabled || session.busy">
            {{ idea[0] }}
          </button>
        </div>
      </div>
    </div>

    <div class="canvas-dock">
      <div v-if="session.message" class="studio-error" role="alert">
        <HubIcon name="alert" :size="17" /><span>{{ session.message }}</span>
        <button type="button" :aria-label="label('关闭', 'Close')" @click="session.message=''"><HubIcon name="x" :size="16" /></button>
      </div>
      <div v-if="session.refs.length" class="reference-strip">
        <div v-for="(item,i) in session.refs" :key="item.file_id + i" class="reference">
          <button class="thumbnail" type="button" :disabled="!item.url" @click="open(item.url,item.type)"
            :title="item.filename" :aria-label="label('预览素材 ', 'Preview reference ') + (i+1)">
            <HubIcon v-if="!item.url || failed.includes(item.url)" :name="item.type" :size="22" />
            <img v-else-if="item.type==='image'" :src="item.url" alt="" @error="failed.push(item.url)" />
            <template v-else>
              <video :src="item.url" muted playsinline preload="metadata" @error="failed.push(item.url)" />
              <HubIcon class="reference-play" name="play" :size="18"/>
            </template>
          </button>
          <button type="button" class="remove" :disabled="session.busy" :aria-label="label('移除素材 ', 'Remove reference ') + (i+1)" @click="session.remove(i)">
            <HubIcon name="x" :size="13"/>
          </button>
        </div>
      </div>
      <ChatInput ref="input" v-model="session.draft" :disabled="session.generating || externalDisabled"
        :is-uploading="session.uploading" :accept="fileTypes" :placeholder="placeholder"
        @send="emit('generate', $event)" @upload="session.attach">
        <template #tools>
          <span class="mode-label">{{ modeLabel }}</span>
          <span class="canvas-detail">{{ summary }}</span>
        </template>
      </ChatInput>
    </div>
  </div>
</template>

<script setup>
import { computed, inject, ref, watch, onBeforeUnmount } from 'vue'
import HubIcon from './HubIcon.vue'
import ChatInput from './ChatInput.vue'

const props = defineProps({
  session: { type: Object, required: true },
  active: Boolean,
  externalDisabled: Boolean,
  mode: String,
  summary: String,
  status: String,
  progress: Number
})
const emit = defineEmits(['generate'])
const preview = inject('imagePreview')
const stage = ref()
const input = ref()
const failed = ref([])
const video = computed(() => props.mode !== 'image')
const label = props.session.label
const fileTypes = computed(() => '.png,.jpg,.jpeg,.gif,.webp,.bmp' + (video.value ? ',.mp4,.avi,.mov,.mkv,.webm' : ''))
const modeLabel = computed(() => ({
  image: label('图片', 'Image'), t2v: label('文生视频', 'Text to video'), i2v: label('首帧生视频', 'Image to video'),
  r2v: label('参考生视频', 'Reference video'), edit: label('视频编辑', 'Edit video')
})[props.mode])
const description = computed(() => ({
  image: label('描述画面，或添加最多 3 张参考图。', 'Describe a scene or attach up to three reference images.'),
  t2v: label('写下镜头的变化，或添加图片、视频作为素材。', 'Describe a shot or add images or video as references.'),
  i2v: label('已将图片设为首帧。添加更多图片可切换到多图参考。', 'Your image is the first frame. Add more to use multiple references.'),
  r2v: label('用 [Image 1] 引用第一张图，最多可添加 9 张。', 'Refer to the first image with [Image 1]. Add up to nine images.'),
  edit: label('描述想改变的部分，可附加最多 4 张参考图。', 'Describe the edit and attach up to four reference images.')
})[props.mode])
const placeholder = computed(() => ({
  image: label('描述你想画的场景、光线和风格…', 'Describe the scene, light and style…'),
  t2v: label('描述场景、动作和镜头运动…', 'Describe a scene, movement and camera work…'),
  i2v: label('从这张图开始，接下来会发生什么？', 'What happens after the first frame?'),
  r2v: label('描述场景，使用 [Image 1] 引用素材…', 'Describe the scene with [Image 1] references…'),
  edit: label('描述你想对视频做的修改…', 'Describe your video edits…')
})[props.mode])
const ideas = computed(() => video.value ? [
  [label('镜头推进', 'Dolly in'), label('清晨的森林里，镜头沿着林间小径缓缓前进，逆光下露珠闪烁。', 'A slow dolly along a forest trail at dawn, with dew sparkling in the backlight.')],
  [label('延时星轨', 'Star trails'), label('固定机位，夜空的星轨在湖面上方缓缓旋转，远处灯火渐次熄灭。', 'A fixed shot of star trails revolving above a lake as distant lights go out.')],
  [label('微距慢镜', 'Slow motion'), label('微距慢镜头，一滴雨落在荷叶上，水珠滚向叶心。', 'A raindrop rolls to the center of a lotus leaf in slow-motion macro.')]
] : [
  [label('水彩夜色', 'Watercolor'), label('一幅水彩插画，群山间的静谧湖泊，月光落在木船边，远处亮着一盏灯。', 'A watercolor lake between mountains, moonlight beside a boat, a single distant lantern.')],
  [label('玻璃花房', 'Glasshouse'), label('晨雾里的玻璃花房，镜头穿过带有露珠的叶子，柔和的胶片光影。', 'A glasshouse in the morning mist, seen through dewy leaves, soft film grain.')],
  [label('浮岛邮局', 'Sky islands'), label('云海上的浮岛邮局，红色小飞机停在码头，复古旅行海报风格。', 'A floating post office above the clouds, a little red plane at the dock, vintage travel poster.')]
])

function focus() { input.value?.focus() }
function fill(text) { props.session.draft = text; focus() }
function open(url, kind) { pauseOthers(); preview?.value?.open(url, kind) }
function pauseOthers(current) {
  stage.value?.querySelectorAll('video').forEach(item => {
    if (item !== current || !props.active) item.pause()
  })
}
watch(() => props.active, active => { if (!active) pauseOthers() })
watch(() => props.session.generating, generating => {
  if (generating) {
    failed.value = []
    pauseOthers()
    if (stage.value) stage.value.scrollTop = 0
  }
})
onBeforeUnmount(() => pauseOthers())
defineExpose({ focus })
</script>

<style scoped src="./StudioCanvas.css"></style>
