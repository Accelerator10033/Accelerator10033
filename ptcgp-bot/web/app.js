/* ===== PTCG Pocket 助手 - 前端交互 ===== */
/* 禁止鼠标选中/复制：拦截右键、选中、复制、剪切、拖拽。
   输入框/文本域放行，保证设置项、好友名、模板名仍可正常编辑。 */
(function disableCopyAndSelection(){
  var editable = function(t){
    return t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
  };
  // 任务行与稀有度项需要原生拖拽排序，单独放行它们的 dragstart
  var draggable = function(t){
    return t && t.closest && (t.closest('.task-row') || t.closest('.rp-item'));
  };
  ['contextmenu', 'selectstart', 'dragstart', 'copy', 'cut'].forEach(function(evt){
    document.addEventListener(evt, function(e){
      if (editable(e.target)) return;   // 输入框内保留原生行为
      if (evt === 'dragstart' && draggable(e.target)) return;
      e.preventDefault();
      if (evt === 'copy' || evt === 'cut') {
        if (e.clipboardData) e.clipboardData.setData('text/plain', '');
      }
    }, true);
  });
})();
const $ = (id) => document.getElementById(id);
const API = {
  async get(path) { const r = await fetch(path); return r.json(); },
  async post(path, body={}) {
    const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    return r.json();
  }
};

const TASK_META = {
  task_free_packs:   {ico:'🎴', name:'每日免费抽卡', desc:'抽卡消耗【免费卡包券+彩色沙漏】。首页看倒计时胶囊【左端】是否有粉彩虹卡包券/绿色MAX徽章判定免费次数（右侧皮卡丘彩色沙漏是抽卡的付费加速资源，不代表免费次数；有倒计时不代表没次数），无免费券才跳过；一包开完停在卡包详情页时可就地开下一包，不回主页重选卡包；检测彩色沙漏消耗弹窗立即中止，绝不消耗彩色沙漏。'},
  task_wonder_pick:  {ico:'✨', name:'每日得卡挑战', desc:'得卡挑战消耗【黄色体力+黄色沙漏】，与抽卡分开。按消耗体力精准挑高星卡组：4点=2星、3点=1星或4钻ex（均算高星）、1点=普通钻卡，优先挑战高星组；仅高星组才允许消耗黄色沙漏。体力耗尽且未开「使用沙漏」开关时跳过；受次数上限保护。'},
  task_daily_rewards:{ico:'🎁', name:'领取全部奖励', desc:'一键领完所有可领奖励（只领取、不消耗）：①右上角礼物盒（含自动开包，开完自动回主界面）②任务页【只进一次】——当前页有「全部領取」就点一次领完，一覽卡片网格走红感叹号，其他标签补齐且不重复切页。活动任务已就地领过任务页奖励时，本任务跳过②不重复进页；已领完自动识别空态跳过。'},
  task_shop_daily_gift:{ico:'🛍️', name:'商店每日礼物', desc:'进商店领取"每日礼物"免费道具组合（每日限一次，幂等）。'},
  task_monthly_hourglass:{ico:'⏳', name:'每月沙漏兑换', desc:'每月只进商店判断一次：已兑换则记录本月、月初才再进；未兑换按设置兑换。带商店券上限保护。'},
  task_gift_box:     {ico:'🎀', name:'礼物盒领取', desc:'领取右上角礼物盒中好友赠送的礼物（可全部领取）；若领取后出现开包界面，自动完成开包（可连续多包，不消耗沙漏）。'},
  task_give_cards:   {ico:'💌', name:'好友分送', desc:'给设置中名字的好友赠送一张卡，选卡优先级：对方想要的卡 > 对方未登录图鉴的卡 > 其他卡；内置数字AI智能识别左下角持有数量（任意数字含两位数），≤2张的直接跳过不送。好友列表翻页查找，支持单字符昵称（如「6」，OCR 漏读时用图像识别兜底）。找不到名字时按设置决定是否送其他好友。'},
  task_auto_battle:  {ico:'⚔️', name:'自动单人对战', desc:'随机/分级规则不同。随机：看关卡内课题，支持只打选定级别或完成一档课题后进下一档。分级：只看首次通关奖励，只打有奖励未解锁的关卡，打完领奖后自动打下一关，不看课题、已领奖的跳过。不无限循环。'},
  task_multi_battle: {ico:'🌐', name:'多人对战（进入即投降）', desc:'与人对战：主界面→对战→與他人對戰→活动/随机对战赛→對戰！，匹配进入棋盘后立即打开菜单投降并确认，按设置场数重复。入口、模式卡、开始按钮、菜单按钮全部图像识别（模板含图标+文字，位置变化也不受影响，不会把私人/级别等其它模式搞混）；平时「與他人對戰」图标没有「活動舉辦中」角标也能识别。匹配/加载超时被游戏判败战的场次同样计入。'},
  task_activity:     {ico:'🎯', name:'活动任务', desc:'扫描任务页全部活动，自动完成未完成的对战/分送任务；扫描后在此次进页内就地一次领完任务页奖励并写入备忘，后续「领取全部奖励」跳过任务页、不再重复进页；活动抽卡（开包力）跳过（默认关闭）。'},
};
let lastLogCount = 0;
let cfgCache = null;
let lastShotData = null;
let lastStatus = null;
let cfgPollTick = 0;
let showDisabledTasks = false;

/* ---------- 视图导航 ---------- */
const VIEW_TITLES = {
  dashboard:['总览','一键完成每日日常'],
  tasks:['任务编排','拖动行调整顺序；点设置进入单独页面'],
  accounts:['账号分身','应用分身逐个清体力，每个账号独立设置'],
  templates:['视觉校准','框选区域保存识别模板'],
  settings:['系统设置','调整运行与安全参数'],
  about:['关于助手','工具介绍']
};
// 顶栏「刷新画面」只对控制台实时画面和模板框选有意义，其它页面隐藏无效按钮。
// 控制台隐藏独立顶栏（由 Hero 承载），其余视图显示。
function updateTopbar(){
  const btn=$('btnRefreshShot'); if(!btn) return;
  const dash=$('view-dashboard'), tpl=$('view-templates');
  const isDash=!!(dash&&dash.classList.contains('active'));
  const visible=isDash||(tpl&&tpl.classList.contains('active'));
  btn.style.display=visible?'':'none';
  document.body.classList.toggle('on-dashboard',isDash);
}
document.querySelectorAll('.nav-item').forEach(btn=>{
  btn.addEventListener('click',()=>{
    document.querySelectorAll('.nav-item').forEach(b=>b.classList.remove('active'));
    btn.classList.add('active');
    const view = btn.dataset.view;
    document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
    ($('view-'+view)||$('view-dashboard')).classList.add('active');
    const t=VIEW_TITLES[view]||VIEW_TITLES.dashboard;
    $('viewTitle').textContent = t[0];
    $('viewSub').textContent = t[1];
    if(view==='templates') refreshTemplates();
    if(view==='settings'){ loadSettings(); }
    if(view==='tasks'){ loadTaskToggles(); }
    if(view==='accounts'){ loadAccounts(); }
    if(view==='dashboard'){ refreshTemplates(); renderDashboard(lastStatus); }
    updateTopbar();
  });
});

/* ---------- 时钟 ---------- */
function tickClock(){
  const d = new Date();
  $('clock').textContent = d.toLocaleString('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
}
setInterval(tickClock,1000); tickClock();

/* ---------- Toast ---------- */
let toastTimer=null;
function toast(msg){
  const t=$('toast'); t.textContent=msg; t.classList.add('show');
  clearTimeout(toastTimer); toastTimer=setTimeout(()=>t.classList.remove('show'),2600);
}

/* ---------- 卡住/异常提示弹窗 ---------- */
let lastAlertId = 0;
function showAlert(a){
  const modal=$('alertModal');
  $('alertIco').textContent = a.level==='ERROR' ? '❌' : '⚠️';
  $('alertTitle').textContent = a.kind==='error' ? '任务异常' : '任务可能卡住';
  $('alertMsg').textContent = a.message;
  $('alertStop').style.display = a.kind==='error' ? 'none' : '';
  modal.classList.add('show');
}
function initAlertModal(){
  $('alertDismiss').addEventListener('click',()=>$('alertModal').classList.remove('show'));
  $('alertStop').addEventListener('click',async()=>{
    const r=await API.post('/api/stop'); toast(r.msg);
    $('alertModal').classList.remove('show');
  });
}
initAlertModal();

/* ---------- 控制台与侧栏交互 ---------- */
function goView(view){
  document.querySelector(`.nav-item[data-view="${view}"]`)?.click();
}
$('btnHeroTasks')?.addEventListener('click',()=>goView('tasks'));
$('btnQueueOrder')?.addEventListener('click',()=>goView('tasks'));
$('btnEditQuick')?.addEventListener('click',()=>goView('tasks'));
$('accSwitcher')?.addEventListener('click',()=>goView('accounts'));
document.querySelectorAll('[data-side-go]').forEach(b=>{
  b.addEventListener('click',()=>goView(b.dataset.sideGo));
});
$('btnViewLog')?.addEventListener('click',()=>{
  $('logPanel')?.scrollIntoView({behavior:'smooth',block:'center'});
});
$('btnShowDisabled')?.addEventListener('click',()=>{
  showDisabledTasks=!showDisabledTasks;
  renderDashboard(lastStatus);
});
document.querySelectorAll('[data-quick]').forEach(b=>{
  b.addEventListener('click',async()=>{
    const key=b.dataset.quick;
    const r=await API.post('/api/run_task',{task:key});
    toast(r.msg||'已启动');
    if(r.ok){ goView('dashboard'); lastLogCount=0; poll(); }
  });
});
// 侧栏快捷检索：按功能名/关键词过滤导航，Ctrl+K 聚焦
const navSearch=$('navSearch');
if(navSearch){
  navSearch.addEventListener('input',()=>{
    const q=(navSearch.value||'').trim().toLowerCase();
    document.querySelectorAll('.nav-item').forEach(b=>{
      const hay=(b.textContent+' '+(b.dataset.kw||'')).toLowerCase();
      b.classList.toggle('hidden-by-search',!!q&&!hay.includes(q));
    });
  });
  document.addEventListener('keydown',e=>{
    if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){
      e.preventDefault(); navSearch.focus(); navSearch.select();
    }else if(e.key==='Escape'&&document.activeElement===navSearch){
      navSearch.value=''; navSearch.blur();
      document.querySelectorAll('.nav-item').forEach(b=>b.classList.remove('hidden-by-search'));
    }
  });
}

