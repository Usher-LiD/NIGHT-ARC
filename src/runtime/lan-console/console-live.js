'use strict';
const el=id=>document.getElementById(id);
const titles={status:'当前状态',picture:'画面处理',system:'系统设置'};
const VPP_MODE_HINTS={
  auto:'非加密 ≤30p 电影走 Mali 97³ (≤25p) / 81³ 精算；高帧率 50/60p、HDCP 加密、HLG 等自动切换 VPP 硬件低延迟处理',
  auto_allm:'除自动兜底外，识别主机/PC 游戏 ALLM 信号时自动切入 ~8ms VPP 超低延迟模式',
  force:'所有格式强制走 VPP 硬件引擎，零 GPU 负载、超低延迟'
};
const MAPPED_ROUTES=new Set(['81³ 映射','97³ RPU 映射','81³ RPU 映射','VPP 映射','VPP RPU 映射','逐帧映射']);
let tab='status', section='网络';
let state=null, system=null, pending=null, busy=false, refreshId=0, systemAt=0;
let selectedLutSlot=null, userPickedLutSlot=false;
let scopeSnap=null, frozenHist=null;
async function api(path,body){
  const options={headers:{},cache:'no-store'};
  if(body){options.method='POST';options.headers['Content-Type']='application/json';options.body=JSON.stringify(body)}
  const response=await fetch('/api/'+path,options);
  const data=await response.json();if(!response.ok)throw Error(data.error||'设备没有响应');return data;
}
let locale='zh-CN', catalog={}, phrases=null;
function tr(s){
  if(locale!=='en'||typeof s!=='string'||!phrases)return s;
  return catalog[s]??s.replace(phrases,m=>catalog[m]);
}
const fixed=[];
const walker=document.createTreeWalker(document.documentElement,NodeFilter.SHOW_TEXT);
while(walker.nextNode()){
  const n=walker.currentNode;
  if(n.parentElement.tagName!=='SCRIPT'&&/[一-龥]/.test(n.data))fixed.push([n,n.data]);
}
const aria=[...document.querySelectorAll('[aria-label]')].map(n=>[n,n.getAttribute('aria-label')]);
function applyLanguage(next){
  const changed=locale!==next;
  locale=next;document.documentElement.lang=locale;
  for(const [node,source] of fixed)node.data=tr(source);
  for(const [node,source] of aria)node.setAttribute('aria-label',tr(source));
  for(const b of el('sysnav').children)b.textContent=tr(b.dataset.section);
  label('title',titles[tab]);
  if(changed){message('');systemAt=0;if(scopeSnap)renderScopes()}
  return changed;
}
function message(s){el('notice').textContent=tr(s)}
el('incidentMark').onclick=async()=>{
  const b=el('incidentMark');b.disabled=true;
  try{
    const r=await api('action',{action:'diagnostic-mark',value:el('incidentNote').value,clientTime:new Date().toISOString()});
    el('incidentReceipt').textContent=tr('问题编号')+' '+r.id+' · '+new Date(r.utc).toLocaleTimeString(locale)+(r.recording?'':' · '+tr('后台记录暂不可用'));
    el('incidentNote').value='';
  }catch(e){el('incidentReceipt').textContent=e.message}
  finally{b.disabled=false}
};
el('diagnosticDownload').onclick=async()=>{
  const b=el('diagnosticDownload');b.disabled=true;
  try{
    const r=await fetch('/api/diagnostics/download',{cache:'no-store'});
    if(!r.ok)throw Error((await r.json()).error||r.statusText);
    const url=URL.createObjectURL(await r.blob()),a=document.createElement('a');
    a.href=url;a.download=r.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1]||'NAC-diagnostics.zip';
    a.click();setTimeout(()=>URL.revokeObjectURL(url),30000);
  }catch(e){el('incidentReceipt').textContent=e.message}
  finally{b.disabled=false}
};
function label(id,s){el(id).textContent=tr(s)||'—'}
function button(name,click){const b=document.createElement('button');b.textContent=tr(name);b.onclick=click;return b}
function row(name,value,...actions){
  const r=document.createElement('div'),info=document.createElement('div'),h=document.createElement('h3'),p=document.createElement('p'),buttons=document.createElement('div');
  r.className='row';buttons.className='actions';h.textContent=tr(name);p.textContent=tr(value);info.append(h,p);buttons.append(...actions);r.append(info,buttons);el('sysbody').append(r);return h;
}
function ask(title,text,fn,password=false,deviceName=''){
  pending=fn;el('modalTitle').textContent=tr(title)+(deviceName?' '+deviceName:'');label('modalText',text);el('passLabel').hidden=!password;el('pass').value='';el('modal').returnValue='';el('modal').showModal();
}
el('modal').onclose=()=>{const f=pending,p=el('pass').value;pending=null;el('pass').value='';if(el('modal').returnValue==='ok'&&f)f(p)};
async function action(name,value,extra={}){
  if(busy)return;busy=true;refreshId++;el('console').inert=true;message('正在执行…');
  try{const result=await api('action',{action:name,value,...extra});message(result.message||'操作已提交');systemAt=0}
  catch(e){message(e.message)}
  finally{busy=false;el('console').inert=false;await refresh()}
}
function navigate(name){tab=name;message('');for(const k in titles)el(k).hidden=k!==tab;
  document.querySelectorAll('nav button').forEach(b=>{if(b.dataset.tab===tab)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current')});
  label('title',titles[tab]);if(state)draw();if(scopeSnap)renderScopes();refresh();
}
document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>navigate(b.dataset.tab));
for(const name of ['网络','连接','蓝牙','服务','语言','重启']){
  const b=button(name,()=>{section=name;systemAt=0;drawSystem();refresh()});b.dataset.section=name;el('sysnav').append(b);
}
function drawSystem(){
  for(const b of el('sysnav').children)b.setAttribute('aria-pressed',String(b.dataset.section===section));
  el('sysbody').replaceChildren();
  if(section==='语言'){
    for(const [code,name] of [['zh-CN','简体中文'],['en','English']]){
      const b=button(name,()=>action('language',code));b.setAttribute('aria-pressed',String(code===locale));
      el('sysbody').append(b);
    }
    return;
  }
  if(!system){row('读取设备设置','正在连接…');return}
  const flip=(key,title,on)=>button(on?'关闭':'开启',()=>ask(title,'操作可能中断当前连接。',()=>action(key,!on)));
  if(section==='网络'){
    for(const [key,name] of [['wifi','Wi-Fi'],['ethernet','有线网络']])if(key in system.technologies)row(name,system.technologies[key]?'开启':'关闭',flip(key,name,system.technologies[key]));
    row('本机地址',(system.addresses.match(/inet [\d.]+/g)||[]).map(x=>x.slice(5)).join(' · '));
  }else if(section==='连接'){
    row('可用网络','',button('扫描 Wi-Fi',()=>action('scan-wifi')));
    for(const [name,id,active,known] of system.networks)row(name,active?'已连接':known?'已保存':'可连接',
      button(active?'断开':'连接',()=>ask(active?'断开网络':'连接网络','网络变更后可能需要用新地址重新打开控制台。',
        p=>action(active?'disconnect-wifi':'connect-wifi',id,{password:p}),!active&&!known&&id.startsWith('wifi_')&&!id.endsWith('_none'),active?'':name))).textContent=name;
  }else if(section==='蓝牙'){
    row('蓝牙电源',system.bluetooth?'开启':'关闭',flip('bluetooth','蓝牙电源',system.bluetooth));
    if(system.bluetooth)row('附近设备','让遥控器进入配对模式后扫描',button('扫描设备',()=>action('scan-bt')));
    for(const [id,name] of system.devices)row(name,id,button('管理',async()=>{
      try{const info=await api('action',{action:'bt-info',value:id});
        el('sysbody').replaceChildren();row(name,info.connected?'已连接':info.paired?'已配对':'未配对',
          button(info.connected?'断开':info.paired?'重新连接':'配对并连接',()=>action(info.connected?'disconnect-bt':info.paired?'connect-bt':'pair',id)),
          button('移除',()=>ask('移除','下次需要重新配对。',()=>action('remove-bt',id),false,name)),button('返回',drawSystem)).textContent=name;
      }catch(e){message(e.message)}
    })).textContent=name;
  }else if(section==='服务')row('SSH',system.ssh?'开启':'关闭',flip('ssh','更改 SSH 服务',system.ssh));
  else row('重启 NIGHT ARC','整机重启将暂时中断 HDMI 和网页连接。',button('重启设备',()=>ask('重启 NIGHT ARC？','确认后设备将立即重启。',()=>action('reboot'))));
}
function drawEdidTest(test){
  const phase=test?.phase, active=phase==='on'?test.profile:null;
  const plusOn=Boolean(test?.hdr10plus?.enabled);
  for(const key of ['hdr10','hdr10plus']){
    const item=test?.[key],sel=el(key);
    if(!sel)continue;
    sel.disabled=item?.capability!=='available';
    if(document.activeElement!==sel||sel.disabled)sel.value=item?.enabled?'on':'off';
    let st='等待EDID';
    if(item?.capability==='native')st='显示设备已支持';
    else if(item?.capability==='available'){
      if(item.enabled){
        st=key==='hdr10plus'?'向播放器声明 HDR10+ 及基础 HDR10':'向播放器声明基础 HDR10';
      }else if(key==='hdr10'&&plusOn){
        st='由 HDR10+ 注入同时声明';
      }else{
        st='跟随显示设备';
      }
    }
    label(key+'State',st);
  }
  const dvSel=el('dvEdid'), resetBtn=el('edidReset');
  const dvOn=active==='ll422'||active==='tvled';
  const dvOffPhase=phase==='off'||(phase==='on'&&active==='off');
  const dvAvailable=dvOffPhase&&(test?.manual422==='available'||test?.manual422==='native');
  dvSel.disabled=!dvOn&&!dvAvailable;
  if(document.activeElement!==dvSel||dvSel.disabled)dvSel.value=dvOn?active:'off';
  const needReset=phase==='recover'||(phase==='on'&&active!=='ll422'&&active!=='tvled'&&active!=='off');
  resetBtn.hidden=!needReset;
  resetBtn.disabled=!needReset;
  const reason={native:'注入目标：TV-LED V2 内嵌 RPU（推荐）或保持原生 LLDV',
    available:'注入目标：TV-LED V2（内嵌 RPU）或 LLDV 4:2:2 12-bit · 峰值约 9,434 nit',unknown:'等待识别显示设备和输入口 EDID'};
  let dvStateText='等待设备';
  if(active==='tvled')dvStateText=test?.dvfixActive?'已开启 TV-LED · 检测到上游 4:2:2 损毁，本会话已自愈降级 LLDV':'已开启 · TV-LED V2 内嵌 RPU · 两档 EDID 已回读';
  else if(active==='ll422')dvStateText='已开启 · LLDV 4:2:2 12-bit · 两档 EDID 已回读';
  else if(phase==='on'&&active!=='off')dvStateText='旧测试档已开启，请先恢复原 EDID';
  else if(phase==='recover')dvStateText='有未完成的切换，请恢复原设置';
  else if(dvOffPhase)dvStateText=reason[test?.manual422]||reason.unknown;
  label('dvEdidState',dvStateText);
  el('dvRx').hidden=!test?.rx;
  if(test?.rx)el('dvRx').textContent=tr('HDMI IN 实收')+' · '+tr(test.rx);
  if(typeof test?.bluray1080pHdrCompat==='boolean'){
    const compat=test.bluray1080pHdrCompat, bdSel=el('bdHdrCompat');
    bdSel.disabled=false;
    if(document.activeElement!==bdSel)bdSel.value=compat?'on':'off';
  }else if(!test){
    el('bdHdrCompat').disabled=true;
  }
}
function temperature(value){
  return Number.isFinite(value)?value+'°C':'—';
}
function drawUsage(usage){
  const gib=k=>Number.isFinite(usage?.[k])?(usage[k]/1048576).toFixed(2):'—';
  el('cpuLabel').textContent=`CPU (A73 ${temperature(usage?.a73_c)} / A53 ${temperature(usage?.a53_c)})`;
  el('gpuLabel').textContent=`GPU (${temperature(usage?.gpu_c)})`;
  el('memoryLabel').textContent=`${tr('内存')} (${gib('memory_available_kib')} / ${gib('memory_total_kib')} GiB)`;
  for(const key of ['cpu','gpu','memory']){
    const meter=el(key+'Meter'),v=usage?.[key];
    meter.value=Number.isFinite(v)?v:0;
    meter.hidden=!Number.isFinite(v);
    el(key+'Value').textContent=Number.isFinite(v)?v+'%':'—';
  }
}
function draw(){
  label('recorderState',state.diagnosticsRecording?'正在记录':'后台记录暂不可用');
  const s=state, sig=s.signal;label('inTiming',sig['HDMI 输入']);label('outTiming',sig['HDMI 输出']);
  el('cecLipSync').checked=s.cecLipSync===true;el('cecLipSync').disabled=typeof s.cecLipSync!=='boolean';
  label('cecLipSyncStatus',s.cecLipSyncStatus);
  const delayText=s.lipsyncDelay?.text||'—';
  label('statusDelay',delayText);label('pictureDelay',delayText);
  const compat=s.bluray1080pHdrCompat, bdSel=el('bdHdrCompat');
  bdSel.disabled=typeof compat!=='boolean';
  if(document.activeElement!==bdSel||bdSel.disabled)bdSel.value=compat===true?'on':'off';
  el('tvOsd').checked=s.panelVisible===true;el('tvOsd').disabled=typeof s.panelVisible!=='boolean';
  drawEdidTest(s.dvEdid);
  label('inFormat',[sig['输入格式'],sig['输入色域']].filter(Boolean).join(' · '));label('outFormat',[sig['输出格式'],sig['输出色域']].filter(Boolean).join(' · '));
  const route=s.route||'—';
  const vppActive=s.vpp_active===true;
  const mapped=route!=='原生直通'&&MAPPED_ROUTES.has(route);
  const inFmtStr=String(sig['输入格式']||'');
  const isTvledNow=inFmtStr.includes('TV-LED')||route==='97³ RPU 映射'||route==='81³ RPU 映射'||route==='VPP RPU 映射';
  label('route',route);
  el('route').dataset.engine=mapped?(vppActive?'vpp':'gpu'):'passthrough';
  label('processInfo',sig['输入分流']);
  label('hdcpStatus',s.hdcp||sig['HDCP 状态']||'—');
  el('allmBadge').hidden=s.allm!==true;
  el('genlockStatusRow').hidden=!vppActive;
  if(vppActive)label('genlockStatus',s.vpp_genlock_status||'—');
  const rpu=s.rpu||{};
  if(rpu.active){
    el('rpuStatusRow').hidden=false;
    const cm=rpu.cm_version||'CMv2.9';
    const l1=rpu.l1_peak_nits>0?` · L1 ${rpu.l1_peak_nits}/${rpu.l1_avg_nits||0} nit`:'';
    const l5=Array.isArray(rpu.l5_bars)&&rpu.l5_bars.some(x=>x>0)?` · L5 ${rpu.l5_bars.join(',')}`:'';
    el('rpuStatus').textContent=`${cm} (${rpu.tunnel_space||'IPT'})${l1}`;
    el('rpuStatusHint').textContent=`${rpu.trims_enabled?tr('调色师微调已启用'):tr('调色师微调已关闭')}${l5}`;
  }else if(rpu.dvfix_active){
    el('rpuStatusRow').hidden=false;
    label('rpuStatus','链路自愈已激活');
    label('rpuStatusHint','检测到上游 4:2:2 损毁，本会话已自动降级为 LLDV');
  }else{
    el('rpuStatusRow').hidden=true;
  }
  el('edid').replaceChildren();for(const [k,v] of Object.entries(s.edid)){const r=document.createElement('div'),a=document.createElement('dt'),b=document.createElement('dd');a.textContent=tr(k==='末端设备'?'显示设备':k);b.textContent=k==='末端设备'?v:tr(v);r.append(a,b);el('edid').append(r)}
  el('picture').querySelector('.grid>.panel:nth-child(2)>p').textContent=s.edid['末端设备']||tr('等待 EDID');
  const vppMode=s.vpp_mode||'auto';
  const vppModeControl=el('vppLowLatency'),vppModeChoices=s.options?.vpp_low_latency_mode;
  if(vppModeChoices){
    const items=Object.entries(vppModeChoices),stamp=locale+JSON.stringify(items);
    if(vppModeControl.dataset.stamp!==stamp){vppModeControl.replaceChildren(...items.map(([v,n])=>new Option(tr(n),v)));vppModeControl.dataset.stamp=stamp}
  }
  if(document.activeElement!==vppModeControl)vppModeControl.value=vppMode;
  const osdScopeCtrl=el('osd_scope_mode'),osdScopeChoices=s.options?.osd_scope_mode;
  if(osdScopeCtrl){
    if(osdScopeChoices){
      const items=Object.entries(osdScopeChoices),stamp=locale+JSON.stringify(items);
      if(osdScopeCtrl.dataset.stamp!==stamp){osdScopeCtrl.replaceChildren(...items.map(([v,n])=>new Option(tr(n),v)));osdScopeCtrl.dataset.stamp=stamp}
    }
    if(document.activeElement!==osdScopeCtrl)osdScopeCtrl.value=s.osd_scope_mode||'off';
  }
  el('vppModeHint').textContent=tr(VPP_MODE_HINTS[vppMode]||'');
  el('lldvDepthRow').hidden=vppActive;
  el('vppPanel').hidden=!vppActive;
  const effRange=s.effective_vpp_output_range||'sdr';
  const gamutLocked=vppActive&&effRange==='hdr10_peak';
  for(const key of ['default_mapping','lldv_depth','sdr_gamut']){
    const control=el(key),choices=s.options[key];
    if(key==='sdr_gamut'&&gamutLocked){
      const stamp=locale+'locked';
      if(control.dataset.stamp!==stamp){control.replaceChildren(new Option(tr('BT.2020（HDR10 固定）'),'bt2020_locked'));control.dataset.stamp=stamp}
      control.disabled=true;
      control.value='bt2020_locked';
      label('sdrGamutHint','HDR10 限峰模式固定使用 BT.2020 容器，切回 SDR 后恢复原色域选项');
    }else{
      if(choices){
        const items=Object.entries(choices),stamp=locale+'normal'+JSON.stringify(items);
        if(control.dataset.stamp!==stamp){control.replaceChildren(...items.map(([v,n])=>new Option(tr(n),v)));control.dataset.stamp=stamp}
      }
      control.disabled=!s.screen||!choices;
      const fallback=key==='default_mapping'?'passthrough':'auto';
      if(document.activeElement!==control||control.disabled)control.value=s.values[key]||fallback;
      if(key==='sdr_gamut')label('sdrGamutHint','观影中实时生效');
    }
  }
  el('dvRpuModeRow').hidden=!isTvledNow&&s.dvEdid?.profile!=='tvled';
  el('dvTrimsRow').hidden=!isTvledNow&&s.dvEdid?.profile!=='tvled';
  for(const rKey of ['dv_rpu_mode','dv_trims']){
    const rc=el(rKey),rChoices=s.options?.[rKey];
    if(rChoices){
      const items=Object.entries(rChoices),stamp=locale+JSON.stringify(items);
      if(rc.dataset.stamp!==stamp){rc.replaceChildren(...items.map(([v,n])=>new Option(tr(n),v)));rc.dataset.stamp=stamp}
    }
    rc.disabled=!s.screen||!rChoices;
    if(document.activeElement!==rc||rc.disabled)rc.value=s.values[rKey]||(rKey==='dv_rpu_mode'?'dv_ref':'on');
  }
  const pqOk=s.sink_hdr10_pq!==false;
  for(const [key,fallbackVal] of [['vpp_output_range',effRange],['vpp_highlight_color',s.vpp_highlight_color||'natural'],['vpp_adapt_speed',s.vpp_adapt_speed||'normal']]){
    const control=el(key),choices=s.options?.[key];
    if(key==='vpp_adapt_speed'&&isTvledNow){
      const stamp=locale+'rpu_locked';
      if(control.dataset.stamp!==stamp){control.replaceChildren(new Option(tr('由 RPU 帧级切镜接管'),'rpu_locked'));control.dataset.stamp=stamp}
      control.disabled=true;
      control.value='rpu_locked';
      continue;
    }
    if(choices){
      const items=Object.entries(choices),stamp=locale+JSON.stringify(items);
      if(control.dataset.stamp!==stamp){control.replaceChildren(...items.map(([v,n])=>new Option(tr(n),v)));control.dataset.stamp=stamp}
    }
    if(key==='vpp_output_range'){
      const peakOpt=[...control.options].find(o=>o.value==='hdr10_peak');
      if(peakOpt)peakOpt.disabled=!pqOk;
      control.disabled=!s.screen||!choices||!pqOk;
      label('vppRangeHint',pqOk?'SDR 为投影标准输出；HDR10 限峰适配支持 PQ 的电视':'当前显示设备不支持 HDR10 PQ，已锁定 SDR');
    }else{
      control.disabled=!s.screen||!choices;
    }
    if(document.activeElement!==control||control.disabled)control.value=fallbackVal;
  }
  const genlock=s.vpp_genlock!==false;
  el('vppGenlock').setAttribute('aria-checked',String(genlock));
  label('vppGenlock',genlock?'开启':'关闭');
  label('vppGenlockState',s.vpp_genlock_status||'微调像素时钟相位防止帧重复或丢帧');
  const lut=s.lut3d||{},anyLut=lut.any_present===true||lut.present===true,lutCat=Array.isArray(lut.catalog)?lut.catalog:[];
  const slotsMap=lut.slots||{},slotLabels={bt709:'BT.709',dci_p3:'DCI-P3',bt2020:'BT.2020'};
  const targetSlot=lut.target_slot||null,focusSlot=lut.focus_slot||targetSlot||'bt709';
  if(!selectedLutSlot||(!userPickedLutSlot&&focusSlot in slotLabels))selectedLutSlot=focusSlot;
  if(!(selectedLutSlot in slotLabels))selectedLutSlot='bt709';
  const curSlotInfo=slotsMap[selectedLutSlot]||{present:false,name:'',grid:0,trc:'auto',effective_trc:'bt1886',detected_trc:'bt1886',detected_auto:false};
  const slotPresent=curSlotInfo.present===true;
  const badge=el('lut3dBadge'),trcNames={bt1886:'BT.1886',gamma22:'Gamma 2.2',gamma24:'Gamma 2.4'};
  const engMode=lut.active_engine_mode||'off',tSlotName=slotLabels[targetSlot]||'';
  const gpuGridBadge=route==='97³ RPU 映射'?'GPU 97³ 四面体激活':'GPU 81³ 四面体激活';
  if(!anyLut){badge.dataset.state='off';label('lut3dBadge','未导入')}
  else if(engMode==='gpu_65'){badge.dataset.state='gpu';el('lut3dBadge').textContent=`${tr(gpuGridBadge)}${tSlotName?' · '+tSlotName:''}`}
  else if(engMode==='vpp_hybrid_17'){badge.dataset.state='vpp';el('lut3dBadge').textContent=`${tr('VPP 149pt+17³ 硬件激活')}${tSlotName?' · '+tSlotName:''}`}
  else if(engMode==='vpp_direct_17'){badge.dataset.state='vpp';el('lut3dBadge').textContent=`${tr('VPP 17³ 直通激活')}${tSlotName?' · '+tSlotName:''}`}
  else if(engMode==='slot_empty'){badge.dataset.state='ready';el('lut3dBadge').textContent=`${tSlotName||'BT.709'} ${tr('槽位未导入')}`}
  else if(engMode==='waiting_signal'){badge.dataset.state='ready';label('lut3dBadge','已就绪（按色域自动匹配）')}
  else if(engMode==='bypassed_hdr_passthrough'){badge.dataset.state='off';label('lut3dBadge','HDR 原生直通自动旁路')}
  else if(engMode==='bypassed_hdr10_peak'){badge.dataset.state='off';label('lut3dBadge','HDR10 限峰自动旁路')}
  else{badge.dataset.state='off';label('lut3dBadge','已关闭')}
  const routeStage=lut.route_stage||'';
  if(routeStage==='vpp_direct_17'&&tSlotName)el('lut3dRouteHint').textContent=`${tr('当前信号：SDR 原生直通 → 自动调用')} ${tSlotName} ${tr('校色表')}`;
  else if((routeStage==='gpu_65'||routeStage==='vpp_hybrid_17')&&tSlotName)el('lut3dRouteHint').textContent=`${tr('当前信号：动态映射 → 自动调用')} ${tSlotName} ${tr('校色表')}`;
  else if(routeStage==='bypassed_hdr_passthrough')label('lut3dRouteHint','当前为 HDR / DV 原生直通，SDR 3D-LUT 已自动硬件旁路');
  else if(routeStage==='bypassed_hdr10_peak')label('lut3dRouteHint','HDR10 限峰输出时自动旁路 SDR 3D-LUT');
  else label('lut3dRouteHint','实时对比校色前后画面（支持 SDR 直通与动态映射）');
  const slotTabTitles={bt709:'BT.709 · SDR 直通 / 709',dci_p3:'DCI-P3 · P3 映射',bt2020:'BT.2020 · 2020 映射'};
  el('lut3dSlots').querySelectorAll('button[data-lut-slot]').forEach(btn=>{
    const sk=btn.dataset.lutSlot,sp=slotsMap[sk]?.present===true,isAct=targetSlot===sk&&(routeStage==='vpp_direct_17'||routeStage==='gpu_65'||routeStage==='vpp_hybrid_17');
    btn.setAttribute('aria-selected',String(sk===selectedLutSlot));
    btn.dataset.bound=sp?'1':'0';
    btn.dataset.live=isAct?'1':'0';
    btn.textContent=(sp?'● ':'')+tr(slotTabTitles[sk]||sk);
  });
  el('lut3dSlotTitle').textContent=`${slotLabels[selectedLutSlot]} ${tr('槽位校色表')}${targetSlot===selectedLutSlot?' · '+tr('当前调用'):''}`;
  const effTrcLabel=trcNames[curSlotInfo.effective_trc]||'BT.1886';
  el('lut3dFileState').textContent=slotPresent
    ?`${curSlotInfo.name||'lut3d.cube'}${curSlotInfo.grid?' · '+curSlotInfo.grid+'³':''} · ${effTrcLabel}`
    :tr('此色域槽位未导入校色表');
  el('lut3dUploadBtn').disabled=!s.screen;
  el('lut3dClearBtn').hidden=!slotPresent;
  el('lut3dClearBtn').disabled=!s.screen||!slotPresent;
  const catSel=el('lut3dCatalog'),impBtn=el('lut3dImportBtn');
  const catStamp=locale+JSON.stringify(lutCat.map(x=>[x.path,x.name,x.source]));
  if(catSel.dataset.stamp!==catStamp){
    if(lutCat.length){
      catSel.replaceChildren(...lutCat.map(x=>new Option(`${x.name} (${tr(x.source)})`,x.path)));
    }else{
      catSel.replaceChildren(new Option(tr('未检测到 NAC-LUT 文件'),''));
    }
    catSel.dataset.stamp=catStamp;
  }
  catSel.disabled=!s.screen||lutCat.length===0;
  impBtn.disabled=!s.screen||lutCat.length===0||!catSel.value;
  label('lut3dCatalogHint',lutCat.length?'选择 .cube 后点击导入并绑定当前色域槽位':'将 .cube 放入 U 盘根目录 NAC-LUT 文件夹即可识别');
  const enCtrl=el('lut3d_enabled'),enChoices=s.options?.lut3d_enabled;
  if(enChoices){
    const items=Object.entries(enChoices).map(([v,n])=>[v,tr(n)]),stamp=locale+JSON.stringify(items);
    if(enCtrl.dataset.stamp!==stamp){enCtrl.replaceChildren(...items.map(([v,n])=>new Option(n,v)));enCtrl.dataset.stamp=stamp}
  }
  enCtrl.disabled=!s.screen||!anyLut||gamutLocked;
  if(document.activeElement!==enCtrl||enCtrl.disabled)enCtrl.value=s.values.lut3d_enabled||'on';
  const trcCtrl=el('lut3d_trc'),trcKey=`lut3d_${selectedLutSlot}_trc`,trcChoices=s.options?.[trcKey]||s.options?.lut3d_trc;
  trcCtrl.dataset.action=trcKey;
  if(trcChoices){
    const items=Object.entries(trcChoices).map(([v,n])=>[v,v==='auto'&&slotPresent
      ?`${tr('自动识别')} (${trcNames[curSlotInfo.detected_trc]||'BT.1886'})`:tr(n)]);
    const stamp=locale+selectedLutSlot+JSON.stringify(items);
    if(trcCtrl.dataset.stamp!==stamp){trcCtrl.replaceChildren(...items.map(([v,n])=>new Option(n,v)));trcCtrl.dataset.stamp=stamp}
  }
  trcCtrl.disabled=!s.screen||!slotPresent;
  if(document.activeElement!==trcCtrl||trcCtrl.disabled)trcCtrl.value=curSlotInfo.trc||s.values[trcKey]||'auto';
  label('lut3dTrcHint',slotPresent&&curSlotInfo.trc==='auto'
    ?(curSlotInfo.detected_auto?'已从文件自动识别目标基准':'文件未标注基准，已自动回退 BT.1886')
    :'制作该 .cube 时校色软件设定的目标 Gamma');
  const boundCnt=Number(lut.bound_count||0);
  const lutCalSummary=anyLut?`　·　3D-LUT ${lut.master_enabled!==false?tr('开启'):tr('已关闭')} (${boundCnt}/3)`:'';
  label('summaryCal','幕面亮度峰值 '+(s.values.peak?s.values.peak+' cd/m²':'未标定')+'　·　幕面黑位亮度 '+(s.values.black?s.values.black+' cd/m²':'未标定')+lutCalSummary);
  label('lan',s.lan);
  drawUsage(s.usage);
  el('map').disabled=!s.ready;el('bypass').disabled=!s.requested&&!mapped;
  el('map').setAttribute('aria-pressed',String(mapped));el('bypass').setAttribute('aria-pressed',String(!mapped&&route.includes('直通')));
  el('mapHint').textContent=tr(s.requested&&!mapped&&s.ready?'已请求映射，等待实际送显':s.ready?'':'当前未就绪，保持设备原有输出策略。');
  const rpuTakesCurve=isTvledNow&&(s.values.dv_rpu_mode||'dv_ref')==='dv_ref';
  for(const k of ['curve','gamma','peak','black']){
    const key=k==='curve'?s.curveKey:k;
    const select=el(k),available=s.options[key];
    if(k==='curve')select.dataset.action=key;
    if(k==='curve'&&rpuTakesCurve){
      const stamp=locale+'rpu_ref';
      if(select.dataset.stamp!==stamp){select.replaceChildren(new Option(tr('由杜比基准接管'),'dv_ref_locked'));select.dataset.stamp=stamp}
      select.disabled=true;
      select.value='dv_ref_locked';
      continue;
    }
    const entries=k==='curve'?Object.entries(available||{}):Array.from(available||[],v=>[v,v]);
    const calibration=k==='peak'||k==='black';
    const items=entries.map(([v,n])=>[v,k==='curve'&&curves[n]?n+' · '+curves[n][0]:n+(calibration?' cd/m²':'')]);
    if(k!=='curve'||!available)items.unshift(['',available?(calibration?'未标定（引擎默认）':'默认'):'当前观影版未接入']);
    const stamp=locale+JSON.stringify(items);if(select.dataset.stamp!==stamp){select.replaceChildren(...items.map(([v,n])=>new Option(tr(n),v)));select.options[0].disabled=!calibration&&!items[0][0];select.dataset.stamp=stamp}
    if(document.activeElement!==select||select.disabled)select.value=s.values[key]||'';
    select.disabled=!available||!s.screen;
  }
  const selected=s.values[s.curveKey],name=s.options.curve?.[selected];
  el('curveHelp').textContent=rpuTakesCurve
    ?tr('当前由杜比基准 RPU 接管；切换杜比 RPU 模式可启用自选或混合曲线')
    :selected==='source'
    ?tr('没有有效的 HDR10+ 片源曲线时使用')+' '+s.options.curve[s.values.ordinary_curve]
    :tr(curves[name]?.[1]||'曲线和 Gamma 由支持它们的映射引擎提供。');
  if(scopeSnap)renderScopes();
}

function currentPreviewUiParams(){
  if(!state)return null;
  const sig=state.signal||{}, route=state.route||'';
  const inFmtStr=String(sig['输入格式']||'');
  const isTvled=inFmtStr.includes('TV-LED')||route==='97³ RPU 映射'||route==='81³ RPU 映射'||route==='VPP RPU 映射';
  const vppActive=state.vpp_active===true;
  const rawCurve=el('curve')?.value;
  return {
    isTvled,
    rpuMode:el('dv_rpu_mode')?.value||state.values?.dv_rpu_mode||'dv_ref',
    trimsOn:(el('dv_trims')?.value||state.values?.dv_trims||'on')!=='off',
    curve:(rawCurve&&rawCurve!=='dv_ref_locked')?rawCurve:(state.values?.[state.curveKey]||state.values?.ordinary_curve||'spline'),
    gamma:el('gamma')?.value||state.values?.gamma||'1.00',
    peak:el('peak')?.value||state.values?.peak||'100',
    black:el('black')?.value!==''?el('black')?.value:(state.values?.black??'0.005'),
    hdr10Peak:vppActive&&((el('vpp_output_range')?.value||state.effective_vpp_output_range)==='hdr10_peak')
  };
}

function renderScopes(){
  if(typeof NacScopes==='undefined')return;
  const snap=scopeSnap||{valid:false,route:state?.route||'等待信号',engine:state?.engine||'passthrough',domain:'pq',hist_128:[],parade_64:{avail:false},cie_uv:{avail:false},curve:{}};
  const cv=snap.curve||{};
  if(tab==='status'){
    const rtText=tr(snap.route||'等待信号');
    el('scopeHistMeta').textContent=snap.valid?`${rtText} · ${Math.round(cv.l1_max_nits||0)}→${Math.round(cv.target_peak_nits||100)} nit`:tr('等待信号');
    const hasParade=Boolean(snap.parade_64?.avail);
    label('scopeParadeTitle',hasParade?'RGB 三通道分量示波器':'15s 场景亮度动态轨迹');
    el('scopeParadeMeta').textContent=hasParade?'Parade (P10–P95)':(snap.hdcp_protected?'HDCP Protected':'Max / Avg nits');
    label('scopeCieTitle',snap.engine==='gpu'?'色域矢量 & GPU 帧预算':'色域容器 & Genlock 锁相');
    el('scopeCieMeta').textContent=snap.engine==='gpu'?`${snap.grid||81}³ · ${(snap.fps_nominal||24).toFixed(2)} Hz`:(snap.engine==='vpp'?'VD1_HDR2 · HPLL':'0-Frame Passthrough');
    NacScopes.drawHistAndCurves(el('scopeHistCanvas'),snap,{});
    NacScopes.drawParadeOrTimeline(el('scopeParadeCanvas'),snap,tr);
    NacScopes.drawCieVector(el('scopeCieCanvas'),snap);
    NacScopes.drawTimingWave(el('scopeTimingCanvas'),snap,tr);
  }else if(tab==='picture'){
    const ui=currentPreviewUiParams();
    const previewPts=NacScopes.evalPreviewCurve65(snap,ui);
    const dstPk=Number(ui?.peak)||Number(cv.target_peak_nits)||100;
    NacScopes.drawHistAndCurves(el('curveInspectorCanvas'),snap,{
      previewPts,
      histOverride:frozenHist,
      targetPeakNits:dstPk,
      showHardClipZone:true
    });
    el('kpiSrcLuma').textContent=snap.valid?`${Math.round(cv.l1_max_nits||0)} / ${Math.round(cv.l1_avg_nits||0)} nit`:'—';
    el('kpiDstKnee').textContent=`${Math.round(dstPk)} nit · ${tr('拐点')} ${Number(cv.knee_nits||(dstPk*0.65)).toFixed(1)} nit`;
    el('kpiShotSync').textContent=snap.valid?`Cut #${Number(cv.shot_cuts||0)} · ${cv.frame0_sync?tr('0 帧切镜同步'):tr('场景自适应追踪')}`:'—';
    const l5=Array.isArray(cv.l5_bars)?cv.l5_bars:[0,0,0,0];
    el('kpiLinkGuard').textContent=snap.dvfix_active?tr('已自愈降级 LLDV'):(l5.some(v=>v>0)?`L5 ${l5.join(',')} ${tr('已净化')}`:(snap.hdcp_protected?tr('HDCP 硬件直通域'):tr('全画幅 · 正常')));
  }
}
for(const k of ['default_mapping','dv_rpu_mode','dv_trims','curve','gamma','peak','black','lldv_depth','sdr_gamut','vpp_output_range','vpp_highlight_color','vpp_adapt_speed','lut3d_enabled','lut3d_trc'])el(k).onchange=()=>{const v=el(k).value;el(k).blur();action(el(k).dataset.action||k,v,{screen:state.screen})};
el('lut3dSlots').querySelectorAll('button[data-lut-slot]').forEach(btn=>{
  btn.onclick=()=>{selectedLutSlot=btn.dataset.lutSlot;userPickedLutSlot=true;if(state)draw()};
});
el('lut3dImportBtn').onclick=()=>{const v=el('lut3dCatalog').value;if(v&&state?.screen)action('lut3d-import-usb',v,{screen:state.screen,slot:selectedLutSlot||'bt709'})};
el('lut3dUploadBtn').onclick=()=>{if(!busy&&state?.screen){el('lut3dFile').value='';el('lut3dFile').click()}};
el('lut3dFile').onchange=async()=>{
  const file=el('lut3dFile').files?.[0],slotNow=selectedLutSlot||'bt709';
  if(!file||busy||!state?.screen)return;
  if(file.size<=0||file.size>12*1024*1024){message('无效的 .cube 校色文件（大小须在 12 MiB 以内）');return}
  busy=true;refreshId++;el('console').inert=true;message('正在校验并导入 .cube 校色表…');
  try{
    const r=await fetch('/api/lut3d',{method:'POST',cache:'no-store',body:file,headers:{
      'Content-Type':'application/octet-stream',
      'X-NAC-Screen':state.screen,
      'X-NAC-Slot':slotNow,
      'X-NAC-Filename':encodeURIComponent(file.name)
    }});
    const data=await r.json();
    if(!r.ok)throw Error(data.error||'导入失败');
    message('3D-LUT 校色表已导入并生效');
  }catch(e){message(e.message)}
  finally{busy=false;el('console').inert=false;await refresh()}
};
el('lut3dClearBtn').onclick=()=>{
  const slotNow=selectedLutSlot||'bt709';
  ask('清除此槽位 3D-LUT 校色表？','将移除当前色域槽位绑定的 .cube 校色表，不影响其他色域槽位。',async()=>{
    if(busy||!state?.screen)return;
    busy=true;refreshId++;el('console').inert=true;message('正在执行…');
    try{
      const r=await fetch('/api/lut3d',{method:'DELETE',cache:'no-store',headers:{'X-NAC-Screen':state.screen,'X-NAC-Slot':slotNow}});
      const data=await r.json();
      if(!r.ok)throw Error(data.error||'清除失败');
      message('已清除当前色域槽位 3D-LUT 校色表');
    }catch(e){message(e.message)}
    finally{busy=false;el('console').inert=false;await refresh()}
  });
};
el('vppLowLatency').onchange=()=>{const v=el('vppLowLatency').value;el('vppLowLatency').blur();action('vpp-low-latency',v)};
el('osd_scope_mode').onchange=()=>{const v=el('osd_scope_mode').value;el('osd_scope_mode').blur();action('osd_scope_mode',v)};
el('scopeFreezeBtn').onclick=()=>{
  if(frozenHist){
    frozenHist=null;
    el('scopeFreezeBtn').setAttribute('aria-pressed','false');
    label('scopeFreezeBtn','冻结镜头直方图');
  }else if(Array.isArray(scopeSnap?.hist_128)&&scopeSnap.hist_128.length){
    frozenHist=scopeSnap.hist_128.slice();
    el('scopeFreezeBtn').setAttribute('aria-pressed','true');
    label('scopeFreezeBtn','已冻结 · 点击恢复实时');
  }
  renderScopes();
};
for(const pk of ['dv_rpu_mode','dv_trims','curve','gamma','peak','black','vpp_output_range']){
  el(pk)?.addEventListener('input',()=>{if(tab==='picture')renderScopes()});
}
window.addEventListener('resize',()=>{if(scopeSnap&&(tab==='status'||tab==='picture'))renderScopes()});
el('vppGenlock').onclick=()=>action('vpp-genlock',el('vppGenlock').getAttribute('aria-checked')!=='true');
el('map').onclick=()=>action('mapping',true);el('bypass').onclick=()=>action('mapping',false);
el('cecLipSync').onchange=()=>action('cec-lipsync',el('cecLipSync').checked);
el('hdmiReset').onclick=()=>ask('重新握手？','画面会短暂中断。保留现有注入和网络设置。',()=>action('hdmi-rehandshake',true));
for(const key of ['hdr10','hdr10plus'])el(key).onchange=()=>{const s=el(key);s.blur();action(key,s.value==='on')};
el('bdHdrCompat').onchange=()=>{const s=el('bdHdrCompat');s.blur();action('bluray-1080p-hdr-compat',s.value==='on')};
el('dvEdid').onchange=()=>{const s=el('dvEdid');s.blur();action('dv-edid-test',s.value)};
el('edidReset').onclick=()=>ask('恢复原 EDID？','关闭手动注入，HDR 声明跟随显示设备。',()=>action('restore-edid',true));
el('tvOsd').onchange=()=>{
  const control=el('tvOsd'),requested=control.checked;
  control.disabled=true;control.checked=state.panelVisible;
  action('panel-visible',requested);
};
async function refresh(){
  if(busy||document.hidden)return;
  const id=++refreshId;
  try{const s=await api('state');if(id!==refreshId)return;state=s;if(applyLanguage(s.language||'zh-CN')&&tab==='system')drawSystem();label('online','已连接 · '+location.hostname);draw();
    if(tab==='system'&&Date.now()-systemAt>15000){const v=await api('system');if(id!==refreshId)return;system=v;systemAt=Date.now();drawSystem()}
  }catch(e){
    if(id!==refreshId)return;
    label('online','连接中断');message(e.message);el('map').disabled=true;el('bypass').disabled=true;el('tvOsd').disabled=true;
    drawEdidTest(null);
    try{const result=await api('dv-edid');if(id===refreshId)drawEdidTest(result)}catch{}
  }
}
async function poll(){await refresh();setTimeout(poll,5000)}
async function pollUsage(){
  try{
    if(state&&tab==='status'&&!busy&&!document.hidden){
      state.usage=await api('usage');
      drawUsage(state.usage);
    }
  }catch{drawUsage(null)}
  finally{setTimeout(pollUsage,1000)}
}
async function pollScope(){
  try{
    if(!document.hidden&&(tab==='status'||tab==='picture')){
      scopeSnap=await api('scope');
      renderScopes();
    }
  }catch{}
  finally{setTimeout(pollScope,250)}
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh()});
async function start(){
  try{
    const r=await fetch('/ui-english.json',{cache:'no-store'});
    if(!r.ok)throw Error('Language catalog unavailable');
    catalog={...await r.json(), 'DV 测试声明':'DV Test EDID','HDMI IN 实收':'HDMI Input Signal',
      '现场诊断':'Field Diagnostics','现象（可选）':'Symptom (optional)','标记刚才的问题':'Mark Incident',
      '下载诊断日志':'Download Diagnostic Log','问题编号':'Incident ID','后台记录暂不可用':'Background recording unavailable',
      '正在记录':'Recording',
      '向播放器声明 LLDV':'Advertise LLDV to the player','向播放器声明 LLDV？':'Advertise LLDV to the player?',
      '恢复原 EDID':'Restore original EDID',
      '已声明 LLDV 4:2:2 12-bit · 峰值约 9,434 nit':'Already advertised · LLDV 4:2:2 12-bit · Peak ≈ 9,434 nits',
      '注入目标：LLDV 4:2:2 12-bit · 峰值约 9,434 nit':'Override target · LLDV 4:2:2 12-bit · Peak ≈ 9,434 nits',
      '等待识别显示设备和输入口 EDID':'Waiting for display and HDMI input EDIDs',
      '旧测试档已开启，请先恢复原 EDID':'Legacy test active. Restore the original EDID first.',
      '显示设备已更换，请刷新':'Display changed. Refresh the page.',
      '已开启 · 峰值约 9,434 nit · 两档 EDID 已回读':'Active · Peak ≈ 9,434 nits · Both EDID banks verified','使用原有声明':'Using original EDID','等待设备':'Waiting for device',
      '开启测试':'Enable test','恢复测试前 EDID':'Restore original EDID','有未完成的切换，请恢复原设置':'Incomplete change. Restore the original EDID.',
      '启用 DV 测试声明？':'Enable DV test EDID?','恢复测试前 EDID？':'Restore original EDID?',
      'HDMI 将重新握手。若显示设备不支持 DV，画面可能消失，仍可从本页恢复。':'HDMI will reconnect. If the display cannot show DV, use this page to restore the picture.',
      '恢复 HDMI IN 两档原始声明并重新握手。':'Restore both original HDMI input EDIDs and reconnect.'};
    const escape=s=>Array.from(s,c=>'^$.*+?()[]{}|'.includes(c)||c===String.fromCharCode(92)?String.fromCharCode(92)+c:c).join('');
    phrases=new RegExp(Object.keys(catalog).sort((a,b)=>b.length-a.length).map(escape).join('|'),'g');
  }catch(e){message(e.message);setTimeout(start,5000);return}
  navigate('status');setTimeout(poll,5000);setTimeout(pollUsage,1000);setTimeout(pollScope,120);
}
start();
