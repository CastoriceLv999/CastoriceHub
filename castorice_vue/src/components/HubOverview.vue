<template>
  <div class="overview">
    <div class="hero">
      <h2>{{greet}}<span v-if="!en">，<wbr/>{{assistant}}在这里。</span><span v-else>. <wbr/>{{assistant}} is here.</span></h2>
      <div class="hero-caption">
        <HubIcon name="sparkles" :size="17"/>
        <span>{{ tagline }}</span>
      </div>
      <div class="hero-actions">
        <button class="primary" @click="resumeLast"><HubIcon :name="latest?.page==='agent'?'sparkles':'chat'" :size="18"/>
          {{latest?(en?'Continue':'继续对话'):(en?'Start chat':'开始对话')}}</button>
        <button @click="emit('settings','team')"><HubIcon name="team" :size="18"/>{{en?'My team':'遐蝶团队'}}</button>
      </div>
    </div>
    <div class="summary">
      <Transition name="request">
        <button v-if="count" class="attention" @click="emit('settings','clients')">
          <HubIcon name="shield" :size="20"/>
          <strong>{{en?'Pending requests':'等待确认'}}</strong>
          <span v-if="reviews">{{reviews}}{{en?' approvals':' 项操作审批'}}</span>
          <span v-if="count>reviews">{{count-reviews}}{{en?' pairing requests':' 项配对申请'}}</span>
          <HubIcon name="chevron" :size="17"/>
        </button>
      </Transition>
      <div class="panels">
        <article>
          <header><h3><HubIcon name="history"/>{{en?'Recent':'最近对话'}}</h3>
            <button @click="emit('go','chat')">{{en?'Chat':'进入对话'}}<HubIcon name="chevron" :size="15"/></button>
          </header>
          <template v-if="rows.length">
            <button v-for="row in rows" :key="row.page+':'+row.id" class="entry" @click="emit('resume',row)">
              <HubIcon :name="row.page==='agent'?'sparkles':'chat'" :size="17"/>
              <strong :title="row.title">{{row.title}}</strong>
              <small>{{when(row.timestamp)}}</small>
            </button>
          </template>
          <div v-else class="welcome">
            <p>{{en?'Your conversations will appear here.':'还没有对话记录'}}</p>
            <button @click="emit('go','agent')"><HubIcon name="sparkles" :size="16"/>{{en?'Start an Agent task':'交给遐蝶一个任务'}}<HubIcon name="chevron" :size="15"/></button>
          </div>
        </article>
        <article>
          <header><h3><HubIcon name="cpu" />{{en?'Hub status':'中枢状态'}}</h3></header>
          <button class="entry" @click="emit('settings','models')"><span>{{en?'Agent':'智能体模型'}}</span>
            <strong :title="[route.label,route.model].filter(Boolean).join(' · ')">{{route.model || (en?'Configure':'配置模型')}}</strong><HubIcon name="chevron" :size="15"/></button>
          <button class="entry" @click="emit('settings','clients')"><span>{{en?'Paired apps':'已配对应用'}}</span>
            <strong :title="apps?.join(' · ')">{{apps==null?'—':apps.length===1?apps[0]:apps.length+(en?' apps':' 个应用')}}</strong><HubIcon name="chevron" :size="15"/></button>
          <button class="entry" @click="emit('settings','team')"><span>{{en?'Team':'团队成员'}}</span>
            <strong>{{teamSize==null?'—':teamSize+(en?' members':' 位成员')}}</strong><HubIcon name="chevron" :size="15"/></button>
        </article>
      </div>
    </div>
  </div>
