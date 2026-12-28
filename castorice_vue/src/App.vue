<template>
  <StartupExperience v-if="startupActive" :background-ready="backgroundReady" @reveal="startupOpacity=$event"
    @handoff="backgroundActive=true" @finished="startupActive=false;startupOpacity=1" />
  <div class="app-wrapper" :style="cssVars" :class="bodyClasses" :inert="startupActive">
    <div class="media-layer" aria-hidden="true">
      <VideoBackground ref="videoRef" :paused="(startupActive && !backgroundActive) || manualPause"
        @ready="backgroundReady=$event" @playing-change="videoPlaying=$event" @mode-change="backgroundMode=$event" />
    </div>
    <div class="hub-shell" :class="{compact:sidebarCollapsed,'on-home':currentPage==='home'}">
      <aside class="hub-rail">
        <button class="hub-brand" aria-label="Castorice Hub" @click="navigate('home')">
          <img src="./assets/hub-avatar.png" alt="" width="36" height="36" />
          <span class="hub-logotype"><span><img src="./assets/family-mark.png" alt="" /></span>Hub</span>
        </button>
        <nav :aria-label="en?'Navigation':'中枢导航'">
          <button v-for="item in pages" :key="item.id" :aria-current="currentPage===item.id?'page':undefined"
            :aria-label="item.label" :title="item.label" @click="navigate(item.id)">
            <HubIcon :name="item.icon" :size="19"/><span>{{item.label}}</span>
            <i v-if="item.busy" class="hub-running"></i>
          </button>
          <div class="hub-category"><span>{{en?'Manage':'中枢管理'}}</span></div>
          <button v-for="item in manage" :key="item.id" :title="item.label" :aria-label="item.label" @click="openSettings(item.id)">
            <HubIcon :name="item.icon" :size="19"/><span>{{item.label}}</span>
            <b v-if="item.id==='clients' && pairingCount" class="hub-count">{{pairingCount}}</b>
          </button>
        </nav>
        <button class="hub-personal" :title="en?'Identity & avatars':'角色与头像'" @click="openSettings('identity')">
          <img :src="avatar" alt="" @error="$event.target.src=hubAvatar"/>
          <span><strong>{{appAppearance.assistant_name || 'Castorice'}}</strong><small>{{en?'Identity & avatars':'角色与头像'}}</small></span>
          <HubIcon name="chevron" :size="15"/>
        </button>
      </aside>
      <main class="hub-body">
        <header class="hub-top">
          <button class="hub-square hub-rail-toggle" :aria-expanded="!sidebarCollapsed" :title="en?'Toggle sidebar':'切换侧栏'" @click="collapse">
            <HubIcon name="sidebar" :size="19" />
          </button>
          <h1>{{pages.find(item=>item.id===currentPage)?.label}}</h1>
          <span class="hub-pulse" role="status" :class="{available:online===true,offline:online===false}">
            <i></i>{{online===true?(en?'Hub online':'中枢在线'):online===false?(en?'Disconnected':'连接中断'):(en?'Connecting':'正在连接')}}
          </span>
          <div class="hub-flex"></div>
          <FloatingClock />
          <MusicPlayer v-if="hasMusic && appAppearance.music_enabled" />
          <button class="hub-square" v-if="backgroundMode==='video'" :aria-pressed="videoPlaying"
              :title="videoPlaying?(en?'Pause video':'暂停背景视频'):(en?'Play video':'播放背景视频')" @click="toggleVideo">
            <HubIcon :name="videoPlaying?'pause':'play'"/>
          </button>
          <button class="hub-square" :title="(en?'Pending requests':'待处理请求')+' · '+pairingCount" @click="openSettings('clients')">
            <HubIcon name="bell" /><i v-if="pairingCount" class="hub-badge"></i>
          </button>
          <button class="hub-square" :title="en?'Settings':'全部设置'" @click="openSettings('connections')"><HubIcon name="settings"/></button>
        </header>
        <div v-if="panelError" role="alert" class="hub-error">{{panelError}}<button @click="openSettings(settingsTab)">重试</button></div>
        <div v-if="application.error" role="alert"  class="hub-error">{{application.error}} <button @click="loadApplicationSettings">{{en?'Retry':'重新连接'}}</button></div>
        <div class="hub-deck">
          <section class="hub-view hub-home" v-bind="panel('home')">
            <HubOverview :active="currentPage==='home' && !settingsOpen && !startupActive" :count="pairingCount" :reviews="pendingReviews"
              :recent-chat="recentChat" :recent-agent="recentAgent" :online="online" @go="navigate" @settings="openSettings" @resume="resumeSession"/>
          </section>
          <section class="hub-view hub-workspace" v-bind="panel('chat')">
            <div class="hub-activity-bar">
              <SessionHistory ref="chatHistoryRef" :messages="messages" :inert="isLoading || isUploading" @recent="recentChat=$event"
                @load-session="handleLoadSession" @clear-messages="handleClearMessages" />
            </div>
            <ChatArea v-model:messages="messages" :streamingMsg="streamingMsg" :busy="isLoading" :can-restore="!!chatBackup"
              @edit-message="editChatMessage" @regenerate="regenerateChat" @restore-previous="restoreChat" />
            <p v-if="chatSaveError || uploadError" class="hub-error" role="alert">{{chatSaveError || uploadError}}</p>
            <div v-if="uploadedFiles.length" class="hub-files">
              <div v-for="(file, idx) in uploadedFiles" :key="file.file_id" class="hub-file">
                <button v-if="file.type==='image'" @click="handlePreview(file.url)"><img :src="file.url" :alt="file.filename"/></button>
                <HubIcon v-else name="file" :size="16"/><span :title="file.filename">{{file.filename}}</span>
                <button :disabled="isLoading" :aria-label="(en?'Remove ':'移除 ')+file.filename" @click="removeFile(idx)"><HubIcon name="x" :size="15"/></button>
              </div>
              <button :disabled="isLoading" @click="clearFiles">{{en?'Clear':'清空'}}</button>
            </div>
            <ChatInput ref="chatInput" v-model="chatDraft" @send="handleSend" @upload="handleFileUpload" @stop="stopChat"
              :disabled="isLoading || application.pendingRoutes[activeChatModule]" :can-stop="isLoading" :is-uploading="isUploading">
              <template #tools><div class="chat-quick-options">
                <ModelSwitcher :module="activeChatModule" :disabled="isLoading || isUploading" @settings="openSettings('models')" />
                <label><input type="checkbox" v-model="enableSearch" :disabled="isLoading || !chatSearchAvailable"/>{{en?'Search':'联网'}}</label>
                <label><input type="checkbox" v-model="thinkingMode" :disabled="isLoading"/>{{en?'Think':'思考'}}</label>
              </div></template>
            </ChatInput>
          </section>
          <section class="hub-view hub-workspace" v-bind="panel('agent')">
            <div class="hub-activity-bar">
              <AgentHistory :inert="agentBusy" ref="agentHistoryRef" :sessionData="agentSessionData" @recent="recentAgent=$event"
                @load-session="onLoadAgentSession" @clear-session="onClearAgentSession" @new-session="onNewAgentSession"/>
            </div>
            <AgentStudio :external-disabled="application.pendingRoutes.agent" :agentTool="agentTool" ref="agentStudioRef"
              @session-update="onAgentSessionUpdate" @busy-change="agentBusy=$event" @request-image-gen="onRequestImageGen">
              <template #tools><div class="chat-quick-options">
                <ModelSwitcher module="agent" :disabled="agentBusy" @settings="openSettings('models')" />
                <label>{{en?'Tools':'工具'}}<select v-model="agentTool" :disabled="agentBusy">
                  <option v-for="choice in AGENT_TOOL_CHOICES" :key="choice[0]" :value="choice[0]"
                    :disabled="!choiceAvailable(choice[0], localAgent, capabilities.data)">{{agentChoiceLabel(choice)}}</option>
                </select></label>
              </div></template>
            </AgentStudio>
          </section>
          <section class="hub-view hub-workspace" v-bind="panel('studio')">
            <div class="hub-create-bar">
              <div class="hub-segments">
                <button v-for="mode in creation" :key="mode.id" :aria-pressed="studioMode===mode.id" :disabled="studioBusy" @click="studioMode=mode.id">
                  <HubIcon :name="mode.id" :size="17"/>{{mode.label}}
                </button>
              </div>
              <ModelSwitcher :module="studioMode" :disabled="studioBusy" @settings="openSettings('models')" />
              <div class="hub-flex"></div>
              <button class="hub-square" :title="en?'Generation settings':'生成参数'" @click="openSettings('parameters')"><HubIcon name="settings"/></button>
              <StudioHistory ref="studioHistoryRef"/>
            </div>
            <div class="hub-deck">
              <div class="hub-view" v-bind="panel('image',studioMode)">
                <ImageStudio ref="imageStudioRef" :active="currentPage==='studio' && studioMode==='image'" :external-disabled="application.pendingRoutes.image"
                  :alpha="alpha" :size="studioSize" :count="studioCount" :watermark="imageWatermark" :prompt-extend="imagePromptExtend"
                  :negative-prompt="imageNegativePrompt" @busy-change="imageBusy=$event" @generation-complete="onGenerationComplete"/>
              </div>
              <div class="hub-view" v-bind="panel('video',studioMode)">
                <VideoStudio :active="currentPage==='studio' && studioMode==='video'" :external-disabled="application.pendingRoutes.video"
                  :resolution="videoResolution" :ratio="videoRatio" :duration="videoDuration" :watermark="videoWatermark"
                  :promptExtend="videoPromptExtend" :audio="videoAudio" @busy-change="videoBusy=$event" @generation-complete="onVideoGenerationComplete"/>
              </div>
            </div>
          </section>
        </div>
      </main>
    </div>
    <ImagePreview ref="previewRef" />
    <HubConfirm ref="confirmRef" />
    <ApplicationSettings v-if="settingsOpen" :initial-tab="settingsTab" :proposal-id="proposalId" :disabled="isLoading || isUploading || studioBusy || agentBusy" @close="settingsOpen=false; settingsTab='connections'; proposalId=''">
      <template #general><label>系统字体<select :value="currentFont" @change="setFont($event.target.value)"><option v-for="font in fontOptions" :key="font.value" :value="font.value">{{font.label}}</option></select></label><label>系统语言<select :value="currentLang" @change="setLang($event.target.value)"><option v-for="lang in langOptions" :key="lang.value" :value="lang.value">{{lang.label}}</option></select></label><p>字体与语言修改后自动保存。</p></template>
      <template #parameters><details class="parameter-section"><summary>聊天参数</summary><SettingsPanel :disabled="isLoading || isUploading" :save-error="preferenceError" @reset="preferences.reset('chat')" v-model="alpha" v-model:streamMode="streamMode"
                v-model:thinkingMode="thinkingMode" v-model:imageMode="imageMode"
                v-model:enableSearch="enableSearch"
                :hide-ai-mode="false"
                :hide-search-mode="false"
                :hide-image-mode="false"/></details><details class="parameter-section"><summary>图片与视频参数</summary><SettingsPanel :disabled="studioBusy" :save-error="preferenceError" @reset="preferences.reset(studioMode)"
                v-model="alpha"
                v-model:streamMode="streamMode"
                v-model:thinkingMode="thinkingMode"
                v-model:imageMode="imageMode"
                v-model:studioSize="studioSize"
                v-model:studioCount="studioCount"
                v-model:studioMode="studioMode"
                v-model:videoResolution="videoResolution"
                v-model:videoRatio="videoRatio"
                v-model:videoDuration="videoDuration"
                v-model:videoWatermark="videoWatermark"
                v-model:videoPromptExtend="videoPromptExtend"
                v-model:videoAudio="videoAudio"
                v-model:imageWatermark="imageWatermark"
                v-model:imagePromptExtend="imagePromptExtend"
                v-model:imageNegativePrompt="imageNegativePrompt"
                :show-studio-params="true"
                :hide-ai-mode="true"
                :hide-search-mode="true"
                :hide-image-mode="true"
              /></details><details class="parameter-section"><summary>Agent 工具</summary><SettingsPanel :disabled="agentBusy" :save-error="preferenceError" @reset="preferences.reset('agent')"
                v-model="alpha"
                v-model:streamMode="streamMode"
                v-model:thinkingMode="thinkingMode"
                v-model:imageMode="imageMode"
                v-model:agentTool="agentTool"
                :show-agent-params="true"
                :hide-ai-mode="true"
                :hide-image-mode="true"
                :hide-search-mode="true"
                v-model:enableSearch="enableSearch"
              /></details></template>
    </ApplicationSettings>
  </div>