/* ---------- 状态轮询 ---------- */
async function poll(){
  try{
    const s = await API.get('/api/status');
    lastStatus = s;
    renderStatus(s);
    renderTasks(s.tasks);
    renderLogs(s.logs);
    // 配置不是每次轮询都拉：首次与每 5 轮拉一次，供控制台统计卡与队列使用
    if(!cfgCache || (++cfgPollTick % 5 === 0)){
      try{
        cfgCache = await API.get('/api/config');
        refreshCurrentAccount(cfgCache);
      }catch(e){}
    }
    renderDashboard(s);
    const badge=$('connBadge'), connText=$('connText');
    if(badge&&connText){
      badge.classList.remove('offline'); badge.classList.add('online');
      connText.textContent='助手已连接';
    }
    // 新告警：按 id 去重，弹出一次醒目提示
    const alerts = s.alerts||[];
    const newest = alerts.length ? alerts[alerts.length-1] : null;
    if(newest && newest.id>lastAlertId){
      lastAlertId = newest.id;
      showAlert(newest);
    }
    if(s.screenshot && s.screenshot!==lastShotData){
      lastShotData = s.screenshot;
      renderShot(s.screenshot, s.screenshot_ts);
    }
  }catch(e){
    const badge=$('connBadge'), connText=$('connText');
    if(badge&&connText){
      badge.classList.remove('online'); badge.classList.add('offline');
      connText.textContent='服务未连接';
    }
  }
}
setInterval(poll,1200);

let completionWasRunning=false;
function greetText(){
  const h=new Date().getHours();
  if(h<6) return '夜深了，训练家';
  if(h<11) return '早上好，训练家';
  if(h<14) return '中午好，训练家';
  if(h<18) return '下午好，训练家';
  return '晚上好，训练家';
}
function renderStatus(s){
  const pct = s.progress||0;
  $('statusRing').style.background = `conic-gradient(var(--primary) ${pct}%, var(--card-3) ${pct}%)`;
  $('ringPct').textContent = Math.round(pct)+'%';
  $('btnStart').disabled = s.running;
  $('btnStop').disabled = !s.running;
  document.querySelectorAll('[data-run-one],[data-acc-run],[data-quick]').forEach(b=>{ b.disabled = s.running; });
  if($('btnRunAllAccounts')) $('btnRunAllAccounts').disabled = s.running;
  const running=!!s.running;
  if($('completionPanel')) $('completionPanel').classList.toggle('is-running',running);
  if(completionWasRunning && !running) loadCompletion(); // 「仅当次」用完后恢复界面
  completionWasRunning=running;
  const pill=$('statusTitle');
  if($('heroGreeting')) $('heroGreeting').textContent=greetText();
  pill.classList.remove('running','warn');
  if(s.running){
    pill.textContent = s.stop_requested ? '正在停止…' : '运行中';
    pill.classList.add(s.stop_requested?'warn':'running');
    $('statusStep').textContent = s.current_step || '执行中…';
  }else if(s.run_summary){
    pill.textContent = s.current_step==='已中止' ? '已中止' : '运行结束';
    if(s.current_step==='已中止'||s.error_count>0) pill.classList.add('warn');
    $('statusStep').textContent = s.run_summary;
  }else{
    pill.textContent = '准备就绪';
    $('statusStep').textContent = '点击「开始完整运行」执行当前前台账号的每日日常';
  }
}

/* ---------- 控制台：数据卡 / 运行队列 / 上次运行 / 建议检查 ----------
   全部读取 /api/status 与 /api/config 的真实数据，不制造虚假统计。 */
function setText(id, v){ const e=$(id); if(e) e.textContent=v; }
function setHtml(id, v){ const e=$(id); if(e) e.innerHTML=v; }
function shortDesc(s, n){ s=String(s||''); return s.length>n ? s.slice(0,n)+'…' : s; }
function renderDashboard(s){
  if(!s) return;
  const settings=(cfgCache&&cfgCache.settings)||{};
  const order=cfgCache?currentTaskOrder(cfgCache):DEFAULT_TASK_ORDER;
  const enabled=order.filter(k=>settings[k]!==false);
  const disabled=order.filter(k=>settings[k]===false);
  const ts=s.tasks||{};
  const doneKeys=order.filter(k=>ts[k]&&(ts[k].state==='success'||ts[k].state==='skipped'));
  const failed=order.filter(k=>ts[k]&&ts[k].state==='failed').length;
  const active=order.find(k=>ts[k]&&ts[k].state==='running');

  /* 1. 本轮执行进度 */
  const hasRun=Object.keys(ts).length>0;
  const doneN=hasRun?doneKeys.length:0;
  const totalN=hasRun?Object.keys(ts).length:enabled.length;
  setText('statTasksVal',`${doneN} / ${totalN} 项`);
  const chip=$('statStateChip');
  if(chip){
    chip.textContent=s.running?'执行中':(hasRun?(failed?'有异常':'已结束'):'待命');
    chip.className='stat-extra'+(s.running?'':(hasRun&&failed?' warn':(hasRun?' ok':'')));
  }
  setText('statTasksFoot', s.running?`当前：${(TASK_META[active]||{}).name||s.current_step||'执行中'}`
    : (hasRun?(s.run_summary||`完成 ${doneN} / ${totalN} 项`):'等待启动，进度随运行实时更新'));
  const bar=$('statTasksBar'); if(bar) bar.style.width=(totalN?Math.round(doneN*100/totalN):0)+'%';

  /* 2. 已启用命令 */
  setText('statQueueVal',enabled.length);
  setText('statQueueChip',`${order.length} 项可选`);
  setText('statQueueFoot',`已关闭 ${disabled.length} 项 · 顺序可在「任务编排」调整`);
  setHtml('statQueueBar',order.map(k=>`<i class="${settings[k]!==false?'on':''}"></i>`).join(''));

  /* 3. 账号分身 */
  const accounts=Array.isArray(settings.accounts)?settings.accounts:[];
  const accOn=accounts.filter(a=>a&&a.enabled!==false).length;
  setText('statAccVal',accOn);
  setText('statAccChip',settings.multi_account?'连续运行':'单账号');
  const uid=window._currentUid;
  const curAcc=(uid!==null&&uid!==undefined)?accounts.find(a=>a&&Number(a.user_id)===Number(uid)):null;
  setText('statAccFoot',curAcc?`当前：${curAcc.name||('账号 '+uid)}（用户 ${uid}）`
    :(uid!==null&&uid!==undefined?`当前前台：用户 ${uid}`:'当前前台：检测中…'));
  const accBar=document.querySelector('#statAccBar>i');
  if(accBar) accBar.style.width=(accounts.length?Math.round(accOn*100/accounts.length):0)+'%';

  /* 4. 网络通道 */
  const net=settings.network_mode||'proxy';
  const netName=!settings.use_clash?'直连（未启用 Clash）':(net==='direct'?'直连（明日方舟）':net==='mixed'?'混合模式':'代理（PTCG）');
  setText('statNetVal',netName);
  setText('statNetChip',settings.network_auto_switch?'自动切换':'手动');
  setText('statNetFoot',settings.network_auto_switch?'PTCG 代理 · 明日方舟直连 · 登录域名直连':'网络模式不会随游戏自动切换');
  const netBar=$('statNetBar'); if(netBar) netBar.style.width=(settings.use_clash?'100%':'30%');

  /* 完整运行队列 */
  const rows=showDisabledTasks?order:enabled;
  setText('queueSummary',`共 ${enabled.length} 项将执行${disabled.length?` · ${disabled.length} 项未开启`:''}`);
  setHtml('taskQueue',rows.length?rows.map((k,i)=>{
    const m=TASK_META[k]||{ico:'▣',name:k,desc:''};
    const st=ts[k]&&ts[k].state;
    const isOn=settings[k]!==false;
    const labels={running:['运行中','run'],success:['已完成','done'],skipped:['已跳过','skip'],failed:['失败','fail']};
    const [tag,cls]=labels[st]||(isOn?['将执行','']:['未开启','off']);
    return `<div class="queue-row ${st==='running'?'is-active':''} ${!isOn?'is-off':''}">
      <span class="q-idx">${String(order.indexOf(k)+1).padStart(2,'0')}</span>
      <span class="q-ico">${m.ico}</span>
      <span class="q-text"><span class="q-name">${esc(m.name)}</span><span class="q-desc">${esc(shortDesc(m.desc,64))}</span></span>
      <span class="q-tag ${cls}">${tag}</span>
    </div>`;
  }).join(''):'<div class="queue-row"><span class="q-text"><span class="q-name">当前没有已开启的任务</span><span class="q-desc">到「任务编排」打开需要的开关</span></span></div>');
  const toggle=$('btnShowDisabled');
  if(toggle){
    toggle.style.display=disabled.length?'':'none';
    toggle.textContent=showDisabledTasks?'仅看已开启 ▴':`显示未开启的 ${disabled.length} 项 ▾`;
  }
  setText('queueFootHint',showDisabledTasks?'序号对应「任务编排」中的执行顺序':'已关闭的任务不会进入完整运行');

  /* 上次运行（从持久日志中提取最近一次结束记录） */
  const logs=s.logs||[];
  let last=null;
  for(let i=logs.length-1;i>=0;i--){
    const msg=String(logs[i].message||'');
    if(/完成\s*\d+\s*个账号|全部完成|运行结束|已中止|日常执行/.test(msg)){ last=logs[i]; break; }
  }
  const badge=$('lastRunStatus');
  if(badge){
    if(!last){
      badge.textContent='未运行'; badge.className='last-run-badge idle';
      setText('lastRunSummary','尚无运行记录，点「开始完整运行」启动。');
      setText('lastRunTime','—');
    }else{
      const ok=/完成|🎉|结束/.test(last.message)&&!/中止/.test(last.message);
      badge.textContent=ok?'成功':'已中止';
      badge.className='last-run-badge'+(ok?'':' fail');
      setText('lastRunTime',last.ts||'—');
      setText('lastRunSummary',esc(last.message));
    }
  }

  /* 建议检查（按真实配置生成） */
  const adv=[];
  if(settings.use_clash===false){
    adv.push({warn:true,ico:'!',title:'未启用 Clash 代理',
      desc:'PTCG Pocket 联机与部分登录请求需要代理，关闭后可能匹配失败。',act:'去开启',view:'tasks'});
  }
  if(settings.never_spend_hourglass===false){
    adv.push({warn:true,ico:'!',title:'开包沙漏保护已放宽',
      desc:'「绝不消耗开包沙漏」已关闭，请确认当前抽卡设置符合预期。',act:'去核对',view:'tasks'});
  }
  if(settings.network_auto_switch===false){
    adv.push({warn:false,ico:'i',title:'网络模式为手动切换',
      desc:'运行明日方舟前需手动切到直连，避免影响登录。',act:'去设置',view:'tasks'});
  }
  if(!adv.length){
    adv.push({warn:false,ico:'i',title:'关键保护均处于安全状态',
      desc:'免沙漏抽卡、防死循环、登录域名直连已生效，可直接开始运行。',act:'查看编排',view:'tasks'});
    adv.push({warn:false,ico:'i',title:`已配置 ${accounts.length} 个账号`,
      desc:settings.multi_account?'多账号连续运行已开启，将按账号列表顺序执行。':'当前为单账号模式，首页只运行前台账号。',
      act:'管理账号',view:'accounts'});
  }
  setHtml('adviceList',adv.map(a=>`<div class="advice-item ${a.warn?'warn':''}">
    <span class="advice-ico">${a.ico}</span>
    <div class="advice-text"><b>${esc(a.title)}</b><span>${esc(a.desc)}</span>
    <button type="button" class="link-btn" data-advice-view="${a.view}">${esc(a.act)} →</button></div>
  </div>`).join(''));
  document.querySelectorAll('[data-advice-view]').forEach(b=>{
    b.addEventListener('click',()=>document.querySelector(`.nav-item[data-view="${b.dataset.adviceView}"]`)?.click());
  });
}

