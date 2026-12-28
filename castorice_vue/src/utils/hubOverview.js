export function recentRows(chat=[], agent=[]) {
  return [ ...chat.map(r=>({...r,page:'chat'})), ...agent.map(r=>({...r,page:'agent'})) ]
    .sort((a,b)=>b.timestamp-a.timestamp).slice(0,3)
}

// Describe the configured route. Adaptive scheduling chooses the actual runner per request.
export function agentRoute(config, en=false) {
  if (!config) return {label:'',model:''}
  const co=config.coordination || {}
  const route=config.modules?.agent
  const offline=co.offline || co.mode==='offline'
  if (offline || !['hybrid','cloud','modelbest'].includes(co.mode)) {
    const provider=config.connections?.find(p=>p.id===route?.connection)
    return {label:offline?(en?'Offline':'离线'):provider?.provider==='ollama'?'Ollama':(provider?.name || ''), model:route?.model || ''}
  }
  const hybrid=co.mode==='hybrid'
  const mb=co.mode==='modelbest' || (hybrid && co.hybrid_provider==='modelbest')
  const provider=mb?(en?'ModelBest':'面壁'):(en?'Bailian':'百炼')
  return {label:hybrid?(en?'Hybrid · ':'智能调度 · ')+provider:provider,model:(mb?co.modelbest_model:co.cloud_model)||''}
}

export function greeting(hour, en=false) {
  if (hour<5) return en?'Still awake':'夜深了'
  if (hour<12) return en?'Good morning':'早上好'
  if (hour<14) return en?'Hello':'中午好'
  if (hour<18) return en?'Good afternoon':'下午好'
  return en?'Good evening':'晚上好'
}
