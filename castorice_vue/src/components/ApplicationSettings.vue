<template>
  <Teleport to="body">
    <div class="settings-backdrop" @click.self="close" @keydown.esc.stop="close">
      <section ref="dialog" class="application-settings" role="dialog" aria-modal="true" aria-labelledby="application-settings-title" tabindex="-1" @keydown.tab="trapFocus">
        <header><div><h2 id="application-settings-title">应用设置</h2><p>连接、模型与个人偏好 · 保存后用于后续请求</p></div><button aria-label="关闭设置" @click="close">✕</button></header>
        <div class="settings-layout">
          <nav aria-label="设置分类"><button v-for="item in tabs" :key="item[0]" :class="{selected:tab===item[0]}" @click="tab=item[0]">{{item[1]}}</button></nav>
          <div class="settings-body">
            <p v-if="error" class="settings-error" role="alert">{{error}}</p><p v-if="notice" class="settings-notice" role="status">{{notice}}</p>
            <div v-if="!draft"><p>正在载入设置…</p><button @click="load">重新载入</button></div>
            <fieldset v-else :disabled="busy || (disabled && tab!=='clients')">
              <template v-if="tab==='connections'">
                <h3>连接与 API</h3><p>百炼原生聊天、生图和视频使用中国站接口；Ollama 连接可用于聊天、嵌入和 Agent；其他兼容连接目前用于聊天与嵌入。密钥不会出现在导出文件中。</p>
                <article v-for="connection in draft.connections" :key="connection.id" class="connection-card">
                  <label>连接名称<input v-model="connection.name" maxlength="80" /></label>
                  <p v-if="connection.provider==='modelbest'">面壁智能官方接口 · <a href="https://platform.modelbest.cn/console/keys" target="_blank" rel="noopener noreferrer">获取独立密钥</a> · <a href="https://platform.modelbest.cn/console/docs/models" target="_blank" rel="noopener noreferrer">核对价格</a></p>
                  <label v-else>服务类型<select v-model="connection.provider" @change="providerChanged(connection)"><option value="dashscope">阿里云百炼</option><option value="ollama">Ollama 本地</option><option value="compatible">兼容聊天 / 嵌入 API</option></select></label>
                  <label>服务地址<input v-model="connection.base_url" :readonly="['dashscope','modelbest'].includes(connection.provider)" placeholder="http://127.0.0.1:11434" /></label>
                  <label v-if="connection.provider!=='ollama'">API Key<input v-model="connection.api_key" :type="showKey[connection.id]?'text':'password'" autocomplete="new-password" :placeholder="connection.has_key?'已配置；留空保持原值':'尚未配置'" /></label>
                  <div class="button-row"><button v-if="connection.provider!=='ollama'" @click="showKey[connection.id]=!showKey[connection.id]">{{showKey[connection.id]?'隐藏':'显示'}}新填写的密钥</button><button v-if="connection.has_key && connection.key_source!=='MODEL_BEST'" @click="connection.clear_key=!connection.clear_key">{{connection.clear_key?'取消清除':'清除已保存密钥'}}</button><button @click="test(connection)">保存并测试连接</button><button v-if="connection.provider!=='modelbest'" @click="removeConnection(connection)">删除连接</button></div>
                  <template v-if="connection.provider==='modelbest'">
                    <label><input type="checkbox" v-model="connection.use_environment_key" :disabled="connection.clear_key" /> 允许读取用户变量 MODEL_BEST</label>
                    <p>当前来源 · {{ connection.key_source === 'saved' ? '手动保存的密钥' : connection.key_source === 'MODEL_BEST' ? '环境变量 MODEL_BEST' : '未配置' }}。手动密钥优先。清除密钥同时停用变量读取，不会修改系统变量。</p>
                  </template>
                  <label v-if="connection.id==='bailian'"><input type="checkbox" v-model="connection.use_environment_key" />允许使用系统环境变量密钥</label><p v-if="connection.id==='bailian'">留空保持原密钥。清除密钥会同时停用环境变量回退，但不修改系统环境变量。</p>
                  <p v-if="application.models[connection.id]">已读取 {{application.models[connection.id].length}} 个模型。连接成功不代表所有模型都支持每种功能。</p>
                </article>
                <button @click="addConnection">＋ 添加连接</button><p>密钥存储：{{draft.credential_storage}}。本地失败不会自动切换到云端。</p>
              </template>
              <template v-if="tab==='models'">
                <h3>按功能选择模型</h3><p>云端会接收分配给该功能的消息、资料或图片。请分别检查文档回答与嵌入连接；两者都选择本机，文档处理才全程留在本地。</p>
                <article v-for="module in modules" :key="module[0]" class="module-card">
                  <h4>{{module[1]}}</h4><p>{{module[2]}}</p>
                  <label>连接<select v-model="draft.modules[module[0]].connection" @change="connectionChanged(module[0])"><option v-for="connection in eligible(module[0])" :key="connection.id" :value="connection.id">{{connection.name}}</option></select></label>
                  <label>模型<select v-if="draft.modules[module[0]].connection==='modelbest_cn'" v-model="draft.modules[module[0]].model"><option v-for="id in draft.modelbest.vision" :key="id" :value="id">{{ id }}</option></select><select v-else-if="isOllama(draft.modules[module[0]].connection)" v-model="draft.modules[module[0]].model"><option v-if="draft.modules[module[0]].model && !modelListed(module[0])" :value="draft.modules[module[0]].model">{{draft.modules[module[0]].model}}{{application.models[draft.modules[module[0]].connection] ? '（本机没有或不适用）' : ''}}</option><option v-for="model in modelChoices(module[0])" :key="model.id" :value="model.id">{{model.id}}</option></select><template v-else><input v-model="draft.modules[module[0]].model" :list="'settings-models-'+module[0]" placeholder="选择或填写模型 ID" /><datalist :id="'settings-models-'+module[0]"><option v-for="model in modelChoices(module[0])" :key="model.id" :value="model.id" /></datalist></template></label>
                  <p v-if="module[0]==='agent' && isOllama(draft.modules.agent.connection)">本机模型的上下文窗口由 Ollama 设置决定，默认 4096 token。Agent 建议在 Ollama 设置中把 Context length 调到 32k。</p>
                  <div class="button-row"><button @click="listModels(module[0])">刷新可选模型</button><button @click="checkCapabilities(module[0])">检查模型能力</button></div>
                </article>
                <article v-if="draft.coordination" class="module-card">
                  <h4>Agent 智能协作</h4>
                  <template v-if="draft.active_agent_platform">
                    <p><strong>当前共享平台 · {{ draft.active_agent_platform.name }}</strong> · {{ draft.active_agent_platform.model }}</p>
                    <p>{{ draft.active_agent_platform.base_url }} · 对话可能发往该平台并产生费用。</p>
                    <label><input type="checkbox" v-model="draft.use_builtin_agent" /> 保存后切换到下方内置配置</label>
                    <p>更改运行模式或开启完全离线也会切回内置配置。自定义平台由已配对应用通过中枢审批管理。</p>
                  </template>
                  <p>支持最多 6 名成员。智能调度按本机状态和任务选择推理位置，本机操作仍由中枢执行。</p>
                  <label><input type="checkbox" v-model="draft.coordination.offline" /> Agent 完全离线</label>
                  <template v-if="draft.routing && (draft.coordination.offline || !['cloud','modelbest'].includes(draft.coordination.mode))">
                    <label><input type="checkbox" v-model="draft.routing.enabled" /> 智能选择 · 本机语义路由</label>
                    <p>自动模式下，本机模型选择相关工具和技能，也能提示缺少的官方扩展。若本机已安装 qwen3-embedding:0.6b，会与关键词检索共同排序。不会自动下载或授权。</p>
                    <label><input type="checkbox" v-model="draft.routing.mcp" :disabled="draft.coordination.offline || !draft.routing.enabled" /> 允许智能选择已启用的 MCP 工具</label>
                    <p>默认关闭。开启后可推荐已启用的浏览器、窗口、文件、Office 和 Git 工具。每次操作仍需确认。完全离线时不加载 MCP。</p>
                  </template>
                  <label>运行模式<select v-model="draft.coordination.mode" :disabled="draft.coordination.offline">
                    <option value="local">纯端</option><option value="hybrid">云端＋本地</option><option value="cloud">纯云端 · 百炼</option><option value="modelbest">纯云端 · 面壁</option>
                  </select></label>
                  <template v-if="draft.coordination.mode==='hybrid' && !draft.coordination.offline">
                    <label>协作策略<select v-model="draft.coordination.hybrid_strategy">
                      <option value="adaptive">智能调度 · 可不装 Ollama</option>
                      <option value="review">本机主导 · 百炼复核</option>
                    </select></label>
                    <template v-if="adaptive">
                      <label>云端推理服务<select v-model="draft.coordination.hybrid_provider">
                        <option value="modelbest">面壁智能</option><option value="dashscope">阿里云百炼</option>
                      </select></label>
                      <p>不需要独显。本机模型可用时优先就地处理简单任务和本地资料。调用云端前逐轮确认，不会自动切换供应商。明确要求“仅本机”时不向云端发送。</p>
                      <p v-if="runtimeInfo">已保存配置 · {{ runtimeInfo.local_ready ? '本机模型可用' : '本机模型未就绪' }} · {{ runtimeInfo.cloud_ready ? '云端已配置' : '云端缺少凭据' }} · 默认并发上限 {{ runtimeInfo.concurrency }}</p>
                      <p v-if="runtimeInfo">逻辑处理器 {{ runtimeInfo.cores }} · 可用内存 {{ runtimeInfo.available_mb ? runtimeInfo.available_mb + ' MiB' : '未知' }} · 模型显存占用 {{ runtimeInfo.vram_mb ? runtimeInfo.vram_mb + ' MiB' : '未检测到' }}</p>
                      <button type="button" @click="recheck">重新检测已保存的配置</button>
                    </template>
                  </template>
                  <p v-if="draft.coordination.offline">仅本机推理和本地工具。关闭 Agent 联网、浏览器、主机代码和云端复核。关闭此开关后恢复原模式。其他模块和独立应用不受影响。</p>
                  <p v-else-if="draft.coordination.mode === 'local'">本机推理。经逐次确认后可直接访问 B 站、通过 Bing 搜索、读取公开网页或打开浏览器，无需百炼密钥。查询词或网址会发送到相应站点。</p>
                  <template v-else-if="draft.coordination.mode==='modelbest' || (adaptive && draft.coordination.hybrid_provider==='modelbest')">
                    <label>面壁模型<select v-model="draft.coordination.modelbest_model" @change="draft.coordination.modelbest_allow_points=false">
                      <optgroup label="官方标注限时免费 · 请核对当日价格"><option v-for="id in draft.modelbest.vision" :value="id" :key="id">{{ id }}</option></optgroup>
                      <optgroup label="手动选择 · 可能消耗积分"><option v-for="id in draft.modelbest.text" :value="id" :key="id">{{ id }}</option></optgroup>
                    </select></label>
                    <label v-if="draft.modelbest.text.includes(draft.coordination.modelbest_model)"><input type="checkbox" v-model="draft.coordination.modelbest_allow_points" /> 我已核对该模型价格，允许使用积分</label>
                    <p>请求和历史发往 api.modelbest.cn。不会自动切换到百炼。限免期限和积分以<a href="https://platform.modelbest.cn/console/docs/models" target="_blank" rel="noopener noreferrer">官方价格</a>为准，人民币预算不覆盖积分。</p>
                    <p v-if="!draft.connections.find(c=>c.id==='modelbest_cn')?.has_key">请在“连接与 API”中启用 MODEL_BEST 或填写面壁密钥并保存。</p>
                    <p v-else>{{ draft.modelbest.tools_verified && draft.coordination.modelbest_model===application.config.coordination.modelbest_model ? '工具调用已验证，重启或 24 小时后需重新验证。' : '仅对话。工具验证会发送一次模拟请求，不执行本机操作。' }}</p>
                    <button type="button" @click="verifyModelBest">保存并验证工具调用</button>
                  </template>
                  <template v-else>
                    <label>百炼连接<select v-model="draft.coordination.cloud_connection">
                      <option v-for="c in draft.connections.filter(x => x.provider === 'dashscope')" :key="c.id" :value="c.id">{{ c.name }}</option>
                    </select></label>
                    <label>百炼 Agent 模型<select v-model="draft.coordination.cloud_model"><option v-for="id in draft.dashscope_models" :key="id" :value="id">{{id}}</option></select></label>
                    <p v-if="draft.coordination.mode === 'cloud'">由 {{ draft.coordination.cloud_model }} 推理，按用量计费。提问、历史和随附内容会发送到百炼。本机工具结果另行确认，拒绝外发不会撤销操作。此模式不需要运行 Ollama。</p>
                    <p v-else-if="adaptive">本机无法胜任时可使用 {{ draft.coordination.cloud_model }}，确认后按量计费。拒绝后停止本轮。</p>
                    <p v-else>本地分工后可由 {{ draft.coordination.cloud_model }} 复核。只在确认后发送预览内容，按用量计费。拒绝后继续本地汇总。</p>
                    <p v-if="!draft.connections.find(c=>c.id===draft.coordination.cloud_connection)?.has_key">请先保存有效的百炼密钥。</p>
                  </template>
                </article>
                <article v-if="draft.budget" class="module-card">
                  <h4>费用上限</h4><p>按百炼北京地域公开价计算模型、搜索与文档检索（嵌入）费用；生图、生视频为估算价。每轮上限用于 Agent；每日上限计入当天的全部费用：Agent、聊天、文档检索以及图片和视频创作。达到上限后不再发出付费请求。0 表示不限制。</p>
                  <label>每轮上限（元）<input type="number" min="0" max="100000" step="0.5" v-model.number="draft.budget.turn_cost_cap" /></label>
                  <label>每日上限（元）<input type="number" min="0" max="100000" step="1" v-model.number="draft.budget.daily_cost_cap" /></label>
                </article>
                <p>更换嵌入连接或模型后会清空内存索引，下次文档问答自动重建；原文文件不删除。Agent 纯端可直接检索公开网页，云端＋本地可用百炼联网工具和媒体生成。普通聊天的联网搜索仅在百炼聊天可用。</p>
              </template>
              <template v-if="tab==='identity'">
                <h3>角色与头像</h3><label>你的昵称<input v-model="draft.appearance.user_name" maxlength="100" /></label><label>助手显示名称<input v-model="draft.appearance.assistant_name" maxlength="100" /></label>
                <label>头像形状<select v-model="draft.appearance.avatar_shape"><option value="circle">圆形</option><option value="rounded">圆角方形</option></select></label>
                <AvatarPicker v-model="draft.appearance.user_avatar" fallback="/avatars/dania.png" label="你的头像" @busy-change="busy=$event" :shape="draft.appearance.avatar_shape" />
                <AvatarPicker v-model="draft.appearance.assistant_avatar" fallback="/avatars/Castorice.gif" label="助手头像" @busy-change="busy=$event" :shape="draft.appearance.avatar_shape" />
                <p>支持 PNG、JPG/JPEG、WebP、GIF，最多 10 MB。静态头像可裁剪，动画保留原文件。保存设置后生效。</p>
                <label>角色设定<textarea v-model="draft.appearance.system_prompt" rows="6" maxlength="8000" placeholder="留空使用默认设定：遐蝶（Castorice），中立客观地回答" /></label><p>用于聊天与文档回答；显示名称本身不会改变模型角色。</p><button @click="draft.appearance.system_prompt=''">恢复默认角色设定</button>
              </template>
              <template v-if="tab==='appearance'">
                <h3>背景与外观</h3><label>背景模式<select v-model="draft.appearance.background_mode"><option value="default">默认视频</option><option value="video">自定义视频</option><option value="image">自定义图片</option><option value="color">纯色</option><option value="gradient">渐变</option></select></label>
                <label v-if="['video','image'].includes(draft.appearance.background_mode)">选择背景文件<input type="file" :accept="draft.appearance.background_mode==='video'?'.mp4,.webm':'.png,.jpg,.jpeg,.webp,.gif'" @change="uploadBackground" /></label>
                <p v-if="draft.appearance.background_asset">已保存背景文件：{{draft.appearance.background_asset.split('/').pop()}} <button @click="draft.appearance.background_asset='';draft.appearance.background_mode='default'">恢复默认背景</button></p>
                <label>背景颜色<input type="color" v-model="draft.appearance.background_color" /></label><label>画面适配<select v-model="draft.appearance.background_fit"><option value="cover">填满并裁剪</option><option value="contain">完整显示</option></select></label>
                <label>遮罩亮度 {{Math.round(draft.appearance.background_dim*100)}}%<input type="range" min="0" max=".85" step=".01" v-model.number="draft.appearance.background_dim" /></label><label>背景模糊 {{draft.appearance.background_blur}}px<input type="range" min="0" max="20" v-model.number="draft.appearance.background_blur" /></label>
                <label><input type="checkbox" v-model="draft.appearance.pause_hidden" />窗口隐藏时暂停视频</label><label><input type="checkbox" v-model="draft.appearance.reduce_motion" />减少动画并暂停视频</label>
                <label>聊天字号 {{draft.appearance.font_size}}px<input type="range" min="12" max="24" v-model.number="draft.appearance.font_size" /></label>
                <label><input type="checkbox" v-model="draft.appearance.music_enabled" />允许背景音乐</label><label>音乐音量 {{Math.round(draft.appearance.music_volume*100)}}%<input type="range" min="0" max="1" step=".01" v-model.number="draft.appearance.music_volume" /></label>
                <label>发送快捷键<select v-model="draft.appearance.send_key"><option value="enter">Enter 发送，Shift+Enter 换行</option><option value="ctrl-enter">Ctrl/⌘+Enter 发送，Enter 换行</option></select></label>
                <p>视频静音循环播放；MP4、WebM 最大 200 MB，实际编码不兼容时会显示错误。背景保存在应用数据目录。标题大小与位置不随聊天字号改变。</p><slot name="general" />
              </template>
              <template v-if="tab==='parameters'"><h3>功能默认参数</h3><p>以下参数沿用原有自动保存机制，修改即保存；连接、模型与头像使用底部“保存设置”。生成中参数不可修改。</p><slot name="parameters" /></template>
              <MdLinkSettings v-if="tab==='md'" />
              <ClientSettings v-if="tab==='clients'" />
              <TeamSettings v-if="tab==='team'" />
              <McpSettings v-if="tab==='mcp' && draft.mcp" v-model="draft.mcp" v-model:custom="draft.mcp_custom" :offline="draft.coordination?.offline" @editing="editingMcp=$event" />
              <SkillSettings v-if="tab==='skills'" v-model="draft.disabled_skills" />
              <template v-if="tab==='data'">
                <h3>数据与隐私</h3><p>所有连接都由你指定；本地失败不会自动转云端。配置云端模型后，对应功能的数据会发送至该连接。</p><button @click="diagnose">刷新运行状态</button><pre v-if="diagnostics">{{diagnostics}}</pre>
                <h4>桌面应用与文件夹授权<span v-if="draft.desktop_grants?.length" class="folder-count">（{{draft.desktop_grants.length}} 个）</span></h4>
                <p>在确认卡上选择“始终允许”后，明确要求打开同一目标时可跳过确认。目标有歧义或发生变化时会重新询问。打开文件夹不会授予读取权限。移除后请点击“保存设置”。</p>
                <ul v-if="draft.desktop_grants?.length" class="folder-list">
                  <li v-for="grant in draft.desktop_grants" :key="grant.id">
                    <code>{{ grant.kind === 'folder' ? '打开文件夹' : '启动应用' }} · {{ grant.name }}<br>{{ grant.location }}</code>
                    <button :aria-label="'撤销授权 ' + grant.name" @click="revokeDesktop(grant.id)">移除</button>
                  </li>
                </ul>
                <p v-else>尚未保存桌面授权。</p>
                <h4>Agent 无需询问即可读取的文件夹<span v-if="draft.folders?.length" class="folder-count">（{{draft.folders.length}} 个）</span></h4>
                <p>Agent 可以直接列出并读取这些文件夹及其子文件夹中的文件。要读取其他位置时，Agent 会先请你确认：选择“始终允许”会把那个文件夹加入这个列表，选择“仅本次会话允许”只在当前对话中有效。Agent 不能修改、移动或删除文件；.env、.ssh、私钥、AppData 等可能含有密钥的位置会被跳过。Agent 使用百炼模型时，读到的文件内容会发送到百炼；使用本机 Ollama 模型时只在本机处理。添加或移除后请点击“保存设置”。</p>
                <input v-if="(draft.folders?.length ?? 0) > 8" v-model="folderFilter" class="folder-filter" aria-label="筛选已授权的文件夹" placeholder="筛选：输入路径中的任意部分" />
                <ul v-if="shownFolders.length" class="folder-list"><li v-for="folder in shownFolders" :key="folder"><code>{{folder}}</code><button :aria-label="`取消授权 ${folder}`" @click="removeFolder(folder)">移除</button></li></ul>
                <p v-else-if="draft.folders?.length">没有路径包含“{{folderFilter.trim()}}”的文件夹。</p>
                <p v-else>尚未授权文件夹：Agent 读取本机上的任何文件夹或文件前，都会先请你确认。</p>
                <div class="button-row folder-add"><input v-model="newFolder" aria-label="要授权的文件夹路径" placeholder="例如 D:\资料" @keydown.enter.prevent="grantFolder(newFolder)" /><button :disabled="!newFolder.trim()" @click="grantFolder(newFolder)">添加</button><button v-if="desktop?.pickFolder" @click="browseFolder">浏览…</button></div>
                <h4>备份与恢复</h4><p>导出不包含 API Key、原始上传文件及自定义媒体文件。恢复媒体仍需保留原数据目录。历史记录存储于当前应用浏览器数据中；Agent 的每轮对话、步骤与审批另存于数据目录的 castorice.db。</p>
                <div class="button-row"><button @click="exportData">导出设置与聊天记录</button><label>导入备份<input type="file" accept="application/json,.json" @change="importData" /></label><button @click="clearIndex">清空内存检索索引</button></div>
                <p>清空聊天记录会刷新页面，请先停止生成并导出备份。</p><button :disabled="disabled" @click="clearHistory">清空聊天记录</button>
              </template>
              <template v-if="tab==='about'"><h3>关于与诊断</h3><p>本次设置升级处于开发验证阶段，尚未生成新安装包。</p><p>已有能力：百炼聊天与工具、Agent（百炼或本机 Ollama 模型）与本机工具（文档检索、图片文字识别、图表）、图片与视频接口、Ollama 聊天与嵌入、兼容聊天与嵌入接口。</p><p>暂未开放：Codex 执行、其他服务商生图视频、自动更新、托盘。不会用无效开关代替这些能力。</p><button @click="diagnose">检查后台</button><div v-if="desktop" class="button-row"><button @click="desktop.openData()">打开数据目录</button><button @click="desktop.openLogs()">查看后台日志</button><button @click="desktop.resetWindow()">恢复默认窗口大小</button><button @click="restartDesktop">重启桌面应用</button></div><p v-else>浏览器开发版不提供本机目录与窗口操作。桌面开发版已接入对应入口，窗口位置与大小自动记忆。</p><pre v-if="diagnostics">{{diagnostics}}</pre></template>
            </fieldset>
          </div>
        </div>
        <footer v-if="tab==='clients'"><span>配对与权限在本页单独保存。旧版 Studio 密钥仍在「Studio 接入」管理。</span></footer>
        <footer v-else-if="tab==='team'"><span>头像更换后立即生效。显示名需单独保存，角色 ID 保持不变。</span></footer>
        <footer v-else-if="tab==='md'"><span>此页的接入设置独立保存。切换页面后不再显示新密钥。</span></footer>
        <footer v-else><span v-if="disabled">有任务正在进行，停止或完成后可修改设置。</span><span v-else-if="editingMcp">请先应用工具选择或取消编辑。</span><span v-else>密钥仅用于服务认证，不进入对话内容或导出文件。</span><button :disabled="busy || editingMcp" @click="load">重新载入</button><button :disabled="busy || disabled || !draft || editingMcp" @click="save">{{busy?'处理中…':'保存设置'}}</button></footer>
      </section>
    </div>
  </Teleport>