// 控制台只显示「当前 / 下一步 / 进度」一条概览，不再把任务管理页的 7 张任务卡片搬过来。
// 需要查看全部任务、顺序与开关时，点「管理任务」跳转，避免两页重复展示同一批任务。
function renderTasks(tasks){
  const grid=$('taskGrid');
  const entries=Object.entries(tasks||{});
  if(!entries.length){
    grid.innerHTML='<div class="task-overview-empty">尚未运行。点上方「开始运行」执行每日日常；任务顺序与开关请到「任务管理」查看。'
      +'<button type="button" class="btn btn-mini" data-go-tasks>管理任务 →</button></div>';
    bindOverviewLink(grid);
    return;
  }
  const label=k=>{ const m=TASK_META[k]||{ico:'▣',name:k}; return `${m.ico} ${m.name}`; };
  const running=entries.find(([,t])=>t.state==='running');
  const next=entries.find(([,t])=>t.state==='pending');
  const done=entries.filter(([,t])=>t.state==='success'||t.state==='skipped').length;
  const failed=entries.filter(([,t])=>t.state==='failed').length;
  grid.innerHTML=`<div class="task-overview-bar">
    <div class="ov-block"><span class="ov-label">当前</span><b>${running?esc(label(running[0])):'—'}</b></div>
    <div class="ov-block"><span class="ov-label">下一步</span><span>${next?esc(label(next[0])):'已完成'}</span></div>
    <div class="ov-block"><span class="ov-label">完成</span><span>${done}/${entries.length}${failed?` · 失败 ${failed}`:''}</span></div>
    <button type="button" class="btn btn-mini" data-go-tasks>管理任务 →</button>
  </div>`;
  bindOverviewLink(grid);
}
function bindOverviewLink(grid){
  const btn=grid.querySelector('[data-go-tasks]');
  if(btn) btn.addEventListener('click',()=>document.querySelector('.nav-item[data-view="tasks"]')?.click());
}

function renderLogs(logs){
  const body=$('logBody');
  if(!logs.length){
    body.innerHTML='<div class="log-empty">暂无日志，开始运行后将在此显示实时进度。</div>';
    return;
  }
  // Only re-render when count changes
  if(logs.length===lastLogCount && body.querySelector('.log-line')) return;
  lastLogCount=logs.length;
  body.innerHTML = logs.map(l=>`<div class="log-line">
    <span class="log-ts">${esc(l.ts)}</span>
    <span class="log-level ${l.level}">${l.level}</span>
    <span class="log-msg">${esc(l.message)}</span>
  </div>`).join('');
  body.scrollTop=body.scrollHeight;
}

function renderShot(data, ts){
  if(!data){ return; }
  $('shotBody').innerHTML = `<img src="${data}" alt="实时画面">`;
  $('shotTs').textContent = ts ? new Date(ts*1000).toLocaleTimeString('zh-CN') : '';
  // template page image
  const ti=$('tplImage');
  ti.src=data; ti.style.display='block';
  $('tplShotEmpty').style.display='none';
}