</template>

<script setup>
import { ref, toRef, computed, onMounted, onBeforeUnmount, provide, nextTick, watch, defineAsyncComponent } from 'vue'
import { useConversation } from './composables/useConversation.js'
import { usePreferences } from './composables/usePreferences.js'
import VideoBackground from './components/VideoBackground.vue'
import MusicPlayer from './components/MusicPlayer.vue'
import FloatingClock from './components/FloatingClock.vue'
import HubIcon from './components/HubIcon.vue'
import HubConfirm from './components/HubConfirm.vue'
import HubOverview from './components/HubOverview.vue'
import hubAvatar from './assets/hub-avatar.png'
import ChatArea from './components/ChatArea.vue'
import ChatInput from './components/ChatInput.vue'
import ModelSwitcher from './components/ModelSwitcher.vue'
import StartupExperience from './components/StartupExperience.vue'
import { application, appearance, loadApplicationSettings, routeFor } from './composables/useApplicationSettings.js'
import SessionHistory from './components/SessionHistory.vue'
import ImageStudio from './components/ImageStudio.vue'
import VideoStudio from './components/VideoStudio.vue'
import StudioHistory from './components/StudioHistory.vue'
import ImagePreview from './components/ImagePreview.vue'
import AgentStudio from './components/AgentStudio.vue'
import { AGENT_TOOL_CHOICES, choiceAvailable, executionPolicy, choiceIssue, capabilityLabel } from './utils/agentEvents.js'
import { capabilities, refreshCapabilities } from './composables/useAgentCapabilities.js'
import AgentHistory from './components/AgentHistory.vue'