</template>
<script setup>
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import AvatarPicker from './AvatarPicker.vue'
import { capabilities, refreshCapabilities } from '../composables/useAgentCapabilities.js'
import { application, connectionAllowed, defaultAppearance, loadApplicationSettings, pickModel, refreshModels, saveApplicationSettings, settingsRequest, suitableModels } from '../composables/useApplicationSettings.js'
import { clientLabel } from '../utils/mdLink.js'
import { addFolder, filterFolders } from '../utils/folders.js'
const MdLinkSettings = defineAsyncComponent(() => import('./MdLinkSettings.vue'))
const ClientSettings = defineAsyncComponent(() => import('./ClientSettings.vue'))
const TeamSettings = defineAsyncComponent(() => import('./TeamSettings.vue'))
const McpSettings = defineAsyncComponent(() => import('./McpSettings.vue'))
const SkillSettings = defineAsyncComponent(() => import('./SkillSettings.vue'))
const props = defineProps({ disabled: Boolean, initialTab: { type: String, default: 'connections' }, proposalId: String })
const emit = defineEmits(['close'])
const editingMcp = ref(false)
const adaptive = computed(() => draft.value?.coordination?.mode === 'hybrid'
  && draft.value.coordination.hybrid_strategy === 'adaptive' && !draft.value.coordination.offline)