function esc(s){ return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

/* ---------- 控制按钮：首页只运行当前账号 ---------- */
// 2026-12-19：按用户要求移除首页「运行账号」下拉与「切换游戏」按钮。
// 首页「开始运行」默认只跑当前前台账号（/api/run_current）；
// 「全部账号连续运行」移到「多账号」页的「运行全部账号」按钮。
function refreshCurrentAccount(c){
  const box=$('runCurrentHint'), nameEl=$('currentAccountName');
  const accounts=(c&&c.settings&&Array.isArray(c.settings.accounts))?c.settings.accounts:[];
  const uid=window._currentUid;
  const acc=(uid!==null&&uid!==undefined)?accounts.find(a=>a&&Number(a.user_id)===Number(uid)):null;
  const label=acc
    ? `${esc(acc.name||('账号 '+uid))}（用户 ${esc(uid)}）`
    : (uid!==null&&uid!==undefined?`用户 ${esc(uid)}（未在账号列表）`:'当前前台账号');
  if(box&&nameEl){ box.style.display=''; nameEl.textContent=label; }
  // 侧边栏账号摘要与 Hero 保持同步
  setText('accSwitchName',acc?(acc.name||('账号 '+uid)):(uid!==null&&uid!==undefined?`用户 ${uid}`:'当前前台账号'));
  setText('accSwitchUid',uid!==null&&uid!==undefined?`安卓用户 ${uid} · ${acc?'已登记':'未登记'}`:'未检测到前台用户');
  setText('accAvatar',acc?(acc.name||('账号 '+uid)).trim().charAt(0).toUpperCase()||'P':'P');
}
// 启动时拉取当前前台账号，用于首页展示（真正执行时服务端会再次探测）
(async function detectCurrentAccount(){
  try{
    const r=await API.get('/api/users');
    if(r&&r.current_user!==null&&r.current_user!==undefined) window._currentUid=r.current_user;
    if(cfgCache) refreshCurrentAccount(cfgCache);
  }catch(e){}
})();
$('btnStart').addEventListener('click',async()=>{
  const btn=$('btnStart');
  btn.disabled=true; // 防重复点击（请求往返期间也不允许再点）
  lastLogCount=0;
  // 只运行当前账号；服务端会探测前台 user_id 并精确匹配账号列表
  const r=await API.post('/api/run_current',{});
  toast(r.msg);
  if(r.ok){
    // 乐观切换：不再等 1.2s 轮询，停止按钮立刻可用
    $('btnStop').disabled=false;
    $('statusTitle').textContent='启动中…';
    $('statusStep').textContent='第一步：正在检测并启动模拟器…';
    poll();
  }else{
    btn.disabled=false; // 启动失败（如已在运行）则恢复
  }
});
$('btnStop').addEventListener('click',async()=>{
  const btn=$('btnStop');
  btn.disabled=true; // 防重复点停止
  const r=await API.post('/api/stop');
  toast(r.msg);
  if(r.ok){ $('statusTitle').textContent='正在停止…'; }
  else { btn.disabled=false; }
  poll();
});
$('btnClearLog').addEventListener('click',()=>{
  $('logBody').innerHTML='<div class="log-empty">日志已清空（下次刷新将恢复服务端记录）。</div>'; lastLogCount=0;
});
async function refreshShotNow(){
  const r=await API.post('/api/refresh_shot'); toast(r.msg||'已刷新');
  setTimeout(async()=>{ const s=await API.get('/api/screenshot'); if(s.data){lastShotData=s.data; renderShot(s.data,s.ts);} },600);
}
// 控制台隐藏独立顶栏，因此「实时画面」卡片内也提供同一刷新入口
['btnRefreshShot','btnRefreshShotPanel'].forEach(id=>{
  const el=$(id); if(el) el.addEventListener('click',refreshShotNow);
});

/* ---------- 任务完成后动作（仿 MAA） ---------- */
const COMPLETION_KEYS=['completion_return_home','completion_quit_game','completion_quit_emulator','completion_quit_app'];
function completionValues(){
  const out={};
  COMPLETION_KEYS.forEach(k=>{ const el=document.querySelector(`[data-completion="${k}"]`); out[k]=!!(el&&el.checked); });
  return out;
}
async function loadCompletion(){
  try{
    const r=await API.get('/api/completion');
    const once=!!r.once;
    const vals=(r.effective)||{};
    $('completionOnce').checked=once;
    COMPLETION_KEYS.forEach(k=>{ const el=document.querySelector(`[data-completion="${k}"]`); if(el) el.checked=!!vals[k]; });
  }catch(e){}
}
async function saveCompletion(){
  const once=$('completionOnce').checked;
  const settings=completionValues();
  const r=await API.post('/api/completion',{once,settings});
  if(!r.ok){ toast('保存失败：'+(r.msg||'')); return; }
  // 「仅当次」不写全局缓存，避免把临时覆盖误当成长期设置。
  if(!once && cfgCache && cfgCache.settings) Object.assign(cfgCache.settings,settings);
  toast(r.msg||'已保存');
}
document.addEventListener('change',(e)=>{
  if(e.target.matches('[data-completion]')||e.target.id==='completionOnce') saveCompletion();
});
$('btnClearCompletion').addEventListener('click',async()=>{
  const r=await API.post('/api/completion',{clear:true});
  toast(r.msg||'已清空');
  await loadCompletion();
});
loadCompletion();

/* ---------- 任务管理：紧凑列表 + 拖拽顺序 + 独立设置页 ---------- */
const DEFAULT_TASK_ORDER=[
  'task_free_packs','task_wonder_pick','task_daily_rewards',
  'task_shop_daily_gift','task_monthly_hourglass','task_gift_box',
  'task_give_cards','task_auto_battle','task_multi_battle','task_activity',
];
// 「礼物盒领取」已由「领取全部奖励」覆盖；「商店每日礼物」游戏已取消，任务管理页不再显示。
// 只隐藏界面行，后端任务与 config 开关保留；顺序保存时服务端会补全这两个 key，不会丢失配置。
const HIDDEN_TASK_ROWS = new Set(['task_gift_box','task_shop_daily_gift']);
function currentTaskOrder(c){
  const saved=Array.isArray(c.settings.task_order)?c.settings.task_order:[];
  const seen=new Set(), out=[];
  saved.forEach(k=>{ if(DEFAULT_TASK_ORDER.includes(k)&&!HIDDEN_TASK_ROWS.has(k)&&!seen.has(k)){seen.add(k);out.push(k);} });
  DEFAULT_TASK_ORDER.forEach(k=>{ if(!HIDDEN_TASK_ROWS.has(k)&&!seen.has(k)) out.push(k); });
  return out;
}
// 好友 chips：逐个添加、可单独删除；底层仍存数组到 give_friend_names。
// 隐藏 input[data-setting] 保存逗号串，兼容现有的"保存设置"统一提交逻辑。
function friendChipHtml(name){
  return `<span class="friend-chip" data-name="${esc(name)}">${esc(name)}<button type="button" class="friend-chip-x" data-remove-friend="${esc(name)}" title="删除">×</button></span>`;
}
function friendsHtml(key, v){
  const arr=Array.isArray(v)?v:[];
  const chips=arr.map(friendChipHtml).join('');
  return `<div class="field field-friends"><label>分送好友（逐个添加，可删除；按此顺序尝试）</label>
    <div class="friend-chips" data-friends="${key}">${chips}<input type="hidden" data-setting="${key}" value="${esc(arr.join(','))}"></div>
    <div class="friend-add"><input type="text" class="friend-add-input" placeholder="输入好友名字后点添加"><button type="button" class="btn btn-ghost friend-add-btn">添加</button></div>
    <div class="friend-note">需与游戏好友昵称一致（用作模板匹配名称），可添加任意多个作为筛选人。</div>
  </div>`;
}
function fieldHtml([key,label,type], v){
  if(type==='friends') return friendsHtml(key, v);
  if(type==='bool'){
    return `<div class="field field-inline"><label>${label}</label><label class="switch"><input type="checkbox" data-setting="${key}" ${v?'checked':''}><span class="slider"></span></label></div>`;
  }
  if(type.startsWith('select:')){
    const opts=type.slice(7).split(',').map(s=>{const [val,name]=s.split('=');return `<option value="${val}" ${v===val?'selected':''}>${name}</option>`;}).join('');
    return `<div class="field"><label>${label}</label><select data-setting="${key}">${opts}</select></div>`;
  }
  let val = Array.isArray(v) ? v.join(', ') : v;
  return `<div class="field"><label>${label}</label><input type="${type}" data-setting="${key}" value="${esc(val)}"></div>`;
}
function packOptionHtml(p,cur){
  return `<button class="pack-option ${cur===p.key?'selected':''}" data-pack="${p.key}" title="${esc(p.name)}">
    <img src="/assets/packs/${p.img}" alt="${esc(p.name)}"><span>${esc(p.name)}</span>
  </button>`;
}
function packDisplayName(key){
  const p=PACK_CATALOG.find(x=>x.key===key);
  return p?p.name:(key||'未设置');
}
/* 全局卡包选择页的「账号覆盖」提示：
   账号独立设置里若有与全局不同的抽卡卡包，运行该账号时会覆盖全局选择。
   此前界面不提示，导致全局选最新包、账号0仍按旧覆盖抽旧包。 */
function packOverrideNoteHtml(settings){
  const list=(settings&&settings.accounts)||[];
  const ov=list.filter(a=>{
    const ovs=a.overrides||{};
    return ovs.free_pack_choice && ovs.free_pack_choice!==settings.free_pack_choice;
  });
  if(!ov.length) return '';
  const rows=ov.map(a=>`<b>${esc(a.name||('账号 '+a.user_id))}</b> 单独设置为「${esc(packDisplayName((a.overrides||{}).free_pack_choice))}」`).join('；');
  return `<div class="note-card warn" style="margin-top:10px"><div class="note-ico">⚠</div><div>
    <b>注意：以下账号有独立的抽卡卡包设置，运行这些账号时不会使用上面选中的卡包</b>
    <p>${rows}</p>
    <p><button type="button" class="btn-mini" id="btnClearPackOverrides">让这些账号改为跟随此处选择</button>
    <span style="margin-left:8px">单独修改入口：多账号页 → 展开对应账号 → 每日免费抽卡 → 抽卡卡包。</span></p>
  </div></div>`;
}
function bindPackOverrideNote(root){
  const btn=root.querySelector('#btnClearPackOverrides');
  if(!btn) return;
  btn.addEventListener('click',async()=>{
    const settings=(cfgCache&&cfgCache.settings)||{};
    const accounts=Array.isArray(settings.accounts)?settings.accounts:[];
    accounts.forEach(a=>{ if(a.overrides) delete a.overrides.free_pack_choice; });
    const r=await API.post('/api/config',{settings:{accounts}});
    if(r&&r.ok!==false){
      syncAccountsCache(accounts);
      const wrap=$('taskDetailBody').querySelector('#packOverrideNoteWrap');
      if(wrap) wrap.innerHTML='';
      toast('已让所有账号跟随此处选择');
    }else toast('保存失败：'+(r&&r.msg||''));
  });
}
function packPickerHtml(cur){
  let html='';
  // 1) 首页当期包
  const home=PACK_CATALOG.filter(p=>p.group==='home');
  if(home.length) html+=`<div class="pack-group"><div class="pack-group-title">首页当期包（每日免费，可开封）</div><div class="pack-picker">${home.map(p=>packOptionHtml(p,cur)).join('')}</div></div>`;
  // 2) 特别系列：最初的伙伴（每周六赠送一次抽卡次数）—— 单独挑出、醒目标注
  const weekly=PACK_CATALOG.filter(p=>p.group==='weekly');
  if(weekly.length) html+=`<div class="pack-group pack-weekly"><div class="pack-group-title">🎁 特别系列 · 每周六赠送 1 次免费抽卡（单独挑出）</div><div class="pack-picker">${weekly.map(p=>packOptionHtml(p,cur)).join('')}</div><div class="pack-weekly-note">该包仅在每周六赠送一次抽卡机会；非周六或已用完时脚本会安全跳过，不会消耗沙漏。</div></div>`;
  // 3) 历史扩充组：按 A / B / C 系列分子组，各自可上下滚动
  const rest=PACK_CATALOG.filter(p=>p.group==='group');
  if(rest.length){
    html+=`<div class="pack-group"><div class="pack-group-title">其他扩充组（历史包可能无法获得，会安全跳过）</div>`;
    ['A','B','C'].forEach(s=>{
      const list=rest.filter(p=>p.series===s);
      if(!list.length) return;
      html+=`<div class="pack-subtitle">${s} 系列</div><div class="pack-picker">${list.map(p=>packOptionHtml(p,cur)).join('')}</div>`;
    });
    html+=`</div>`;
  }
  return html;
}
/* 稀有度选项（与游戏内筛选面板一致，含用户截图中全部 11 种 + 随机兜底） */
const RARITY_OPTIONS={
  crown:{label:'👑 皇冠',short:'皇冠',cls:'rar-crown'},
  rainbow2:{label:'🌈🌈 二星彩虹',short:'双彩虹',cls:'rar-rainbow'},
  rainbow1:{label:'🌈 一星彩虹',short:'彩虹',cls:'rar-rainbow'},
  star3:{label:'⭐⭐⭐ 三星',short:'★★★',cls:'rar-star'},
  star2:{label:'⭐⭐ 二星',short:'★★',cls:'rar-star'},
  star1:{label:'⭐ 一星',short:'★',cls:'rar-star'},
  diamond4:{label:'◆◆◆◆ 四菱形',short:'♦♦♦♦',cls:'rar-diamond'},
  diamond3:{label:'◆◆◆ 三菱形',short:'♦♦♦',cls:'rar-diamond'},
  diamond2:{label:'◆◆ 二菱形',short:'♦♦',cls:'rar-diamond'},
  diamond1:{label:'◆ 一菱形',short:'♦',cls:'rar-diamond'},
  promo:{label:'PROMO 宣传卡',short:'PROMO',cls:'rar-promo'},
  random:{label:'🎲 随机（兜底）',short:'随机',cls:'rar-random'},
};
function rarityPriorityHtml(cur){
  const list=Array.isArray(cur)?cur.slice():Object.keys(RARITY_OPTIONS);
  // 补齐缺失项（追加到末尾）
  Object.keys(RARITY_OPTIONS).forEach(k=>{ if(!list.includes(k)) list.push(k); });
  return `<div class="rarity-priority" id="rarityPriority">
    <div class="rp-hint">拖动调整稀有度优先级（越靠上越优先）；未获得卡(0数量)始终最优先。</div>
    <div class="rp-list" id="rpList">${
      list.map((k,i)=>{
        const o=RARITY_OPTIONS[k]||{label:k,short:k,cls:''};
        return `<div class="rp-item ${o.cls}" draggable="true" data-rarity="${k}">
          <span class="rp-handle">⠿</span><span class="rp-order">${i+1}</span>
          <span class="rp-label">${o.label}</span>
          <span class="rp-btns"><button class="rp-move" data-dir="up" title="上移">↑</button><button class="rp-move" data-dir="down" title="下移">↓</button></span>
        </div>`;
      }).join('')
    }</div>
  </div>`;
}
/* 统一指针拖拽排序：不依赖 HTML5 DnD（Qt WebEngine 下原生拖拽会被全局
   user-drag:none / selectstart 拦截，实测鼠标拖不动）。用 pointer 事件自己实现。 */
function bindPointerSort(root, rowSel, onChange, onCommit){
  if(!root || root.dataset.sortBound) return;
  root.dataset.sortBound='1';
  let drag=null;
  root.addEventListener('pointerdown',e=>{
    if(e.button!==0) return;
    const row=e.target.closest(rowSel);
    if(!row||!root.contains(row)) return;
    // 按钮、开关、输入框不触发拖拽
    if(e.target.closest('button,input,select,label.switch')) return;
    e.preventDefault();
    drag={row,startY:e.clientY,moved:false,id:e.pointerId};
    try{ row.setPointerCapture(e.pointerId); }catch(_){}
  });
  root.addEventListener('pointermove',e=>{
    if(!drag||e.pointerId!==drag.id) return;
    if(!drag.moved && Math.abs(e.clientY-drag.startY)<6) return;
    drag.moved=true;
    const rows=Array.from(root.querySelectorAll(rowSel)).filter(r=>r!==drag.row);
    let target=null;
    for(const r of rows){
      const b=r.getBoundingClientRect();
      if(e.clientY < b.top+b.height/2){ target=r; break; }
    }
    if(target) root.insertBefore(drag.row,target);
    else root.appendChild(drag.row);
    if(onChange) onChange();
  });
  const end=e=>{
    if(!drag || (e.pointerId!==undefined && e.pointerId!==drag.id)) return;
    const moved=drag.moved; drag=null;
    if(moved && onCommit) onCommit();
  };
  root.addEventListener('pointerup',end);
  root.addEventListener('pointercancel',end);
}
function bindRarityDrag(){
  const list=$('rpList'); if(!list) return;
  const renumber=()=>list.querySelectorAll('.rp-item').forEach((el,i)=>el.querySelector('.rp-order').textContent=i+1);
  bindPointerSort(list,'.rp-item',renumber,saveRarityPriority);
  list.querySelectorAll('.rp-move').forEach(btn=>{
    btn.addEventListener('click',()=>{
      const items=list.querySelectorAll('.rp-item');
      const el=btn.closest('.rp-item');
      const j=Array.from(items).indexOf(el);
      const target=btn.dataset.dir==='up'?j-1:j+1;
      if(target<0||target>=items.length) return;
      if(btn.dataset.dir==='up') list.insertBefore(el, items[target]);
      else list.insertBefore(items[target], el);
      renumber(); saveRarityPriority();
    });
  });
}
async function saveRarityPriority(){
  const list=$('rpList'); if(!list) return;
  const order=Array.from(list.querySelectorAll('.rp-item')).map(el=>el.dataset.rarity);
  await API.post('/api/config',{settings:{wonder_rarity_priority:order}});
  if(cfgCache&&cfgCache.settings) cfgCache.settings.wonder_rarity_priority=order;
  toast('稀有度优先级已保存');
}

async function loadTaskToggles(){
  const c=await API.get('/api/config'); cfgCache=c;
  if(!PACK_CATALOG.length){
    try{ const r=await API.get('/api/packs'); PACK_CATALOG=r.packs||[]; }catch(e){ PACK_CATALOG=[]; }
  }
  $('taskCards').innerHTML=currentTaskOrder(c).map(k=>{
    const m=TASK_META[k]||{ico:'▣',name:k};
    const on=!!c.settings[k];
    return `<div class="task-row ${on?'':'is-off'}" data-task="${k}" draggable="true" title="拖动可调整执行顺序">
      <div class="tr-name"><span class="task-ico">${m.ico}</span><b>${esc(m.name)}</b></div>
      <div class="tr-actions">
        <button class="btn btn-mini run-one-btn" data-run-one="${k}" title="忽略开关，单独运行此任务">▶ 单独运行</button>
        <button class="btn btn-mini settings-btn" data-open-settings="${k}">⚙ 设置</button>
        <label class="switch" title="${on?'已开启':'已关闭'}"><input type="checkbox" data-cfg="${k}" ${on?'checked':''}><span class="slider"></span></label>
      </div>
    </div>`;
  }).join('');
  // Clash VPN 是启动前置开关，不是任务，固定排在末尾且不参与顺序调整
  $('clashCardBox').innerHTML=`<div class="task-row clash-row ${c.settings.use_clash?'':'is-off'}">
    <div class="tr-name"><span class="task-ico">🛡️</span><b>启动前开启 Clash VPN</b></div>
    <div class="tr-actions"><label class="switch"><input type="checkbox" data-cfg="use_clash" ${c.settings.use_clash?'checked':''}><span class="slider"></span></label></div>
  </div>`;
  renderNetworkMode();

  // 单独运行（重渲染后重新绑定）
  $('taskCards').querySelectorAll('[data-run-one]').forEach(btn=>{
    btn.addEventListener('click',async()=>{
      const r=await API.post('/api/run_task',{task:btn.dataset.runOne});
      toast(r.msg);
      if(r.ok){
        document.querySelector('.nav-item[data-view="dashboard"]')?.click();
        lastLogCount=0; poll();
      }
    });
  });
  // 设置 -> 独立详情页
  $('taskCards').querySelectorAll('[data-open-settings]').forEach(btn=>{
    btn.addEventListener('click',()=>openTaskSettings(btn.dataset.openSettings));
  });
  bindTaskDrag();
}

/* ---------- 网络模式：PTCG 走代理 / 明日方舟直连 ---------- */
let netModeState = null;
async function renderNetworkMode(){
  const box=$('networkModeBox');
  if(!box) return;
  let s={mode:'unknown',vpn:false,proxies:{},ptcg_running:false,arknights_running:false};
  try{ s=await API.get('/api/network_mode')||s; }catch(e){}
  netModeState=s;
  const mode=s.mode||'unknown';
  const label=mode==='proxy'?'代理模式（PTCG）':mode==='direct'?'直连模式（明日方舟）':'混合/未知';
  const cls=mode==='proxy'?'proxy':mode==='direct'?'direct':'mixed';
  const proxyUsers=(s.proxy_users||[]).join('、')||'无';
  box.innerHTML=`<div class="netmode-card ${cls}">
    <div class="nm-head">
      <span class="nm-ico">🌐</span>
      <b>网络模式</b>
      <span class="nm-badge ${cls}">${esc(label)}</span>
    </div>
    <p class="nm-desc">PTCG Pocket 需要 http_proxy 走代理；明日方舟需要 Clash 开着（解析网关域名）但不能有 http_proxy。运行 PTCG 任务时自动切代理，任务结束自动清代理（Clash 保持开启）。助手启动与方舟启动都不介入网络。</p>
    <div class="nm-meta">VPN：${s.vpn?'已连接':'未连接'}　代理用户：${esc(proxyUsers)}　PTCG：${s.ptcg_running?'运行中':'未运行'}　方舟：${s.arknights_running?'运行中':'未运行'}</div>
    <div class="nm-actions">
      <button class="btn btn-mini" data-netmode="proxy">切换到代理（PTCG）</button>
      <button class="btn btn-mini" data-netmode="direct">切换到直连（明日方舟）</button>
      <label class="nm-auto" title="开启后，PTCG 任务启动前自动切代理；助手启动自动切直连">
        <input type="checkbox" data-cfg="network_auto_switch" ${cfgCache?.settings?.network_auto_switch?'checked':''}> 自动切换
      </label>
    </div>
  </div>`;
  box.querySelectorAll('[data-netmode]').forEach(btn=>{
    btn.addEventListener('click',async()=>{
      const r=await API.post('/api/set_network_mode',{mode:btn.dataset.netmode});
      toast(r.msg||'已发送切换请求');
      if(r.ok) setTimeout(renderNetworkMode,3500);
    });
  });
  // data-cfg 由全局事件委托统一处理，此处不再重复绑定，避免重复写配置。
}

/* 拖拽调整任务执行顺序：放下后立刻持久化到 config.json */
function bindTaskDrag(){
  bindPointerSort($('taskCards'),'.task-row',null,saveTaskOrder);
}
async function saveTaskOrder(){
  const order=Array.from($('taskCards').querySelectorAll('.task-row')).map(r=>r.dataset.task);
  const r=await API.post('/api/task_order',{order});
  if(cfgCache&&cfgCache.settings) cfgCache.settings.task_order=r.order||order;
  toast(r.ok?'任务顺序已保存到执行流程':'保存失败：'+(r.msg||''));
}
$('btnResetOrder').addEventListener('click',async()=>{
  const r=await API.post('/api/task_order',{order:DEFAULT_TASK_ORDER});
  if(cfgCache&&cfgCache.settings) cfgCache.settings.task_order=r.order||DEFAULT_TASK_ORDER;
  toast('已恢复默认顺序'); loadTaskToggles();
});

/* ---------- 任务设置独立页面 ---------- */
function showView(id,title,sub,navView){
  document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
  $(id).classList.add('active');
  $('viewTitle').textContent=title;
  $('viewSub').textContent=sub;
  const nv=navView||(id.replace(/^view-/,''));
  document.querySelectorAll('.nav-item').forEach(b=>b.classList.toggle('active',b.dataset.view===nv));
  updateTopbar();
}
async function openTaskSettings(key){
  const c=await API.get('/api/config'); cfgCache=c;
  const m=TASK_META[key]||{ico:'▣',name:key};
  const fields=TASK_SETTINGS[key]||[];
  const hasPack=(key==='task_free_packs');
  let html='';
  if(hasPack) html+=`<div class="panel"><div class="panel-head"><h3>选择卡包</h3></div><div class="panel-body">
    <div class="field"><label>选择要抽的卡包（点击图片选择）</label></div>
    <div id="packPicker">${packPickerHtml(c.settings.free_pack_choice)}</div>
    <div id="packOverrideNoteWrap">${packOverrideNoteHtml(c.settings)}</div></div></div>`;
  if(key==='task_wonder_pick') html+=`<div class="note-card"><div class="note-ico">ⓘ</div><div>
    <b>得卡挑战怎么选？</b>
    <p>体力数就是稀有度代理：1点=1钻，2点=最高2钻（普通卡），3点=1星/4钻ex，4点=2星，无需手动排优先级。<br>
    · <b>跳过已拥有</b>：只挑战未获得卡，已拥有的机会一律不碰；<br>
    · <b>未获得优先</b>（默认）：先挑未获得；已拥有的高星只在没有更好选择时才拿；<br>
    · <b>高星优先</b>：高星排第一，即使已经拥有也主动挑战。<br>
    黄色沙漏只在「有未抽到的卡但体力不足」时才会用，普通卡不会消耗沙漏。</p>
  </div></div>`;
  if(key==='task_auto_battle'){
    // 模式选择共用；随机/分级各自的循环、上限、重战、超时分开显示与保存，
    // 避免切换模式后沿用另一模式的参数。
    html+=`<div class="panel"><div class="panel-head"><h3>本次运行模式</h3></div><div class="panel-body settings-grid">
      ${fieldHtml(fields[0],c.settings[fields[0][0]])}
      <div class="field"><label>提示</label><div class="section-hint">下方两个模式的设置互相独立；只读取所选模式的参数。页面修改后自动保存。</div></div>
    </div></div>`;
    for(const [mode,title,ico] of [['random','随机对战设置','🎲'],['ranked','分级对战设置','🏆']]){
      const list=fields.slice(1).filter(f=>f[0].startsWith(`battle_${mode}_`));
      html+=`<div class="panel"><div class="panel-head"><h3>${ico} ${title}</h3></div><div class="panel-body settings-grid">
        ${list.map(f=>fieldHtml(f,c.settings[f[0]])).join('')}</div></div>`;
    }
  }else if(fields.length) html+=`<div class="panel"><div class="panel-head"><h3>专属设置</h3></div><div class="panel-body settings-grid">
    ${fields.map(f=>fieldHtml(f,c.settings[f[0]])).join('')}</div></div>`;
  if(!html) html='<div class="note-card"><div><b>该任务暂无专属设置</b><p>使用默认参数即可，开关与单独运行都在任务管理页。</p></div></div>';
  $('taskDetailBody').innerHTML=html;
  $('taskDetailTitle').textContent=m.ico+' '+m.name+' · 设置';
  showView('view-task-detail','任务设置',m.name,'tasks');
  $('taskDetailBody').querySelectorAll('[data-pack]').forEach(btn=>{
    btn.addEventListener('click',async()=>{
      const choice=btn.dataset.pack;
      await API.post('/api/config',{settings:{free_pack_choice:choice}});
      if(cfgCache&&cfgCache.settings) cfgCache.settings.free_pack_choice=choice;
      $('taskDetailBody').querySelectorAll('[data-pack]').forEach(b=>b.classList.toggle('selected',b===btn));
      const wrap=$('taskDetailBody').querySelector('#packOverrideNoteWrap');
      if(wrap&&cfgCache&&cfgCache.settings){ wrap.innerHTML=packOverrideNoteHtml(cfgCache.settings); bindPackOverrideNote(wrap); }
      toast('已选择卡包：'+btn.getAttribute('title'));
    });
  });
  bindPackOverrideNote($('taskDetailBody'));
}
$('btnBackTasks').addEventListener('click',()=>{
  showView('view-tasks','任务管理','拖动任务行可调整执行顺序；点「设置」进入单独页面修改参数');
  loadTaskToggles();
});
loadTaskToggles();
// 启动时同步控制台账号选择器（多账号页保存后也会同步）
(async function initRunTargets(){
  try{ const c=await API.get('/api/config'); cfgCache=c; refreshCurrentAccount(c); }catch(e){}
})();
// 开关与设置项的事件委托（全局绑定一次，适配动态重渲染）
document.addEventListener('change',async(e)=>{
  const el=e.target;
  if(el.matches('[data-cfg]')){
    await API.post('/api/config',{settings:{[el.dataset.cfg]:el.checked}});
    if(cfgCache&&cfgCache.settings) cfgCache.settings[el.dataset.cfg]=el.checked;
    const row=el.closest('.task-row'); if(row) row.classList.toggle('is-off',!el.checked);
    toast('已保存：'+(el.checked?'开启':'关闭'));
  }else if(el.matches('[data-setting]')){
    let val;
    if(el.type==='checkbox') val=el.checked;
    else if(el.type==='number') val=Number(el.value);
    else if(el.dataset.setting==='give_friend_names') val=el.value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);
    else val=el.value;
    const r=await API.post('/api/config',{settings:{[el.dataset.setting]:val}});
    if(cfgCache&&cfgCache.settings) cfgCache.settings[el.dataset.setting]=val;
    toast(r.ok?'已自动保存':'保存失败：'+(r.msg||''));
  }
});