// Keep the editor and its configuration panels out of the landing bundle.
const ApplicationSettings = defineAsyncComponent({
  loader:()=>import('./components/ApplicationSettings.vue'),
  onError(error,retry,fail,attempts){
    if(attempts<2){retry();return}
    settingsOpen.value=false
    panelError.value='设置加载失败，请重新打开设置。'
    fail()
  }
})
const SettingsPanel=defineAsyncComponent(()=>import('./components/SettingsPanel.vue'))
const panelError=ref('')
const preferences = usePreferences()
const entry = /^#settings\/(connections|models|mcp|clients|team)(?:\/([0-9a-f]{32}))?$/.exec(location.hash)
const startupActive = ref(!entry)
const startupOpacity = ref(entry ? 1 : 0)
const backgroundReady = ref(false)
const backgroundActive = ref(!!entry)
const appAppearance = computed(appearance)
provide('appAppearance', appAppearance)
let settingsRetryTimer
onMounted(() => {
  loadApplicationSettings()
  let attempts = 0
  settingsRetryTimer = setInterval(() => {
    if (application.loaded || ++attempts > 30) { clearInterval(settingsRetryTimer); return }
    loadApplicationSettings()
  }, 2000)
})
onBeforeUnmount(() => clearInterval(settingsRetryTimer))
const preferenceError = preferences.error
const enableSearch = toRef(preferences.values, 'enableSearch')
const previewRef = ref(null)
provide('imagePreview', previewRef)