</template>
<script setup>
import {ref,computed,inject,watch,onBeforeUnmount} from 'vue'
import HubIcon from './HubIcon.vue'
import {application,settingsRequest} from '../composables/useApplicationSettings.js'
import {clientLabel} from '../utils/mdLink.js'
import {recentRows,agentRoute,greeting} from '../utils/hubOverview.js'
const props=defineProps({recentChat:Array,recentAgent:Array,count:Number,reviews:Number,active:Boolean,online:{type:Boolean,default:null}})
const emit=defineEmits(['go','resume','settings'])
const appAppearance=inject('appAppearance'), lang=inject('currentLang')
const en=computed(()=>lang.value==='en-US')
const assistant=computed(()=>{const name=appAppearance.value.assistant_name?.trim();return !name || (name==='Castorice' && !en.value)?(en.value?'Castorice':'遐蝶'):name})
const now=ref(Date.now()),apps=ref(null),teamSize=ref(null)
const greet=computed(()=>greeting(new Date(now.value).getHours(),en.value))
const rows=computed(()=>recentRows(props.recentChat,props.recentAgent))
const latest=computed(()=>rows.value[0])
const route=computed(()=>agentRoute(application.config,en.value))
const tagline=computed(()=>{
  if(props.online===false) return en.value?'Waiting for the Hub service':'正在等待本机中枢恢复连接'
  if(!application.config) return en.value?'Connecting to Hub':'正在连接本机中枢'
  if(latest.value?.page!=='agent'){
    const chat=application.config.modules?.chat
    if(chat?.model) return (en.value?'Chat model':'对话模型')+'  ·  '+chat.model
  }
  return [route.value.label,route.value.model].filter(Boolean).join('  ·  ') || (en.value?'Choose your first model':'选择模型，开始第一次对话')
})
function resumeLast(){ if(latest.value) emit('resume',latest.value); else emit('go','chat') }
function when(time){
  if(!time) return ''
  const t=new Date(time)
  return t.toLocaleDateString()===new Date(now.value).toLocaleDateString()
    ? t.toLocaleTimeString(lang.value,{hour:'2-digit',minute:'2-digit',hour12:false})
    : t.toLocaleDateString(lang.value,{month:'short',day:'numeric'})
}
let controller, timer
function refresh(){
  clearInterval(timer)
  controller?.abort()
  if(!props.active || document.hidden || !props.online) return
  now.value=Date.now()
  timer=setInterval(()=>{now.value=Date.now()},60000)
  controller=new AbortController()
  const options={headers:{'X-Castorice-Settings':'1'},cache:'no-store',signal:controller.signal}
  settingsRequest('/clients',options).then(data=>{
    if(!options.signal.aborted) apps.value=data.clients.map(p=>clientLabel(p.client_id))
  }).catch(()=>{if(!options.signal.aborted)apps.value=null})
  settingsRequest('/team',options).then(data=>{
    if(!options.signal.aborted) teamSize.value=data.cards.length
  }).catch(()=>{if(!options.signal.aborted)teamSize.value=null})
}
watch(()=>[props.active,props.online,props.count],refresh,{immediate:true})
document.addEventListener('visibilitychange',refresh)
onBeforeUnmount(()=>{document.removeEventListener('visibilitychange',refresh);controller?.abort();clearInterval(timer)})
</script>
<style scoped>
.overview{width:min(1140px,100%);margin:auto;display:flex;flex-direction:column;justify-content:center;gap:clamp(28px,6vh,80px);min-height:100%;padding:clamp(28px,5vh,60px) clamp(22px,4vw,66px) clamp(26px,6vh,78px)}
.hero{flex:1;display:flex;flex-direction:column;justify-content:center;align-items:flex-start;max-width:min(100%,720px);text-shadow:0 2px 16px #100f25ab,0 1px 3px #12123080}
h2{font-weight:600;font-size:clamp(27px,3.1vw,46px);line-height:1.4;letter-spacing:.015em;margin:0;overflow-wrap:anywhere}
.hero-caption,.hero-actions,.hero-actions button,header,h3,header button,.entry,.attention,.welcome button{display:flex;align-items:center}
.hero-caption{margin:12px 0 27px;gap:10px;color:#ececff;max-width:100%;font-size:15px}
.hero-caption span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hero-caption svg{color:#dacaff}.hero-actions{gap:12px;flex-wrap:wrap}
button{border:0;background:none;color:inherit;transition:background .2s,color .2s,transform .25s var(--hub-ease)}
.hero-actions button{background:#171c3669;backdrop-filter:blur(16px);padding:0 21px;min-height:44px;border-radius:14px;border:1px solid var(--hub-edge);gap:9px;font-size:14px;font-weight:550}
.hero-actions .primary{color:#221e3f;background:linear-gradient(118deg,#dfd7ff,#baaaff);box-shadow:0 3px 24px #877ace38}
.hero-actions button:hover{transform:translateY(-2px);border-color:#d7d7ff94}.hero-actions button:active{transform:scale(.98)}
.summary{display:flex;flex-direction:column;gap:14px}
.panels{display:grid;grid-template-columns:minmax(0,1.14fr) minmax(0,1fr);gap:18px}
article,.attention{background:linear-gradient(125deg,#232946a3,#141b35a6);border-radius:21px;border:1px solid var(--hub-line);backdrop-filter:blur(20px) saturate(125%);box-shadow:inset 0 1px #ffffff08,0 8px 30px #080d2217;min-width:0}
article{padding:17px 15px 15px;display:flex;flex-direction:column}
header{height:28px;justify-content:space-between;margin:0 7px 8px}
h3{font-weight:600;font-size:16px;gap:10px;margin:0}h3 svg{color:var(--hub-accent)}
header button,.welcome button{gap:6px;color:#ddd6ff;font-size:13px;border-radius:8px;padding:5px}
.entry{width:100%;min-width:0;height:42px;gap:12px;justify-content:space-between;padding:0 9px;border-radius:11px;text-align:left;font-size:14px}
.entry strong{min-width:0;flex:1;text-overflow:ellipsis;white-space:nowrap;overflow:hidden;font-weight:500}
.entry small,.entry svg,.entry span,.welcome p{color:var(--hub-muted)}.entry span{font-size:13px;white-space:nowrap}
article+article .entry strong{text-align:right}.entry:hover,header button:hover,.welcome button:hover{background:var(--hub-hover)}
.welcome{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:97px}.welcome p{font-size:14px;margin:0 0 6px}
.attention{gap:11px;min-height:60px;color:var(--hub-warn);padding:12px 22px;flex-wrap:wrap;font-size:14px;border-color:#ffd19b57}
.attention span{color:var(--hub-text)}.attention svg:last-child{margin-left:auto}
.request-enter-active,.request-leave-active{transition:opacity .25s,transform .32s var(--hub-ease)}
.request-enter-from,.request-leave-to{transform:translateY(6px);opacity:0}
@media(max-width:800px){.overview{padding:24px}.panels{gap:10px}.entry{gap:7px}.hero-actions button{padding:0 15px}}
@media(max-width:690px){.panels{grid-template-columns:1fr}.hero{min-height:190px}.overview{padding:18px 14px}.hero-actions{gap:9px}.hero-actions button{font-size:13px;padding:0 13px}}
</style>