// 好友 chips：添加 / 删除。直接写后端并同步隐藏 input + cfgCache，
// 因此在任务详情弹窗和设置页两处都即时生效。
async function saveFriendChips(box){
  const key=box.dataset.friends;
  const names=[...box.querySelectorAll('.friend-chip')].map(el=>el.dataset.name).filter(Boolean);
  box.querySelector('input[type=hidden]').value=names.join(',');
  const r=await API.post('/api/config',{settings:{[key]:names}});
  if(cfgCache&&cfgCache.settings) cfgCache.settings[key]=names;
  toast(r.ok?'已保存好友':'保存失败：'+(r.msg||''));
  return r.ok;
}
document.addEventListener('click',async(e)=>{
  const addBtn=e.target.closest('.friend-add-btn');
  if(addBtn){
    const add=addBtn.closest('.friend-add');
    const inp=add&&add.querySelector('.friend-add-input');
    const box=add&&add.parentElement.querySelector('.friend-chips');
    if(!inp||!box) return;
    const name=(inp.value||'').trim();
    if(!name){toast('请输入好友名字');return;}
    const existing=[...box.querySelectorAll('.friend-chip')].map(el=>el.dataset.name);
    if(existing.includes(name)){toast('该好友已在列表中');inp.value='';return;}
    const wrap=document.createElement('div'); wrap.innerHTML=friendChipHtml(name);
    box.insertBefore(wrap.firstElementChild, box.querySelector('input[type=hidden]'));
    inp.value='';
    await saveFriendChips(box);
    return;
  }
  const rm=e.target.closest('.friend-chip-x');
  if(rm){
    const chip=rm.closest('.friend-chip');
    const box=chip&&chip.closest('.friend-chips');
    if(!box) return;
    chip.remove();
    await saveFriendChips(box);
  }
});
document.addEventListener('keydown',async(e)=>{
  if(e.key!=='Enter') return;
  const inp=e.target.closest('.friend-add-input');
  if(!inp) return;
  e.preventDefault();
  const add=inp.closest('.friend-add'), addBtn=add&&add.querySelector('.friend-add-btn');
  if(addBtn) addBtn.click();
});