const handlePreview = (url) => {
  previewRef.value?.open?.(url)
}

const videoPromptExtend = toRef(preferences.values, 'videoPromptExtend')
const imageWatermark = toRef(preferences.values, 'imageWatermark')
const imagePromptExtend = toRef(preferences.values, 'imagePromptExtend')
const imageNegativePrompt = toRef(preferences.values, 'imageNegativePrompt')
const videoAudio = toRef(preferences.values, 'videoAudio')
const imageBusy=ref(false), videoBusy=ref(false), imageStudioRef=ref(null)
const studioBusy = computed(()=>imageBusy.value||videoBusy.value)
const studioHistoryRef = ref(null)

const onGenerationComplete = (record) => {
  studioHistoryRef.value?.addRecord?.(record)
}

const onVideoGenerationComplete = (record) => {
  studioHistoryRef.value?.addRecord?.({
    ...record,
    mode: 'video'
  })
}

const i18n={
 'zh-CN':{fontNoto:'系统默认',fontWenkai:'霞鹜文楷',fontOutfit:'Outfit',fontNunito:'Nunito',langZh:'简体中文',langEn:'English'},
 'en-US':{fontNoto:'System',fontWenkai:'LXGW WenKai',fontOutfit:'Outfit',fontNunito:'Nunito',langZh:'简体中文',langEn:'English'}
}
const currentLang = ref('zh-CN')
const t = (key) => i18n[currentLang.value]?.[key] || i18n['zh-CN'][key]
provide('currentLang', currentLang)