const runtimeInfo = computed(() => capabilities.data?.execution?.strategy === 'adaptive' ? capabilities.data.execution : null)
async function recheck() {
  await refreshCapabilities('zh-CN', fetch, true)
  notice.value = runtimeInfo.value ? '已更新本机能力，不启动模型。' : '请先保存智能调度配置再检测。'
}
const draft = ref(null), dialog = ref(null), busy = ref(false), error = ref(''), notice = ref(''), tab = ref(props.initialTab), showKey = ref({}), diagnostics = ref('')
const tabs = [['connections','连接与 API'],['models','模型与功能'],['team','Agent 团队'],['skills','技能库'],['mcp','MCP 工具'],['clients','应用接入'],['md','Studio 接入'],['identity','角色与头像'],['appearance','背景与外观'],['parameters','功能参数'],['data','数据与隐私'],['about','关于与诊断']]
const modules = [['chat','普通聊天','本地与云端可切换。'],['vision','图片理解','需要视觉模型；OCR 模式跟随普通聊天。'],['document','文档回答','阅读检索片段并回答，不等同于嵌入模型。'],['embedding','文档检索','使用专用嵌入模型；索引与查询始终使用同一配置。'],['agent','Agent','此处保留本机模型供纯端、离线和混合模式使用。下方 Agent 智能协作可选百炼或面壁云端，无需安装 Ollama。'],['web_search','联网搜索','云端＋本地的常规搜索和网页读取使用此百炼模型，按用量计费。纯端公开搜索和 B 站视频直连不调用此模型。'],['image','图片生成','当前仅适配百炼原生图片接口，参数需与模型兼容。'],['video','视频生成','当前仅适配百炼视频接口；不会通过连接测试生成视频。']]
const clone = value => JSON.parse(JSON.stringify(value))
const desktop = window.castoriceDesktop
const newFolder = ref(''), folderFilter = ref('')
const shownFolders = computed(() => filterFolders(draft.value?.folders ?? [], folderFilter.value))
function removeFolder(folder) { draft.value.folders = draft.value.folders.filter(item => item !== folder) }
function revokeDesktop(id) { draft.value.desktop_grants = draft.value.desktop_grants.filter(item => item.id !== id) }
const previousFocus = document.activeElement
function close() { if (busy.value) return; if (draft.value && JSON.stringify(draft.value) !== JSON.stringify(application.config) && !confirm('放弃尚未保存的连接、头像和外观设置？')) return; emit('close') }
function trapFocus(event) { const elements = [...dialog.value.querySelectorAll('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled)')].filter(el => el.offsetParent !== null); const first=elements[0],last=elements.at(-1); if (event.shiftKey && (document.activeElement===first || document.activeElement===dialog.value)) { event.preventDefault();last?.focus() } else if (!event.shiftKey && document.activeElement===last) { event.preventDefault();first?.focus() } }
async function load() {
  error.value=''; await loadApplicationSettings()
  if (!application.config) { error.value=application.error; return }
  draft.value=clone(application.config)
  // Local connections list their installed models, so the model menus can show them.
  for (const id of new Set(Object.values(draft.value.modules).map(route => route.connection))) if (isOllama(id)) refreshModels(id).catch(() => {})
}
async function save() { if(props.disabled)return; busy.value=true;error.value='';notice.value='';try { draft.value=clone(await saveApplicationSettings(draft.value));notice.value='设置已保存，后续请求使用新配置。' } catch(e){error.value=e.message} finally{busy.value=false} }
async function verifyModelBest() {
  if (!confirm('向面壁发送一条固定的工具能力测试，不含个人资料。模型可能消耗积分，是否已核对当前价格并继续？')) return
  await save()
  if (error.value || props.disabled) return
  busy.value=true
  notice.value=''
  try {
    const result = await settingsRequest('/modelbest/probe', {method:'POST',
      headers:{'Content-Type':'application/json','X-Castorice-Settings':'1'},
      body:JSON.stringify({revision:draft.value.revision,model:draft.value.coordination.modelbest_model})})
    notice.value=result.tools_verified ? '面壁工具调用验证通过。' : '未收到有效的工具调用，仍可进行普通对话。'
  } catch(e) { error.value=e.message }
  finally {
    await loadApplicationSettings()
    draft.value=clone(application.config)
    busy.value=false
  }
}
function eligible(module) { return draft.value.connections.filter(c => connectionAllowed(module, c)) }
function isOllama(id) { return draft.value.connections.find(c => c.id===id)?.provider==='ollama' }
function modelChoices(module) { return suitableModels(module, application.models[draft.value.modules[module].connection] || []) }
function modelListed(module) { return modelChoices(module).some(model => model.id === draft.value.modules[module].model) }
// Moving a module to another connection reads that connection's models and picks one that suits the module.
async function connectionChanged(module) {
  const route = draft.value.modules[module], connection = route.connection
  if (connection === 'modelbest_cn') { route.model = draft.value.modelbest.vision[0]; return }
  error.value = ''
  if (!application.config?.connections.some(c => c.id === connection)) { route.model = ''; error.value = '请先保存新连接，再为功能选择它的模型'; return }
  let models
  try { models = (await refreshModels(connection)).models } catch (e) { if (route.connection === connection) { route.model = ''; error.value = e.message } return }
  if (route.connection !== connection) return
  route.model = pickModel(module, models, route.model, application.config.default_models?.[module])
  if (!route.model) error.value = '这个连接没有适合该功能的模型' + (module === 'agent' ? '（Agent 需要支持工具调用的模型）' : '')
}
function providerChanged(c) { c.base_url=c.provider==='ollama'?'http://127.0.0.1:11434':c.provider==='dashscope'?'https://dashscope.aliyuncs.com/compatible-mode/v1':'';c.api_key='';c.clear_key=true }
function addConnection() { draft.value.connections.push({id:crypto.randomUUID(),name:'新连接',provider:'compatible',base_url:'',has_key:false,api_key:''}) }
function removeConnection(c) { if(Object.values(draft.value.modules).some(r=>r.connection===c.id)){error.value='请先将使用此连接的功能分配到其他连接，再删除。';return} draft.value.connections=draft.value.connections.filter(item=>item.id!==c.id) }
async function test(c) { await save(); if(error.value)return; try { const result=await refreshModels(c.id);notice.value=`连接成功，读取 ${result.models.length} 个模型，用时 ${result.latency_ms} ms；未发起生成请求。` }catch(e){error.value=e.message} }
async function listModels(module) { if(!application.config?.connections.some(c=>c.id===draft.value.modules[module].connection)){error.value='请先保存新连接';return} try{await refreshModels(draft.value.modules[module].connection);notice.value='模型列表已刷新；未列出的模型可手动输入 ID。'}catch(e){error.value=e.message} }
async function checkCapabilities(module) { try{const r=draft.value.modules[module];const result=await settingsRequest('/capabilities',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(r)});notice.value=`${result.capabilities.join('、') || '未报告能力'}。${result.note}`}catch(e){error.value=e.message} }
async function uploadBackground(event) { const file=event.target.files?.[0];event.target.value='';if(!file)return;if(file.size>200*1048576){error.value='背景文件不能超过 200 MB';return}busy.value=true;try{const form=new FormData();form.append('file',file);const result=await settingsRequest('/asset?kind=background',{method:'POST',body:form});draft.value.appearance.background_asset=result.url;draft.value.appearance.background_mode=result.type;notice.value='媒体已保存，请保存设置以应用背景。'}catch(e){error.value=e.message}finally{busy.value=false} }
async function diagnose(){try{diagnostics.value=JSON.stringify(await settingsRequest('/diagnostics'),null,2)}catch(e){error.value=e.message} }
async function clearIndex(){try{notice.value=(await settingsRequest('/clear-index',{method:'POST'})).message}catch(e){error.value=e.message}}
// Granted folders take effect when the settings are saved; the backend checks that each one exists.
function grantFolder(input) { const result = addFolder(draft.value.folders ?? [], input); if (result.error) { error.value = result.error; return } draft.value.folders = result.folders; newFolder.value = ''; error.value = ''; notice.value = '已添加，点击“保存设置”后生效。' }
async function browseFolder() { try { const folder = await desktop.pickFolder(); if (folder) grantFolder(folder) } catch (e) { error.value = e.message } }
function restartDesktop(){if(confirm('重启会停止当前任务。确定重启？'))desktop.restart()}
function download(value,name){const url=URL.createObjectURL(new Blob([JSON.stringify(value,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}
function exportData(){try{const storage={};for(let i=0;i<localStorage.length;i++){const key=localStorage.key(i);if(key.startsWith('castorice_'))storage[key]=localStorage.getItem(key)}download({format:'castorice-backup-v1',settings:application.config,storage},'Castorice-backup.json')}catch(e){error.value='备份失败：'+e.message} }
async function importData(event){const file=event.target.files?.[0];event.target.value='';if(!file)return;try{if(file.size>20*1048576)throw new Error('备份不能超过 20 MB');const data=JSON.parse(await file.text());if(data.format!=='castorice-backup-v1'||!data.settings||!data.storage)throw new Error('不是有效的 Castorice 备份');if(!confirm('导入会覆盖同名聊天记录和设置。密钥不会从备份恢复，是否继续？'))return;const incoming=clone(data.settings);incoming.revision=application.config.revision;for(const c of incoming.connections){delete c.api_key;delete c.secret;delete c.clear_key}await saveApplicationSettings(incoming);for(const [key,value]of Object.entries(data.storage)){if(key.startsWith('castorice_')&&typeof value==='string')localStorage.setItem(key,value)}location.reload()}catch(e){error.value='导入失败：'+e.message} }
function clearHistory(){if(!confirm('确定清空当前应用中所有聊天和生成历史？此操作无法撤销。'))return;for(const key of Object.keys(localStorage))if(key.startsWith('castorice_')&&!['castorice_preferences_v1','castorice_font','castorice_lang'].includes(key))localStorage.removeItem(key);location.reload()}
async function previewSetup() {
  if (!props.proposalId || !draft.value) return
  try {
    const result = await settingsRequest('/setup/' + props.proposalId, {
      cache:'no-store', headers:{'X-Castorice-Settings':'1'} })
    const { mode, provider } = result.proposal
    const label = {local:'纯端',offline:'完全离线',hybrid:'智能调度',cloud:'百炼云端',modelbest:'面壁云端'}[mode]
    const service = provider === 'modelbest' ? ' · 面壁智能' : provider === 'dashscope' ? ' · 阿里云百炼' : ''
    if (!label || !confirm(clientLabel(result.client_id) + ' 建议使用“' + label + service +
        '”。这会影响所有共享中枢的应用。云端请求可能计费。将建议载入草稿？仍需手动保存。')) return
    const policy = draft.value.coordination
    policy.offline = mode === 'offline'
    if (!policy.offline) policy.mode = mode
    if (mode === 'hybrid') {
      policy.hybrid_strategy = 'adaptive'
      policy.hybrid_provider = provider
    }
    notice.value = '已载入 ' + clientLabel(result.client_id) + ' 的建议。请检查模型和费用，点击保存设置后才会生效。'
  } catch(e) { error.value = e.message }
}
onMounted(async()=>{document.body.style.overflow='hidden';await load();await previewSetup();await nextTick();dialog.value?.focus()})
onBeforeUnmount(()=>{document.body.style.overflow='';previousFocus?.focus?.()})
</script>
<style scoped>
.settings-backdrop{position:fixed;inset:0;background:#080512b8;backdrop-filter:blur(10px);z-index:200000;display:flex;align-items:center;justify-content:center;padding:24px}.application-settings{width:min(100%,1060px);height:min(90vh,850px);background:#171224;color:#eee8fb;border:1px solid #67517e;border-radius:22px;box-shadow:0 25px 100px #0008;display:flex;flex-direction:column;overflow:hidden;font:14px/1.6 system-ui,sans-serif}.application-settings header{display:flex;align-items:center;justify-content:space-between;padding:16px 24px;border-bottom:1px solid #473651}.application-settings h2{margin:0;font-size:23px}.application-settings p{color:#baadc9;margin:6px 0 14px}.settings-layout{display:flex;min-height:0;flex:1}.settings-layout nav{width:160px;padding:14px;flex-shrink:0;border-right:1px solid #473651;overflow:auto}.settings-layout nav button{display:block;width:100%;text-align:left;margin-bottom:8px}.selected{background:#76538f!important}.settings-body{flex:1;overflow:auto;padding:20px 28px;min-width:0}.application-settings fieldset{border:0;margin:0;padding:0;min-width:0}.application-settings label{display:block;margin:12px 0}.application-settings input:not([type=checkbox]):not([type=range]):not([type=color]),.application-settings select,.application-settings textarea{display:block;width:100%;box-sizing:border-box;margin-top:6px;background:#100c1d;color:#f4edff;border:1px solid #62516f;border-radius:9px;padding:10px;font:inherit}.application-settings input[type=range]{display:block;width:100%}.application-settings input[type=color]{margin-left:12px}.application-settings button{background:#30223f;color:#eee8fb;border:1px solid #685178;border-radius:9px;padding:8px 12px;cursor:pointer}.application-settings button:disabled,.application-settings fieldset:disabled{opacity:.6}.application-settings :focus-visible{outline:2px solid #cca3fc;outline-offset:3px}.connection-card,.module-card{padding:14px 18px;margin:14px 0;background:#21192f;border:1px solid #493752;border-radius:14px}.button-row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}footer{padding:14px 24px;border-top:1px solid #473651;display:flex;gap:10px;align-items:center}footer span{margin-right:auto;color:#c2b4cd;font-size:12px}.settings-error{color:#ffb6bf!important}.settings-notice{color:#aee7d5!important}pre{white-space:pre-wrap;word-break:break-all;background:#100c1d;padding:14px;border-radius:10px}h3{font-size:19px;margin:0 0 15px}h4{margin:0 0 8px;font-size:15px}.folder-list{list-style:none;padding:0;margin:0 0 10px}.folder-list li{display:flex;gap:10px;align-items:center;justify-content:space-between;padding:6px 6px 6px 12px;margin:6px 0;background:#21192f;border:1px solid #493752;border-radius:9px}.folder-list code{word-break:break-all}.folder-count{font-weight:normal;color:#baadc9}.application-settings input.folder-filter{margin:0 0 8px!important}.folder-add{margin-bottom:18px}.folder-add input{flex:1;min-width:220px;width:auto!important;margin-top:0!important}@media(max-width:700px){.settings-backdrop{padding:4px}.application-settings{height:96vh}.settings-layout nav{width:95px;padding:8px}.settings-body{padding:15px}.application-settings header,footer{padding:12px}footer span{display:none}}
</style>