/* ---------- 模板框选 ---------- */
let cropStart=null, cropRect=null;
const wrap=$('tplCropWrap'), cropBox=$('cropBox'), imgEl=$('tplImage');
function imgPoint(e){
  const r=imgEl.getBoundingClientRect();
  const natural={w:imgEl.naturalWidth,h:imgEl.naturalHeight};
  const scale=natural.w/r.width;
  let x=(e.clientX-r.left)*scale, y=(e.clientY-r.top)*scale;
  x=Math.max(0,Math.min(natural.w,x)); y=Math.max(0,Math.min(natural.h,y));
  return {x,y,scale};
}
imgEl.addEventListener('mousedown',e=>{
  e.preventDefault(); const p=imgPoint(e); cropStart=p;
  cropBox.style.display='block'; cropBox.style.left=(p.x/p.scale)+'px'; cropBox.style.top=(p.y/p.scale)+'px';
  cropBox.style.width='0'; cropBox.style.height='0';
});
imgEl.addEventListener('mousemove',e=>{
  if(!cropStart) return; const p=imgPoint(e);
  const x=Math.min(cropStart.x,p.x), y=Math.min(cropStart.y,p.y);
  const w=Math.abs(p.x-cropStart.x), h=Math.abs(p.y-cropStart.y);
  cropRect={x:Math.round(x),y:Math.round(y),w:Math.round(w),h:Math.round(h)};
  cropBox.style.left=(x/p.scale)+'px'; cropBox.style.top=(y/p.scale)+'px';
  cropBox.style.width=(w/p.scale)+'px'; cropBox.style.height=(h/p.scale)+'px';
  $('tplCoords').textContent=`框选区域：x=${cropRect.x}, y=${cropRect.y}, w=${cropRect.w}, h=${cropRect.h}`;
});
window.addEventListener('mouseup',()=>{ if(cropStart) cropStart=null; });

$('btnSaveTpl').addEventListener('click',async()=>{
  const name=$('tplName').value.trim();
  if(!name){toast('请输入模板名称');return;}
  if(!cropRect||cropRect.w<5||cropRect.h<5){toast('请先在图片上框选区域');return;}
  const r=await API.post('/api/save_template',{name,region:cropRect});
  toast(r.msg); if(r.ok){ refreshTemplates(); $('tplName').value=''; }
});

async function refreshTemplates(){
  const r=await API.get('/api/templates');
  const list=$('tplList');
  if(!r.templates.length){ list.innerHTML='<div class="tpl-empty">暂无模板。使用左侧框选工具创建，或直接用像素启发式判断。</div>'; return; }
  list.innerHTML=r.templates.map(t=>`<div class="tpl-item">
    <div><b>${esc(t.name)}</b><div class="tpl-meta">${t.width}×${t.height}</div></div>
    <span class="task-badge">已就绪</span>
  </div>`).join('');
}

/* ---------- 设置 ---------- */
const SETTINGS_SCHEMA={
  settingsCore:[
    ['emulator_auto_start','模拟器未启动时自动拉起 MuMu','bool'],
    ['adb_path','adb.exe 路径','text'],['device','设备地址（留空自动探测）','text'],
    ['emulator_cli_path','MuMu 启动程序 mumu-cli.exe 路径','text'],
    ['emulator_vmindex','MuMu 实例编号','number'],
    ['emulator_start_timeout','模拟器启动等待上限(秒)','number'],
    ['game_package','游戏包名','text'],['clash_package','Clash 包名','text'],
    ['screen_width','屏幕宽度','number'],['screen_height','屏幕高度','number'],
  ],
  settingsSafety:[
    ['global_timeout','全局超时（秒）','number'],['step_timeout','单步超时（秒）','number'],
    ['max_retry_per_step','单步重试上限','number'],['max_action_per_task','单任务动作上限','number'],
    ['stuck_frame_threshold','卡住判定帧数','number'],['match_threshold','模板匹配阈值(0-1)','number'],
  ],
};
// 每个任务的专属设置字段（与任务一一对应，直接内嵌在任务卡片内）
const TASK_SETTINGS={
  task_daily_rewards:[
    ['claim_all_include_giftbox','包含右上角礼物盒（好友赠送礼物 + 自动开包）','bool'],
    ['claim_row_buttons','行内逐条「领取」兜底（默认关；开启会点多次，多为护照锁定项）','bool'],
  ],
  task_free_packs:[
    ['pack_max_times','最多开封包数','number'],
    ['never_spend_hourglass','绝不消耗彩色沙漏（抽卡加速道具）','bool'],
  ],
  task_wonder_pick:[
    ['wonder_owned_high_policy','已拥有(数量>0)高星卡的处理','select:skip=跳过已拥有·只挑未获得,backup=未获得优先·已拥有高星备选,want=高星优先·已拥有也想要'],
    ['wonder_skip_ended','跳过「已结束」的机会（红色浮层/可复活）','bool'],
    ['wonder_pick_max_times','单次最多挑战次数（含用沙漏的次数）','number'],
    ['wonder_random_fallback','体力满、无数量0的卡且无高稀有度卡时仍然抽卡','bool'],
    ['wonder_use_hourglass','有未抽到的卡但体力不足时，消耗黄色沙漏抽卡（关闭则体力不足时直接跳过得卡挑战）','bool'],
    ['wonder_hourglass_max_per_run','其中最多允许用沙漏补的次数','number'],
  ],
  task_monthly_hourglass:[
    ['monthly_allow_spend','实际兑换（关=仅识别不消耗；开=真正用券兑换）','bool'],
    ['monthly_buy_color','月度兑换彩色开包沙漏','bool'],
    ['monthly_buy_yellow','月度兑换黄色挑战沙漏','bool'],
    ['monthly_spend_cap','月度兑换券上限（安全）','number'],
  ],
  task_give_cards:[
    ['give_friend_names','','friends'],
    ['give_prefer_unlogged','优先送对方未登录的卡 / 未集齐(黑字)卡包','bool'],
    ['give_max_per_run','最多赠送人数（每位好友每天1张）','number'],
    ['give_fallback_other','找不到设置好友时，送给其他好友（默认关，防误送；关闭=只送名单好友，最后一张也送）','bool'],
    ['give_min_stock','只送持有≥此张数的卡（仅在“送其他好友”开启时生效；关闭时剩余0张也可送）','number'],
  ],
  task_activity:[
    ['activity_do_battle','完成活动中的对战任务','bool'],
    ['activity_do_give','完成活动中的分送任务','bool'],
    ['activity_claim_rewards','做完后领取红色感叹号标记的奖励','bool'],
    ['activity_scan_screens','活动页最多扫描屏数','number'],
  ],
  task_auto_battle:[
    ['battle_mode','本次运行的对战模式','select:random=随机对战,ranked=分级对战'],
    ['battle_random_tier','随机 · 挑战级别（起点）','select:beginner=初级,intermediate=中级,advanced=高级,elite=精英'],
    ['battle_random_tier_mode','随机 · 级别挑战方式','select:single=只打选定级别,progressive=完成该级别全部课题后自动进入下一级别'],
    ['battle_random_auto_toggle','随机 · 进战前勾选游戏内自动对战','bool'],
    ['battle_random_rematch_on_loss','随机 · 战败后自动再战','bool'],
    ['battle_random_challenge_rematch','随机 · 课题未完成时继续打（替代旧循环对战）','bool'],
    ['battle_random_result_timeout','随机 · 单场结果等待超时(秒)','number'],
    ['battle_random_max_seconds','随机 · 单次最长运行(秒，到点自动中止)','number'],
    ['battle_random_no_progress_limit','随机 · 同档连续N场进度不增则提前结束','number'],
    ['battle_ranked_auto_toggle','分级 · 进战前勾选游戏内自动对战','bool'],
    ['battle_ranked_rematch_on_loss','分级 · 战败后自动再战（领到首通奖励后不再重战）','bool'],
    ['battle_ranked_result_timeout','分级 · 单场结果等待超时(秒)','number'],
    ['battle_ranked_max_seconds','分级 · 单次最长运行(秒，到点自动中止)','number'],
  ],
  task_multi_battle:[
    ['battle_multi_mode','对战类型','select:auto=自动（优先活动对战赛，无活动则随机对战赛）,event=活动对战赛,random=随机对战赛'],
    ['battle_multi_matches','场数（每场进入对战后立即投降）','number'],
    ['battle_multi_wait_seconds','单场匹配/加载等待上限(秒)','number'],
    ['battle_multi_max_seconds','单次最长运行(秒，到点自动中止)','number'],
  ],
};
let PACK_CATALOG=[];  // 从 /api/packs 异步加载（首页包 + 扩充组包）
async function loadSettings(){
  const c=await API.get('/api/config'); cfgCache=c;
  for(const [container,fields] of Object.entries(SETTINGS_SCHEMA)){
    if(!$(container)) continue;
    $(container).innerHTML=fields.map(([key,label,type])=>{
      const v=c.settings[key];
      if(type==='friends') return friendsHtml(key, v);
      if(type==='bool'){
        return `<div class="field"><label>${label}</label><label class="switch"><input type="checkbox" data-setting="${key}" ${v?'checked':''}><span class="slider"></span></label></div>`;
      }
      if(type.startsWith('select:')){
        const opts=type.slice(7).split(',').map(s=>{const [val,name]=s.split('=');return `<option value="${val}" ${v===val?'selected':''}>${name}</option>`;}).join('');
        return `<div class="field"><label>${label}</label><select data-setting="${key}">${opts}</select></div>`;
      }
      let val = Array.isArray(v) ? v.join(', ') : v;
      return `<div class="field"><label>${label}</label><input type="${type}" data-setting="${key}" value="${esc(val)}"></div>`;
    }).join('');
  }
}
$('btnSaveSettings').addEventListener('click',async()=>{
  const settings={};
  document.querySelectorAll('#view-settings [data-setting]').forEach(el=>{
    const key=el.dataset.setting;
    if(key==='give_friend_names'){
      settings[key]=el.value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);
    } else if(el.type==='checkbox') settings[key]=el.checked;
    else if(el.type==='number') settings[key]=Number(el.value);
    else settings[key]=el.value;
  });
  const r=await API.post('/api/config',{settings});
  $('saveHint').textContent = r.ok?'✓ 已保存':(r.msg||'');
  toast(r.msg||'设置已保存');
  // 同步已改动的全局设置到缓存，不清空：避免随后进入多账号页读到空 accounts
  if(r.ok && cfgCache && cfgCache.settings) Object.assign(cfgCache.settings, settings);
});