// ===== 系统字体配置 =====
const fontOptions = computed(() => [
  { value: 'noto', label: t('fontNoto') },
  { value: 'wenkai', label: t('fontWenkai') },
  { value: 'outfit', label: t('fontOutfit') },
  { value: 'nunito', label: t('fontNunito') }
])

const langOptions = computed(() => [
  { value: 'zh-CN', label: t('langZh') },
  { value: 'en-US', label: t('langEn') }
])

const currentFont = ref('noto')
const settingsOpen = ref(!!entry)
const settingsTab = ref(entry?.[1] || 'connections')
const proposalId = ref(entry?.[1] === 'models' ? entry[2] || '' : '')
if (entry) window.history.replaceState(null, '', location.pathname + location.search)
let presenceTimer
function signalPresence() {
  fetch('/api/settings/presence', { method:'POST', headers:{'X-Castorice-Settings':'1'} }).catch(() => {})
}
onMounted(() => { signalPresence(); presenceTimer = setInterval(signalPresence, 20000) })
onBeforeUnmount(() => clearInterval(presenceTimer))
const pairingCount = ref(0)
const pendingReviews = ref(0)
let pairingTimer, polling = false
async function checkPairings() {
  if (document.hidden || polling) return
  polling = true
  try {
    const r = await fetch('/api/settings/clients/count', { cache: 'no-store', headers: { 'X-Castorice-Settings': '1' } })
    if(!r.ok) throw new Error('Hub offline')
    const counts = await r.json()
    online.value = true
    pendingReviews.value = counts.reviews || 0
    pairingCount.value = (counts.pending || 0) + pendingReviews.value
  } catch { online.value = false }
  finally { polling = false }
}
onMounted(() => {
  checkPairings()
  pairingTimer = setInterval(checkPairings, 5000)
  document.addEventListener('visibilitychange', checkPairings)
})
onBeforeUnmount(() => {
  clearInterval(pairingTimer)
  document.removeEventListener('visibilitychange', checkPairings)
})
watch(settingsOpen, open => { if (!open) checkPairings() })
provide('openMcpSettings', () => {
  settingsTab.value = 'mcp'
  settingsOpen.value = true
})

onMounted(() => {
  try {
  const savedFont = localStorage.getItem('castorice_font')
  const savedLang = localStorage.getItem('castorice_lang')
  if (fontOptions.value.some(f=>f.value===savedFont)) currentFont.value = savedFont
  if (i18n[savedLang]) currentLang.value = savedLang
  } catch {}
})

const bodyClasses = computed(() => ({
  'reduce-motion': appAppearance.value.reduce_motion,
  [`font-${currentFont.value}`]: true,
  [`lang-${currentLang.value === 'en-US' ? 'en' : 'zh'}`]: true
}))