/* ---------- 多账号（应用分身）管理 ----------
   MuMu 应用分身是安卓多用户：同一包名、不同 user_id。
   每个账号可覆盖任意设置字段，未覆盖的沿用全局默认。 */
let accIndex = -1;
let scannedUsers = null;
let weeklyPackStatus = null;  // 各账号本周特别包独立计数状态

// 账号独立设置分组：与任务管理页保持一致。
// 「礼物盒领取」已收进「领取全部奖励」分组；游戏已取消「每日商店礼物」，
// 该入口整体隐藏（任务行/账号分组/设置项均不显示，config 中默认关闭）。
const ACCOUNT_HIDDEN_GROUPS = new Set(['task_gift_box','task_shop_daily_gift']);
const ACCOUNT_GROUPS = Object.keys(TASK_META).filter(key=>!ACCOUNT_HIDDEN_GROUPS.has(key)).map(key=>{
  const meta=TASK_META[key];
  const list=(TASK_SETTINGS[key]||[]).slice();
  // 抽卡卡包在任务设置页是单独的图片选择器，账号视图里用下拉框紧凑呈现
  if(key==='task_free_packs') list.push(['free_pack_choice','抽卡卡包','pack']);
  return {key, ico:meta.ico, name:meta.name, fields:list};
});

function saveAccounts(accounts, multi){
  return API.post('/api/config',{settings:{accounts, multi_account:multi}});
}

// 保存后必须同步缓存，绝不能把 cfgCache 置空：
// 账号列表/开关/删除都从 cfgCache.settings.accounts 取数组，若为空会得到 []，
// 进而把空数组写盘造成账号丢失，界面表现为「点着点着只剩一个/全没了」。
function syncAccountsCache(accounts){
  if(!cfgCache) cfgCache={settings:{}};
  if(!cfgCache.settings) cfgCache.settings={};
  cfgCache.settings.accounts=accounts;
}

async function loadAccounts(){
  const c=await API.get('/api/config'); cfgCache=c;
  const accounts=Array.isArray(c.settings.accounts)?c.settings.accounts:[];
  $('accMultiEnabled').checked=!!c.settings.multi_account;
  // 各账号本周特别包计数（按账号+ISO周独立）
  try{ const wp=await API.get('/api/weekly_pack'); weeklyPackStatus=wp||null; }catch(e){ weeklyPackStatus=null; }
  refreshCurrentAccount(c);
  renderAccountList(accounts);
  if(accIndex>=0 && accIndex<accounts.length) renderAccountDetail(accounts[accIndex]);
  else { accIndex=-1; $('accEditTitle').textContent='账号独立设置';
    $('accountDetailBody').innerHTML='<div class="section-hint">请先在上方选择一个账号，再编辑它的独立设置。</div>'; }
}

function renderAccountList(accounts){
  const box=$('accountList');
  if(!accounts.length){ box.innerHTML='<div class="section-hint">还没有账号。点「添加账号」或先「扫描分身用户」自动创建。</div>'; return; }
  box.innerHTML=accounts.map((a,i)=>{
    const uid=a.user_id;
    // 本周特别包：每个账号独立计数，徽标直接反映该号本周是否已抽
    // 兼容后端「账号X」与「账号 X」两种命名，按 user_id 兜底查找
    const wpMap=weeklyPackStatus&&weeklyPackStatus.accounts?weeklyPackStatus.accounts:null;
    const wpEntry=wpMap?(wpMap[a.name]||wpMap['账号 '+uid]||wpMap['账号'+uid]||null):null;
    const wpBadge=wpEntry
      ? `<span class="weekly-badge ${wpEntry.done?'done':''}">本周特别包 ${wpEntry.done?'已抽✓':'未抽'}</span>`
      : '';
    return `<div class="account-row ${i===accIndex?'selected':''}" data-acc="${i}">
      <span class="acc-icon">♙</span>
      <span class="acc-info"><b>${esc(a.name||('账号 '+uid))}</b><span class="section-hint">用户 ${esc(uid)} · ${a.enabled===false?'未启用':'已启用'} ${wpBadge}</span></span>
      <span class="acc-actions">
        <button type="button" class="btn-run-account" data-acc-run="${i}" title="只运行这个账号的完整日常">运行</button>
        <label class="switch" title="启用该账号"><input type="checkbox" data-acc-enabled="${i}" ${a.enabled!==false?'checked':''}><span class="slider"></span></label>
        <button type="button" class="btn-remove-account" data-acc-remove="${i}">删除</button>
      </span>
    </div>`;
  }).join('');
  box.querySelectorAll('[data-acc]').forEach(row=>{
    row.addEventListener('click',e=>{
      // 操作区（开关/删除）不触发选中，避免点按钮时误切换账号
      if(e.target.closest('.acc-actions')) return;
      const idx=Number(row.dataset.acc);
      // 点已选中的账号 → 折叠（收起它的独立设置）；点未选中的 → 展开
      accIndex = (accIndex===idx) ? -1 : idx;
      const cur=cfgCache&&Array.isArray(cfgCache.settings.accounts)?cfgCache.settings.accounts:[];
      renderAccountList(cur);
      if(accIndex>=0) renderAccountDetail(cur[accIndex]);
      else { $('accEditTitle').textContent='账号独立设置';
        $('accountDetailBody').innerHTML='<div class="section-hint">已折叠。点上方某个账号行展开它的独立设置。</div>'; }
    });
  });
  box.querySelectorAll('[data-acc-enabled]').forEach(el=>{
    el.addEventListener('change',async()=>{
      const cur=cfgCache&&Array.isArray(cfgCache.settings.accounts)?cfgCache.settings.accounts:[];
      const i=Number(el.dataset.accEnabled);
      if(cur[i]) cur[i].enabled=el.checked;
      await saveAccounts(cur,$('accMultiEnabled').checked);
      syncAccountsCache(cur); refreshCurrentAccount(cfgCache); toast('已保存');
    });
  });
  box.querySelectorAll('[data-acc-run]').forEach(el=>{
    el.addEventListener('click',async e=>{
      e.stopPropagation();
      const idx=Number(el.dataset.accRun);
      const cur=cfgCache&&Array.isArray(cfgCache.settings.accounts)?cfgCache.settings.accounts:[];
      if(!cur[idx]) return;
      const r=await API.post('/api/run_account',{index:idx});
      toast(r.msg);
      if(r.ok){
        // 与单任务一致：切回控制台看实时日志与任务卡片
        document.querySelector('.nav-item[data-view="dashboard"]')?.click();
        lastLogCount=0; poll();
      }
    });
  });
  box.querySelectorAll('[data-acc-remove]').forEach(el=>{
    el.addEventListener('click',async e=>{
      e.stopPropagation();
      // 二次点击确认，避免误删；不依赖浏览器 confirm（内嵌窗口不保证弹出）
      if(el.dataset.confirming!=='1'){
        el.dataset.confirming='1';
        el.classList.add('confirming');
        el.textContent='确认删除';
        clearTimeout(el._confirmTimer);
        el._confirmTimer=setTimeout(()=>{
          if(el.isConnected){ el.dataset.confirming=''; el.classList.remove('confirming'); el.textContent='删除'; }
        },3000);
        return;
      }
      const cur=cfgCache&&Array.isArray(cfgCache.settings.accounts)?cfgCache.settings.accounts:[];
      cur.splice(Number(el.dataset.accRemove),1);
      accIndex=-1;
      await saveAccounts(cur,$('accMultiEnabled').checked);
      syncAccountsCache(cur); renderAccountList(cur); refreshCurrentAccount(cfgCache);
      $('accountDetailBody').innerHTML='<div class="section-hint">请先在上方选择一个账号，再编辑它的独立设置。</div>';
      toast('已删除账号');
    });
  });
}