const setFont = (font) => { currentFont.value = font; try { localStorage.setItem('castorice_font', font) } catch {} }
const setLang = (lang) => { currentLang.value = lang; try { localStorage.setItem('castorice_lang', lang) } catch {} }
const currentPage = ref('home')
const en = computed(()=>currentLang.value==='en-US')
const online = ref(null)
const hasMusic = __HUB_HAS_MUSIC__
const videoPlaying = ref(false), manualPause = ref(false), backgroundMode = ref('none')
const sidebarCollapsed = ref(false)
const confirmRef=ref(null), chatInput=ref(null), chatHistoryRef=ref(null)
const recentChat=ref([]), recentAgent=ref([]), uploadError=ref('')
const avatar=computed(()=>appAppearance.value.assistant_avatar || hubAvatar)
provide('hubPage',currentPage)
provide('hubReady',computed(()=>!startupActive.value))
provide('hubConfirm',options=>confirmRef.value?.ask(options) ?? Promise.resolve(false))
watch(()=>appAppearance.value.reduce_motion, reduced=>document.documentElement.classList.toggle('reduce-motion',!!reduced),{immediate:true})
watch(currentLang,lang=>{document.documentElement.lang=lang},{immediate:true})
function menu(id,icon,zh,english,busy=false){return {id,icon,label:en.value?english:zh,busy}}
const pages = computed(()=>[
  menu('home','home','中枢总览','Overview'),
  menu('chat','chat','对话','Chat',isLoading.value),
  menu('agent','sparkles','智能体','Agent',agentBusy.value),
  menu('studio','image','创作','Create',studioBusy.value)
])
const manage = computed(()=>[
  menu('team','team','遐蝶团队','Team'),
  menu('models','cpu','模型与 API','Models & API'),
  menu('clients','apps','应用接入','Applications'),
  menu('appearance','palette','外观与偏好','Appearance')
])
const creation=computed(()=>[menu('image','image','图片','Image'),menu('video','video','视频','Video')])
function openSettings(id){panelError.value='';settingsTab.value=id; settingsOpen.value=true}
function toggleVideo(){
  manualPause.value=videoPlaying.value
  if(!manualPause.value) nextTick(()=>videoRef.value?.resume(true))
}
try {sidebarCollapsed.value=localStorage.getItem('castorice_hub_compact')==='1'} catch {}
function collapse(){
  sidebarCollapsed.value=!sidebarCollapsed.value
  try{localStorage.setItem('castorice_hub_compact',sidebarCollapsed.value?'1':'0')}catch{}
}
function panel(id,selected=currentPage.value) {
  const visible=id===selected
  return {class:{'is-current':visible},inert:!visible,'aria-hidden':!visible,'data-page':id}
}
function navigate(id) {
  if(!pages.value.some(item=>item.id===id)) return
  currentPage.value=id
  nextTick(()=>{
    if(currentPage.value!==id || matchMedia('(pointer:coarse)').matches) return
    if(id==='chat') chatInput.value?.focus()
    if(id==='agent') agentStudioRef.value?.focus()
  })
}
function resumeSession(row) {
  navigate(row.page)
  if(row.page==='chat' && !isLoading.value && !isUploading.value) chatHistoryRef.value?.openRecord(row.id)
  if(row.page==='agent' && !agentBusy.value) agentHistoryRef.value?.openRecord(row.id)
}

const alpha = toRef(preferences.values, 'alpha')
const cssVars = computed(() => ({
  '--interface-opacity': startupOpacity.value,
  '--message-font-size': appAppearance.value.font_size + 'px',
  '--chat-alpha': alpha.value,
  '--chat-alpha-focus': Math.min(alpha.value + 0.04, 0.55),
  '--nav-alpha': Math.min(alpha.value + 0.1, 0.6)
}))


const streamMode = toRef(preferences.values, 'streamMode')
const thinkingMode = toRef(preferences.values, 'thinkingMode')
const imageMode = toRef(preferences.values, 'imageMode')

// Studio 参数
const studioSize = toRef(preferences.values, 'studioSize')
const studioCount = toRef(preferences.values, 'studioCount')
const studioMode = toRef(preferences.values, 'studioMode')
const videoResolution = toRef(preferences.values, 'videoResolution')
const videoRatio = toRef(preferences.values, 'videoRatio')
const videoDuration = toRef(preferences.values, 'videoDuration')
const videoWatermark = toRef(preferences.values, 'videoWatermark')

const {
  messages, streamingMsg, isBusy: isLoading, attachments: uploadedFiles, draft: chatDraft,
  backup: chatBackup, saveError: chatSaveError, send: handleSend, editMessage: editChatMessage,
  regenerate: regenerateChat, restorePrevious: restoreChat, loadSession: handleLoadSession,
  clear: handleClearMessages, stop: stopChat
} = useConversation({
  storageKey: 'castorice_active_chat_v1',
  settings: () => ({ stream: streamMode.value, thinking: thinkingMode.value, image_mode: imageMode.value,
    enable_search: enableSearch.value, language: currentLang.value, ...routeFor(activeChatModule.value) })
})
const activeChatModule = computed(() => uploadedFiles.value.some(f => f.type === 'image') && imageMode.value === 'vision' ? 'vision' : uploadedFiles.value.some(f => !['image','video'].includes(f.type)) ? 'document' : 'chat')
const chatSearchAvailable = computed(() => application.config?.connections.find(c=>c.id===routeFor(activeChatModule.value)?.connection)?.provider === 'dashscope')
watch(() => [chatSearchAvailable.value, application.loaded], ([available,loaded]) => { if (!available && loaded) enableSearch.value = false })

const videoRef = ref(null)


// ===== 文件上传状态 =====
const isUploading = ref(false)

const handleFileUpload = async (files) => {
  if (!files || !files.length) return
  uploadError.value=''
  isUploading.value = true
  for (const file of files) {
    const formData = new FormData()
    formData.append('file', file)
    try {
      const res = await fetch('/api/upload', { method: 'POST', body: formData })
      if (!res.ok) throw new Error('Upload failed')
      const data = await res.json()
      uploadedFiles.value.push(data)
    } catch (err) {
      uploadError.value = file.name + (en.value ? ' could not be uploaded' : ' 上传失败，请重试')
    }
  }
  isUploading.value = false
}

const removeFile = (idx) => { uploadedFiles.value.splice(idx, 1) }
const clearFiles = () => { uploadedFiles.value = [] }

// ==================== Agent 会话状态 ====================
const agentBusy = ref(false)
const agentTool = toRef(preferences.values, 'agentTool')
// An Agent on a local Ollama model cannot use the tools that run on DashScope's servers.
const localAgent = computed(() => executionPolicy(application.config))
watch([() => application.config, currentLang], ([config, lang]) => {
  if (config) refreshCapabilities(lang)
}, { immediate: true })
const agentChoiceLabel = ([value, zh, en]) => {
  const english = currentLang.value === 'en-US'
  if (choiceAvailable(value, localAgent.value, capabilities.data)) return english ? en : zh
  if (capabilities.data) {
    const reason = capabilityLabel(choiceIssue(value, capabilities.data), currentLang.value)
    return english ? en + ' (' + reason + ')' : zh + '（' + reason + '）'
  }
  if (localAgent.value === 'offline') return english ? en + ' (offline)' : zh + '（完全离线不可用）'
  if (localAgent.value === 'local') return english ? en + ' (hybrid only)' : zh + '（需云端＋本地）'
  return english ? `${en} (needs a DashScope model)` : `${zh}（需百炼模型）`
}
watch([localAgent, () => capabilities.data], ([local, snapshot]) => {
  if (!choiceAvailable(agentTool.value, local, snapshot)) agentTool.value = 'auto'
}, { immediate: true })
const agentSessionData = ref(null)
const agentStudioRef = ref(null)
const agentHistoryRef = ref(null)

const onAgentSessionUpdate = (data) => {
  agentSessionData.value = data
}

function onRequestImageGen({prompt,refFiles}){
  if(studioBusy.value) return
  studioMode.value='image'
  navigate('studio')
  nextTick(()=>imageStudioRef.value?.setPrompt(prompt,refFiles))
}
const onLoadAgentSession = (messages) => {
  agentStudioRef.value?.loadSession?.(messages)
}

const onClearAgentSession = () => {
  agentStudioRef.value?.clearSession?.()
}

const onNewAgentSession = () => {
  agentStudioRef.value?.clearSession?.()
  agentSessionData.value = null
}
</script>