async function renderAccountDetail(acc){
  if(!acc){return;}
  $('accEditTitle').textContent=`「${acc.name||('账号 '+acc.user_id)}」独立设置`;
  const c=cfgCache||await API.get('/api/config'); cfgCache=c;
  const vals=Object.assign({}, c.settings, acc.overrides||{});
  if(!PACK_CATALOG.length){
    try{ const r=await API.get('/api/packs'); PACK_CATALOG=r.packs||[]; }catch(e){ PACK_CATALOG=[]; }
  }
  // 每个任务一个折叠栏，同类设置收在一起，不再平铺成一长串
  const groupsHtml=ACCOUNT_GROUPS.map(g=>{
    const fields=g.fields.map(f=>{
      if(f[2]==='pack'){
        const ovs=acc.overrides||{};
        const inherited=!Object.prototype.hasOwnProperty.call(ovs,f[0]);
        const curKey=inherited?(c.settings[f[0]]||''):ovs[f[0]];
        const opts=`<option value="" ${inherited?'selected':''}>跟随全局（${esc(packDisplayName(c.settings[f[0]]))}）</option>`
          +PACK_CATALOG.map(p=>`<option value="${esc(p.key)}" ${curKey===p.key?'selected':''}>${esc(p.name)}</option>`).join('');
        return `<div class="field"><label>${f[1]}</label><select data-setting="${f[0]}">${opts}</select></div>`;
      }
      return fieldHtml(f, vals[f[0]]);
    }).join('');
    return `<details class="acc-group">      <summary>
        <span>${g.ico}</span><span>${esc(g.name)}（${g.fields.length} 项）</span>
        <span class="acc-override-tag" title="此开关只覆盖当前账号，不影响其它账号">账号覆盖</span>
        <label class="switch acc-task-switch" title="覆盖全局开关：勾选=该账号运行此任务；取消=该账号跳过，其它账号不变">
          <input type="checkbox" data-acc-task="${g.key}" ${vals[g.key]?'checked':''}><span class="slider"></span>
        </label>
      </summary>
      <div class="acc-group-body">${fields||'<div class="section-hint">该任务没有独立设置项，只需用右侧开关控制该账号是否运行。</div>'}</div></details>`;
  }).join('');
  const html=`<div class="settings-grid" style="margin-bottom:14px">
      <div class="field"><label>账号名称</label><input type="text" data-acc-name value="${esc(acc.name||'')}"></div>
      <div class="field"><label>安卓用户 ID（user_id）</label><input type="number" data-acc-uid value="${esc(acc.user_id)}"></div>
    </div>
    <div class="section-hint" style="margin:8px 0 12px">每个任务栏右侧「账号覆盖」开关只作用于当前账号：勾选=运行，取消=跳过，不影响其它账号；下方是它的独立设置。未覆盖的设置沿用全局默认，修改后自动保存。</div>
    ${groupsHtml}`;
  $('accountDetailBody').innerHTML=html;
  // 任务开关在 summary 内：点击开关本身不应触发折叠栏展开/收起
  $('accountDetailBody').querySelectorAll('.acc-task-switch').forEach(el=>{
    el.addEventListener('click',e=>e.stopPropagation());
  });
  // 绑定修改即保存
  $('accountDetailBody').querySelectorAll('[data-acc-name],[data-acc-uid],[data-setting],[data-acc-task]').forEach(el=>{
    el.addEventListener('change',saveAccountDetail);
    if(el.classList.contains('friend-add-btn')) el.addEventListener('click',saveAccountDetail);
  });
}

async function saveAccountDetail(){
  const cur=cfgCache&&Array.isArray(cfgCache.settings.accounts)?cfgCache.settings.accounts:[];
  const acc=cur[accIndex]; if(!acc) return;
  const nameEl=$('accountDetailBody').querySelector('[data-acc-name]');
  const uidEl=$('accountDetailBody').querySelector('[data-acc-uid]');
  if(nameEl) acc.name=nameEl.value.trim();
  if(uidEl) acc.user_id=Number(uidEl.value);
  const overrides={};
  const glob=(cfgCache&&cfgCache.settings)||{};
  $('accountDetailBody').querySelectorAll('[data-setting],[data-acc-task]').forEach(el=>{
    // 任务开关的 data-acc-task 值本身就是任务 key（如 task_wonder_pick），
    // 作为 overrides 的一项保存；apply_account 会用它覆盖全局开关。
    const key=el.dataset.setting||el.dataset.accTask;
    // 抽卡卡包选「跟随全局」（空值）时不写覆盖
    if(key==='free_pack_choice' && el.value==='') return;
    let val;
    if(key==='give_friend_names'){
      val=el.value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);
    } else if(el.type==='checkbox') val=el.checked;
    else if(el.type==='number') val=Number(el.value);
    else val=el.value;
    // 只保存与全局不同的项：未改动的设置继续跟随全局，避免把当时的全局值冻结成覆盖，
    // 否则以后在任务设置页改全局（如换新卡包），该账号仍按旧覆盖值运行。
    if(JSON.stringify(val)===JSON.stringify(glob[key])) return;
    overrides[key]=val;
  });
  acc.overrides=overrides;
  await saveAccounts(cur,$('accMultiEnabled').checked);
  syncAccountsCache(cur); refreshCurrentAccount(cfgCache);
  renderAccountList(cur);
  toast('✓ 账号设置已保存');
}

$('accMultiEnabled').addEventListener('change',async()=>{
  const cur=cfgCache&&Array.isArray(cfgCache.settings.accounts)?cfgCache.settings.accounts:[];
  await saveAccounts(cur,$('accMultiEnabled').checked);
  syncAccountsCache(cur); toast($('accMultiEnabled').checked?'已启用多账号连续运行':'已关闭多账号');
});
$('btnRunAllAccounts').addEventListener('click',async()=>{
  // 按账号列表顺序连续运行全部已启用账号（首页「开始运行」不再提供此选项）
  const r=await API.post('/api/start',{});
  toast(r.msg);
  if(r.ok){
    document.querySelector('.nav-item[data-view="dashboard"]')?.click();
    lastLogCount=0; poll();
  }
});
$('btnAddAccount').addEventListener('click',async()=>{
  const cur=cfgCache&&Array.isArray(cfgCache.settings.accounts)?cfgCache.settings.accounts:[];
  const used=cur.map(a=>Number(a.user_id));
  const uid=[0,10,11,12,13,14,15].find(u=>!used.includes(u));
  cur.push({name:'账号'+(uid===undefined?cur.length:uid), user_id:uid===undefined?0:uid, enabled:true, overrides:{}});
  accIndex=cur.length-1;
  await saveAccounts(cur,$('accMultiEnabled').checked);
  syncAccountsCache(cur); renderAccountList(cur); renderAccountDetail(cur[accIndex]); refreshCurrentAccount(cfgCache);
  toast('已添加账号');
});
$('btnScanUsers').addEventListener('click',async()=>{
  const r=await API.get('/api/users');
  scannedUsers=r.users||[];
  const parts=scannedUsers.map(u=>`用户 ${u.id}：${esc(u.name)}${u.running?'（运行中）':''}`);
  $('usersInfo').innerHTML=parts.length
    ? `检测到 ${parts.length} 个安卓用户：${parts.join('；')}。当前前台用户：${r.current_user===null?'未在游戏':r.current_user}。点「添加账号」并填入对应 user_id。`
    : (r.emulator_online===false
        ? '模拟器未启动：启动助手不会自动拉起模拟器，点击「开始运行」后会自动启动并打开游戏。'
        : '未检测到分身用户。请确认模拟器已启动并安装了应用分身。');
  toast(r.users?`检测到 ${r.users.length} 个用户`:'扫描失败');
});

/* ---------- 原生窗口控制（网页标题栏 → Python 桥） ----------
   由 main.py 注入 windowBridge；直接用浏览器打开时桥不存在，
   标题栏按钮与拖动会静默失效，不影响其余功能。 */
(function initWindowControls(){
  var bridge = null;
  var maxBtn = document.getElementById('winMax');

  function applyMaxIcon(isMax){
    if (maxBtn) maxBtn.textContent = isMax ? '\u2750' : '\u25a1';
  }

  // QWebChannel 在页面加载时由 Qt 注入 transport；等待其就绪后连接桥对象。
  function connectWhenReady(tries){
    if (typeof QWebChannel === 'undefined' || !window.qt || !qt.webChannelTransport){
      if (tries > 0){ setTimeout(function(){ connectWhenReady(tries - 1); }, 100); }
      return;
    }
    new QWebChannel(qt.webChannelTransport, function(channel){
      bridge = channel.objects.winBridge;
      if (!bridge) return;
      try {
        bridge.maximizedChanged.connect(applyMaxIcon);
        bridge.isMaximized(function(v){ applyMaxIcon(!!v); });
      } catch(e){}
    });
  }
  connectWhenReady(40);

  // 按钮点击后立即 blur，消除 Chromium 默认的橙色焦点框残留
  function actBlur(el, fn){
    el.addEventListener('click', function(){
      el.blur();
      if (bridge) fn();
    });
  }
  actBlur(document.getElementById('winMin'), function(){ bridge.minimize(); });
  actBlur(document.getElementById('winMax'), function(){ bridge.toggleMaximize(); });
  actBlur(document.getElementById('winClose'), function(){ bridge.close(); });

  // 拖动完全交给 Windows 原生：main.py 的 NCHITTEST 把标题栏/品牌区判为
  // HTCAPTION，系统直接拖动，不再走 mousemove → QWebChannel 跨进程通信，
  // 因此没有卡顿。这里不再绑定 mousedown/mousemove。
  // 双击标题栏切换最大化（HTCAPTION 下系统不会吞掉 dblclick 的 JS 处理）
  document.getElementById('winBar').addEventListener('dblclick', function(e){
    if (e.target.closest('button')) return;
    if (bridge) bridge.toggleMaximize();
  });
})();

/* ---------- 手动工具 ---------- */
// (预留：面板内可加入手动点按/启动按钮)
poll();
