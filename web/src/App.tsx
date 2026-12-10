import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'

type Tab='chats'|'watch'|'reports'|'search'|'stats'|'settings'
type Group={gid:number;name:string;avatar:string;summary:string;member_count:number;message_count:number;last_message_at:number;last_success_at:number;last_error:string;backfill_complete:number;is_target:number}
type User={uid:number;name:string;avatar:string;message_count:number;last_message_at:number;enabled:number}
type Sender={uid:number;name:string;avatar:string;message_count:number;last_message_at:number}
type Media={id:number;media_type:number;kind:string;status:string;file_size:number;orig_url:string}
type Message={id:number;mid:string;gid:number;group_name:string;sender_id:number;sender_name:string;sender_avatar:string;text:string;msg_type:number;msg_type_name:string;media_type:number;created_at:number;media:Media[];recall_mids:string[]}
type Page={items:Message[];next_cursor:string|null}
type ContextPage={items:Message[];target_mid:string;has_older:boolean;has_newer:boolean;older_cursor:string|null;newer_cursor:string|null}
type ReportSettings={gid:number|null;prefix:string}
type DailyReport={media_id:number;status:string;file_size:number;orig_url:string;mid:string;gid:number;group_name:string;sender_id:number;sender_name:string;created_at:number;filename:string;report_date:string;available:boolean}
type Alert={id:number;severity:string;title:string;message:string;updated_at:number;occurrence_count:number}
type Job={id:number;kind:string;status:string;trigger_source:string;created_at:number;started_at:number;finished_at:number;error:string;result?:Record<string,unknown>}
type Stats={messages:number;active_users:number;target_groups:number;watched_users:number;watched_messages:number;media_done:number;media_pending:number;media_failed:number;media_remote:number;avatar_done:number;avatar_pending:number;avatar_failed:number;system_alerts:number;daily:{day:string;count:number}[];active_groups:{gid:number;name:string;count:number;users:number}[];message_types:{name:string;count:number}[];heatmap:{weekday:number;hour:number;count:number}[];watched_trends:{uid:number;name:string;count:number}[];storage:{database:number;media:number;avatars:number};service:any;latest_run:any}

async function api<T>(path:string, init?:RequestInit):Promise<T>{
  const response=await fetch(path,{...init,headers:{'Content-Type':'application/json',...(init?.headers||{})}})
  const body=await response.json().catch(()=>null)
  if(!response.ok)throw new Error(body?.detail||body?.message||'操作失败')
  return body
}
const TIME_FMT=new Intl.DateTimeFormat('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false})
const DATE_FMT=new Intl.DateTimeFormat('zh-CN',{month:'long',day:'numeric',weekday:'short'})
const DAY_KEY_FMT=new Intl.DateTimeFormat('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit'})
const fmtTime=(n:number)=>n?TIME_FMT.format(n):''
const fmtDate=(n:number)=>DATE_FMT.format(n)
const fmtDayKey=(n:number)=>DAY_KEY_FMT.format(n)
const fmtBytes=(n=0)=>n>1024**3?`${(n/1024**3).toFixed(1)} GB`:n>1024**2?`${(n/1024**2).toFixed(1)} MB`:`${Math.round(n/1024)} KB`
const relative=(n:number)=>{if(!n)return'暂无';const d=Date.now()-n;if(d<60e3)return'刚刚';if(d<3600e3)return`${Math.floor(d/60e3)} 分钟前`;if(d<86400e3)return`${Math.floor(d/3600e3)} 小时前`;return DAY_KEY_FMT.format(n)}

function Avatar({src,name,size=42}:{src?:string;name:string;size?:number}){
  const[failed,setFailed]=useState(false);useEffect(()=>setFailed(false),[src])
  if(!src||failed)return <span className="avatar fallback" style={{width:size,height:size}}>{(name||'?').trim().slice(0,1)}</span>
  return <img className="avatar" style={{width:size,height:size}} src={src} alt={`${name}头像`} loading="lazy" onError={()=>setFailed(true)}/>
}

function ImagePreviewModal({item,onClose}:{item:Media;onClose:()=>void}){
  const[actualSize,setActualSize]=useState(false);const[loading,setLoading]=useState(true);const[error,setError]=useState('');const closeRef=useRef<HTMLButtonElement>(null)
  useEffect(()=>{closeRef.current?.focus();const close=(event:KeyboardEvent)=>{if(event.key==='Escape'){event.stopPropagation();event.stopImmediatePropagation();onClose()}};window.addEventListener('keydown',close,true);return()=>window.removeEventListener('keydown',close,true)},[onClose])
  const isRemote=item.status!=='done'
  return <div className="image-preview-backdrop" onMouseDown={event=>{if(event.target===event.currentTarget)onClose()}}>
    <section className="image-preview-dialog" role="dialog" aria-modal="true" aria-labelledby={`image-preview-title-${item.id}`}>
      <header><h3 id={`image-preview-title-${item.id}`}>图片预览</h3><button ref={closeRef} onClick={onClose} aria-label="关闭图片预览">×</button></header>
      <div className={`image-preview-stage${actualSize?' actual-size':''}`}>
        {loading&&!error&&<div className="image-preview-loading">{isRemote?'正在自动加载网络原图…':'正在打开本地图片…'}</div>}
        {error?<div className="image-preview-error"><strong>图片加载失败</strong><span>{error}</span></div>:<img src={`/api/media/${item.id}/preview`} alt="消息图片预览" onLoad={()=>setLoading(false)} onError={event=>{setLoading(false);setError('网络原图暂时无法读取，请稍后重试');event.currentTarget.style.display='none'}}/>}
      </div>
      <footer><div className="image-preview-source"><span aria-hidden="true">▧</span><span>{isRemote?'本地缓存已清理，已自动加载网络原图；临时图片将在最后查看 24 小时后删除':'正在查看本地图片'}</span></div>{!error&&<button onClick={()=>setActualSize(value=>!value)}>{actualSize?'适应窗口':'查看原尺寸'}</button>}</footer>
    </section>
  </div>
}

function MediaView({items}:{items:Media[]}){
  const[preview,setPreview]=useState<Media|null>(null)
  const visible=(items||[]).filter(item=>item.status==='done'||(/^https?:\/\//i.test(item.orig_url||'')&&(item.media_type===1||item.media_type===10||item.media_type===13||item.kind.includes('图片')||item.kind.includes('视频'))));if(!visible.length)return null
  return <><div className={`media-grid count-${Math.min(visible.length,4)}`}>{visible.map(item=>{
    const local=`/api/media/${item.id}`;const remote=/^https?:\/\//i.test(item.orig_url||'')?item.orig_url:'';const isImage=item.media_type===1||item.kind.includes('图片');const isVideo=item.media_type===10||item.media_type===13||item.kind.includes('视频')
    if(isImage)return <div className="media-item" key={item.id}>{item.status==='done'?<button className="image-preview-trigger" onClick={()=>setPreview(item)} aria-label="预览消息图片"><img src={local} alt="消息图片" loading="lazy"/></button>:<button className="remote-placeholder image-preview-trigger" onClick={()=>setPreview(item)}><span>图片已清理</span><strong>点击自动加载网络原图</strong></button>}</div>
    if(isVideo)return <div className="media-item" key={item.id}>{item.status==='done'?<video controls preload="metadata" src={local}/>:<div className="remote-placeholder">视频仅保留网络源</div>}{remote&&<a className="remote-source" href={remote} target="_blank" rel="noreferrer">查看网络视频 ↗</a>}</div>
    if(item.status!=='done')return null
    return <a className="file-card" href={local} key={item.id}><span>↓</span><div><strong>{item.kind||'附件'}</strong><small>{fmtBytes(item.file_size)}</small></div></a>
  })}</div>{preview&&<ImagePreviewModal item={preview} onClose={()=>setPreview(null)}/>}</>
}

const VIRTUAL_THRESHOLD=160
const ESTIMATED_ROW_HEIGHT=88
const VIRTUAL_OVERSCAN=24

function MessageList({messages,loading,hasMore,onMore,showGroup,stickToLatest=true,onContext,highlightedMid,compact=false,hasNewer=false,loadingNewer=false,onNewer}:{messages:Message[];loading:boolean;hasMore:boolean;onMore:()=>void;showGroup?:boolean;stickToLatest?:boolean;onContext?:(message:Message)=>void;highlightedMid?:string;compact?:boolean;hasNewer?:boolean;loadingNewer?:boolean;onNewer?:()=>void}){
  const ref=useRef<HTMLDivElement>(null);const previousHeight=useRef(0);const initialized=useRef(false);const highlightedOnce=useRef(false);const nearBottomRef=useRef(true);const[nearBottom,setNearBottom]=useState(true)
  const[scrollRange,setScrollRange]=useState({top:0,height:800})
  const ordered=useMemo(()=>{
    const list=messages.slice().reverse()
    let prevDay=''
    return list.map(m=>{
      const current=fmtDayKey(m.created_at)
      const divider=current!==prevDay
      prevDay=current
      return {m,divider}
    })
  },[messages])
  const useVirtual=ordered.length>VIRTUAL_THRESHOLD&&!highlightedMid
  const visibleSlice=useMemo(()=>{
    if(!useVirtual)return {start:0,end:ordered.length,topPad:0,bottomPad:0}
    const start=Math.max(0,Math.floor(scrollRange.top/ESTIMATED_ROW_HEIGHT)-VIRTUAL_OVERSCAN)
    const count=Math.ceil(scrollRange.height/ESTIMATED_ROW_HEIGHT)+VIRTUAL_OVERSCAN*2
    const end=Math.min(ordered.length,start+count)
    return {start,end,topPad:start*ESTIMATED_ROW_HEIGHT,bottomPad:(ordered.length-end)*ESTIMATED_ROW_HEIGHT}
  },[useVirtual,ordered.length,scrollRange.top,scrollRange.height])

  useEffect(()=>{const el=ref.current;if(!el)return;if(!messages.length){initialized.current=false;return}if(previousHeight.current){el.scrollTop+=el.scrollHeight-previousHeight.current;previousHeight.current=0}else if(stickToLatest&&(!initialized.current||nearBottomRef.current)){el.scrollTop=el.scrollHeight}initialized.current=true},[messages.length,stickToLatest])
  useEffect(()=>{highlightedOnce.current=false},[highlightedMid])
  useEffect(()=>{if(highlightedOnce.current||!highlightedMid||!ref.current)return;const target=Array.from(ref.current.querySelectorAll<HTMLElement>('[data-mid]')).find(el=>el.dataset.mid===highlightedMid);if(target){target.scrollIntoView({block:'center'});highlightedOnce.current=true}},[highlightedMid,messages.length])
  const requestMore=()=>{if(!loading&&hasMore&&ref.current){previousHeight.current=ref.current.scrollHeight;onMore()}}
  const requestNewer=()=>{if(!loadingNewer&&hasNewer)onNewer?.()}
  return <div className={`message-scroll${compact?' compact':''}`} ref={ref} onScroll={e=>{const el=e.currentTarget;const bottom=el.scrollHeight-el.scrollTop-el.clientHeight;const isNear=bottom<120;if(isNear!==nearBottomRef.current){nearBottomRef.current=isNear;setNearBottom(isNear)}if(useVirtual&&(Math.abs(el.scrollTop-scrollRange.top)>ESTIMATED_ROW_HEIGHT*4||el.clientHeight!==scrollRange.height)){setScrollRange({top:el.scrollTop,height:el.clientHeight||800})}if(el.scrollTop<120)requestMore();if(compact&&bottom<120)requestNewer()}}>
    {!compact&&<div className="load-row">{loading?'正在读取…':hasMore?<button className="text-button" onClick={requestMore}>加载更早消息</button>:'已到达当前归档起点'}</div>}
    {compact&&<div className="context-edge">{loading?'正在加载更早消息…':hasMore?'继续向上滚动加载':'已到达最早归档消息'}</div>}
    {stickToLatest&&!nearBottom&&<button className="jump-latest" onClick={()=>{if(ref.current)ref.current.scrollTop=ref.current.scrollHeight}}>跳到最新消息 ↓</button>}
    {!messages.length&&!loading&&<Empty title="这里还没有消息" text="选择目标群并点击立即抓取。"/>}
    {visibleSlice.topPad>0&&<div style={{height:visibleSlice.topPad}} aria-hidden="true"/>}
    {ordered.slice(visibleSlice.start,visibleSlice.end).map(({m,divider})=>{
      if(m.msg_type===1000||m.recall_mids?.length)return <div key={m.mid} data-mid={m.mid} className={m.mid===highlightedMid?'context-target':''}>{divider&&<div className="date-separator">{fmtDate(m.created_at)}</div>}<div className="system-message">{m.text||m.msg_type_name||'消息已撤回'}{onContext&&<button className="context-button" onClick={()=>onContext(m)}>查看上下文</button>}</div></div>
      return <div key={m.mid} data-mid={m.mid} className={m.mid===highlightedMid?'context-target':''}>{divider&&<div className="date-separator">{fmtDate(m.created_at)}</div>}<div className="message-row"><Avatar src={m.sender_avatar} name={m.sender_name} size={36}/><div className="bubble-wrap"><div className="message-meta"><strong>{m.sender_name||m.sender_id}</strong>{showGroup&&<span className="group-pill">{m.group_name||m.gid}</span>}<time>{fmtTime(m.created_at)}</time>{onContext&&<button className="context-button" onClick={()=>onContext(m)}>查看上下文</button>}</div><div className="bubble">{m.text&&<p>{m.text}</p>}<MediaView items={m.media}/></div></div></div></div>})}
    {visibleSlice.bottomPad>0&&<div style={{height:visibleSlice.bottomPad}} aria-hidden="true"/>}
    {compact&&<div className="context-edge">{loadingNewer?'正在加载更新消息…':hasNewer?'继续向下滚动加载':'已到达最新归档消息'}</div>}
  </div>
}
function Empty({title,text}:{title:string;text:string}){return <div className="empty"><span>◌</span><h3>{title}</h3><p>{text}</p></div>}

function SystemAlert({alert,onDismiss,onOpenSettings}:{alert:Alert;onDismiss:()=>void;onOpenSettings:()=>void}){
  const isLoginAlert=alert.title.includes('登录')
  return <article className={`system-alert ${alert.severity}`} role="alert">
    <header><strong>{alert.title}</strong><button className="alert-close" onClick={onDismiss} aria-label={`关闭提醒：${alert.title}`} title="关闭">×</button></header>
    <p>{isLoginAlert?'自动恢复未成功，请前往设置重新登录。':alert.message}</p>
    {isLoginAlert&&<details><summary>查看错误详情</summary><div>{alert.message}</div></details>}
    <footer>{isLoginAlert&&<button className="alert-primary" onClick={onOpenSettings}>前往设置</button>}<button onClick={onDismiss}>关闭提醒</button></footer>
  </article>
}

function DailyReportViewer({reports,selected,onSelect}:{reports:DailyReport[];selected:DailyReport|null;onSelect:(report:DailyReport)=>void}){
  if(!reports.length)return <Empty title="还没有日报" text="抓取到符合规则的 PDF 附件后会显示在这里。"/>
  return <div className="report-viewer">
    <div className="report-mobile-picker"><select value={selected?.media_id||''} onChange={e=>{const item=reports.find(report=>report.media_id===Number(e.target.value));if(item)onSelect(item)}}>{reports.map(report=><option key={report.media_id} value={report.media_id}>{report.report_date||new Date(report.created_at).toLocaleDateString('zh-CN')} · {report.available?'可阅读':'待下载'}</option>)}</select></div>
    {selected?.available?<iframe key={selected.media_id} className="report-frame" src={`/api/daily-reports/${selected.media_id}/pdf#view=FitH`} title={selected.filename}/>:<div className="report-unavailable"><span>PDF</span><h3>{selected?.filename||'日报'}</h3><p>这份文件已归档，但本地下载尚未完成。后台媒体任务成功后会自动变为可阅读。</p>{selected?.orig_url&&<a href={selected.orig_url} target="_blank" rel="noreferrer">尝试打开微博文件源 ↗</a>}</div>}
  </div>
}

function ContextModal({target,onClose}:{target:Message;onClose:()=>void}){
  const[items,setItems]=useState<Message[]>([]);const[loading,setLoading]=useState(true);const[loadingOlder,setLoadingOlder]=useState(false);const[loadingNewer,setLoadingNewer]=useState(false);const[error,setError]=useState('');const[hasOlder,setHasOlder]=useState(false);const[hasNewer,setHasNewer]=useState(false);const[olderCursor,setOlderCursor]=useState<string|null>(null);const[newerCursor,setNewerCursor]=useState<string|null>(null);const olderBusy=useRef(false);const newerBusy=useRef(false)
  useEffect(()=>{const close=(event:KeyboardEvent)=>{if(event.key==='Escape')onClose()};window.addEventListener('keydown',close);return()=>window.removeEventListener('keydown',close)},[onClose])
  useEffect(()=>{let active=true;setLoading(true);setError('');api<ContextPage>(`/api/messages/${encodeURIComponent(target.mid)}/context?limit=60`).then(page=>{if(!active)return;setItems(page.items);setHasOlder(page.has_older);setHasNewer(page.has_newer);setOlderCursor(page.older_cursor);setNewerCursor(page.newer_cursor)}).catch(e=>{if(active)setError((e as Error).message)}).finally(()=>{if(active)setLoading(false)});return()=>{active=false}},[target.mid])
  const merge=(first:Message[],second:Message[])=>{const seen=new Set<string>();return [...first,...second].filter(item=>!seen.has(item.mid)&&!!seen.add(item.mid))}
  const loadOlder=async()=>{if(olderBusy.current||!hasOlder||!olderCursor)return;olderBusy.current=true;setLoadingOlder(true);try{const page=await api<ContextPage>(`/api/messages/${encodeURIComponent(target.mid)}/context?direction=older&limit=50&cursor=${encodeURIComponent(olderCursor)}`);setItems(old=>merge(old,page.items));setHasOlder(page.has_older);setOlderCursor(page.older_cursor)}catch(e){setError((e as Error).message)}finally{olderBusy.current=false;setLoadingOlder(false)}}
  const loadNewer=async()=>{if(newerBusy.current||!hasNewer||!newerCursor)return;newerBusy.current=true;setLoadingNewer(true);try{const page=await api<ContextPage>(`/api/messages/${encodeURIComponent(target.mid)}/context?direction=newer&limit=50&cursor=${encodeURIComponent(newerCursor)}`);setItems(old=>merge(page.items,old));setHasNewer(page.has_newer);setNewerCursor(page.newer_cursor)}catch(e){setError((e as Error).message)}finally{newerBusy.current=false;setLoadingNewer(false)}}
  return <div className="modal-backdrop context-backdrop" onMouseDown={e=>{if(e.target===e.currentTarget)onClose()}}><section className="modal context-modal" role="dialog" aria-modal="true" aria-label="消息上下文"><header><div><span className="eyebrow">MESSAGE CONTEXT</span><h3>{target.group_name||`群聊 ${target.gid}`}</h3><p>{new Date(target.created_at).toLocaleString('zh-CN')} · 上下滚动可连续查看全部归档</p></div><button onClick={onClose} aria-label="关闭">×</button></header>{loading?<div className="context-loading">正在读取上下文…</div>:error&&!items.length?<div className="context-error">{error}</div>:<><MessageList messages={items} loading={loadingOlder} hasMore={hasOlder} onMore={loadOlder} stickToLatest={false} highlightedMid={target.mid} compact hasNewer={hasNewer} loadingNewer={loadingNewer} onNewer={loadNewer}/>{error&&<button className="context-inline-error" onClick={()=>setError('')}>{error} ×</button>}</>}</section></div>
}

function WatchModal({onClose,onSaved}:{onClose:()=>void;onSaved:()=>void}){
  const[q,setQ]=useState('');const[senders,setSenders]=useState<Sender[]>([]);const[uid,setUid]=useState('');const[name,setName]=useState('');const[busy,setBusy]=useState(false);const[error,setError]=useState('')
  useEffect(()=>{const timer=setTimeout(()=>api<{items:Sender[]}>(`/api/senders?q=${encodeURIComponent(q)}&limit=20`).then(x=>setSenders(x.items)).catch(()=>{}),200);return()=>clearTimeout(timer)},[q])
  const save=async(e:FormEvent)=>{e.preventDefault();setBusy(true);setError('');try{await api('/api/watched-users',{method:'POST',body:JSON.stringify({uid:Number(uid),name})});onSaved();onClose()}catch(e){setError((e as Error).message)}finally{setBusy(false)}}
  return <div className="modal-backdrop" onMouseDown={e=>{if(e.target===e.currentTarget)onClose()}}><section className="modal"><header><div><span className="eyebrow">MONITORED USER</span><h3>添加监控用户</h3></div><button onClick={onClose} aria-label="关闭">×</button></header><label>从已归档发送者中查找</label><input value={q} onChange={e=>setQ(e.target.value)} placeholder="输入昵称或 UID"/><div className="sender-results">{senders.map(s=><button key={s.uid} onClick={()=>{setUid(String(s.uid));setName(s.name)}}><Avatar src={s.avatar} name={s.name} size={34}/><span><strong>{s.name||s.uid}</strong><small>UID {s.uid} · {s.message_count} 条消息</small></span></button>)}</div><form onSubmit={save}><div className="form-grid"><label>微博数字 UID<input required inputMode="numeric" pattern="[0-9]+" value={uid} onChange={e=>setUid(e.target.value)}/></label><label>显示名称<input value={name} onChange={e=>setName(e.target.value)} placeholder="可选"/></label></div>{error&&<p className="inline-error">{error}</p>}<button className="primary-button" disabled={busy||!uid}>{busy?'正在建立索引…':'开始监控'}</button></form></section></div>
}

function DailyReportOptions({groups,settings,onSaved}:{groups:Group[];settings:ReportSettings;onSaved:(settings:ReportSettings)=>void}){
  const [gid,setGid]=useState(settings.gid)
  const [prefix,setPrefix]=useState(settings.prefix)
  const [saving,setSaving]=useState(false)
  const [notice,setNotice]=useState('')
  useEffect(()=>{
    setGid(settings.gid)
    setPrefix(settings.prefix)
  },[settings.gid,settings.prefix])

  const save=async(event:FormEvent)=>{
    event.preventDefault()
    setSaving(true)
    setNotice('')
    try{
      const saved=await api<ReportSettings>('/api/settings/daily-reports',{
        method:'PUT',body:JSON.stringify({gid,prefix:prefix.trim()}),
      })
      onSaved(saved)
      setNotice(saved.gid===null?'日报已关闭':'已保存。打开该群即可查看日报。')
    }catch(error){
      setNotice((error as Error).message)
    }finally{
      setSaving(false)
    }
  }

  return <article className="settings-card">
    <header><h3>日报</h3></header>
    <p>选定一个群后，文件名以指定前缀开头的 PDF 会在该群的日报页面汇总。</p>
    <form className="report-settings" onSubmit={save}>
      <label>日报群聊
        <select value={gid??''} disabled={saving} onChange={event=>setGid(event.target.value?Number(event.target.value):null)}>
          <option value="">关闭日报</option>
          {groups.map(group=><option key={group.gid} value={group.gid}>{group.name||group.gid}</option>)}
        </select>
      </label>
      <label>文件名前缀
        <input value={prefix} maxLength={120} disabled={gid===null||saving} onChange={event=>setPrefix(event.target.value)}/>
      </label>
      <button disabled={saving||(gid!==null&&!prefix.trim())}>{saving?'正在保存…':'保存日报设置'}</button>
    </form>
    {!groups.length&&<p>请先在群聊管理中选择要归档的群。</p>}
    {notice&&<p role="status">{notice}</p>}
  </article>
}

function Settings({service,onRefresh,groups,reportSettings,onReportSettingsSaved}:{
  service:any;onRefresh:()=>void;groups:Group[];reportSettings:ReportSettings|null;onReportSettingsSaved:(settings:ReportSettings)=>void
}){
  const[settings,setSettings]=useState<any>({});const[profiles,setProfiles]=useState<any[]>([]);const[available,setAvailable]=useState<Group[]>([]);const[cookie,setCookie]=useState('');const[busy,setBusy]=useState('');const[notice,setNotice]=useState('')
  const load=useCallback(()=>Promise.all([api<any>('/api/settings'),api<any>('/api/auth/chrome-profiles'),api<any>('/api/groups/available')]).then(([s,p,g])=>{setSettings(s);setProfiles(p.items);setAvailable(g.items)}),[])
  useEffect(()=>{load().catch(e=>setNotice(e.message))},[load])
  const waitForLogin=async(jobId:number)=>{for(let i=0;i<420;i++){await new Promise(resolve=>setTimeout(resolve,1000));const job=await api<Job>(`/api/jobs/${jobId}`);if(job.status==='succeeded'){setNotice('微博登录成功，Cookie 已自动保存并验证');await load();onRefresh();return}if(job.status==='failed')throw new Error(`登录窗口失败：${job.error||'未知错误'}`)}throw new Error('等待登录超时，请重新打开登录窗口')}
  const act=async(name:string,body?:unknown)=>{setBusy(name);setNotice('');try{const result=await api<any>(name.startsWith('auth/')?`/api/${name}`:`/api/actions/${name}`,{method:'POST',body:body?JSON.stringify(body):undefined});setNotice(result.message||'操作已提交');if(name==='auth/login'&&result.job_id)await waitForLogin(result.job_id);else{await load();onRefresh()}}catch(e){setNotice((e as Error).message)}finally{setBusy('')}}
  const saveCookie=async(e:FormEvent)=>{e.preventDefault();setBusy('cookie');try{await api('/api/settings/cookie',{method:'POST',body:JSON.stringify({value:cookie})});setCookie('');setNotice('Cookie 已保存');await load()}catch(e){setNotice((e as Error).message)}finally{setBusy('')}}
  const toggle=async(g:Group)=>{setBusy(`g${g.gid}`);try{await api(`/api/target-groups/${g.gid}`,{method:g.is_target?'DELETE':'POST'});await load();onRefresh()}catch(e){setNotice((e as Error).message)}finally{setBusy('')}}
  const profile=settings.chrome_profile||'Default'
  return <div className="settings-page"><section className="settings-stack">
    <article className="settings-card"><header><div><span className="eyebrow">WEIBO LOGIN</span><h3>微博登录</h3></div><span className={`state-chip ${settings.cookie_configured?'good':'bad'}`}>{settings.cookie_configured?'已配置':'需要登录'}</span></header><p>在应用内的微博窗口扫码。确认账号后，后台会使用该窗口保留的登录状态尝试提前续期。</p><div className="profile-row"><select value={profile} onChange={e=>setSettings({...settings,chrome_profile:e.target.value})}>{profiles.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}</select><button onClick={()=>act('auth/import-chrome',{profile})} disabled={!!busy}>{busy==='auth/import-chrome'?'正在读取…':'从 Chrome 更新'}</button><button onClick={()=>act('auth/login')} disabled={!!busy}>{busy==='auth/login'?'等待登录…':'打开微博登录窗口'}</button><button onClick={()=>act('validate-cookie')} disabled={!!busy}>立即检测</button></div><form className="manual-cookie" onSubmit={saveCookie}><textarea value={cookie} onChange={e=>setCookie(e.target.value)} placeholder="应急时也可以粘贴完整 Cookie 或 cURL" rows={3}/><button disabled={!cookie.trim()||!!busy}>手动保存</button></form><small>来源：{settings.cookie_source||'—'} · 保存位置：{settings.cookie_storage==='keychain'?'macOS 钥匙串':'本地数据库'} · 自动续期：{settings.native_login_configured?(settings.cookie_renewal_status==='login_required'?'请重新扫码':settings.cookie_renewal_status==='retry_later'?'稍后重试':'已启用'):'扫码后启用'}{settings.cookie_renewed_at?` · 最近续期：${new Date(settings.cookie_renewed_at).toLocaleString('zh-CN')}`:''} · 自动恢复：{settings.cookie_recovery_status||'idle'}{settings.message_failure_streak?` · 连续失败 ${settings.message_failure_streak}/2`:''}</small>{settings.cookie_recovery_error&&<p className="inline-error">{settings.cookie_recovery_error}</p>}</article>
    <article className="settings-card"><header><div><span className="eyebrow">MESSAGE ARCHIVE</span><h3>消息抓取</h3></div><span className={`state-chip ${service.cycle_running?'wait':'good'}`}>{service.cycle_running?'正在抓取':'每 5 分钟'}</span></header><p>图片和视频只在本地保留最近一个月，每天自动清理一次；原始网络链接和其他文件不受影响。</p><div className="action-row"><button className="primary-button" onClick={()=>act('crawl-now')} disabled={!!busy}>立即抓取消息</button><span>下次：{service.next_cycle_at?new Date(service.next_cycle_at).toLocaleTimeString('zh-CN'):'—'}</span></div></article>
    <article className="settings-card"><header><div><span className="eyebrow">HISTORY</span><h3>历史回填</h3></div><span className={`state-chip ${settings.backfill_paused?'wait':'good'}`}>{settings.backfill_paused?'已暂停':'分批进行中'}</span></header><p>只影响旧消息回填；每五分钟增量抓取始终优先运行。</p><button onClick={()=>act(settings.backfill_paused?'backfill-resume':'backfill-pause')} disabled={!!busy}>{settings.backfill_paused?'继续历史回填':'暂停历史回填'}</button></article>
    <article className="settings-card"><header><div><span className="eyebrow">GROUPS</span><h3>群聊管理</h3></div><button onClick={()=>act('sync-groups')} disabled={!!busy}>立即同步群列表</button></header><p>群列表不会自动刷新；只有点击上方按钮时才同步。</p><div className="target-list">{available.map(g=><button key={g.gid} className={g.is_target?'chosen':''} disabled={!!busy} onClick={()=>toggle(g)}><Avatar src={g.avatar} name={g.name} size={36}/><div><strong>{g.name||g.gid}</strong><small>{g.member_count||0} 位成员 · GID {g.gid}</small></div><span>{g.is_target?'✓':'+'}</span></button>)}</div></article>
    {reportSettings&&<DailyReportOptions groups={groups} settings={reportSettings} onSaved={onReportSettingsSaved}/>}
    {notice&&<div className="notice-box">{notice}</div>}
  </section><aside className="settings-side"><article className="settings-card"><span className="eyebrow">BACKGROUND SERVICE</span><h3>后台服务</h3><dl><div><dt>运行状态</dt><dd>{service.service_started_at?'运行中':'未知'}</dd></div><div><dt>自动抓取</dt><dd>每 300 秒</dd></div><div><dt>媒体线程</dt><dd>{service.media_worker_running?'处理中':'待命'}</dd></div><div><dt>头像线程</dt><dd>{service.avatar_worker_running?'处理中':'待命'}</dd></div></dl></article><article className="settings-card"><span className="eyebrow">PRIVACY</span><h3>只保存在本机</h3><p>页面仅监听 127.0.0.1，不会显示 Cookie 明文，也不提供发送微博消息的能力。</p></article></aside></div>
}

function Dashboard({stats,onReload}:{stats:Stats|null;onReload:(days:number,gid?:number)=>void}){
  const[days,setDays]=useState(30)
  const heatMap=useMemo(()=>{const m=new Map<string,number>();for(const x of stats?.heatmap||[])m.set(`${x.weekday}:${x.hour}`,x.count);return m},[stats?.heatmap])
  if(!stats)return <div className="dashboard"><Empty title="正在整理统计" text="首次构建索引可能需要一点时间。"/></div>
  const max=Math.max(1,...stats.daily.map(x=>x.count));const typeMax=Math.max(1,...stats.message_types.map(x=>x.count));const heatMax=Math.max(1,...stats.heatmap.map(x=>x.count))
  return <div className="dashboard"><header className="dashboard-head"><div><span className="eyebrow">ARCHIVE INSIGHTS</span><h2>归档与运行概览</h2></div><select value={days} onChange={e=>{const n=Number(e.target.value);setDays(n);onReload(n)}}><option value="7">最近 7 天</option><option value="30">最近 30 天</option><option value="90">最近 90 天</option><option value="0">全部时间</option></select></header><div className="metric-grid">{[['消息',stats.messages],['活跃发送者',stats.active_users],['监控消息',stats.watched_messages],['媒体文件',stats.media_done]].map(([l,v])=><article key={String(l)}><span>{l}</span><strong>{Number(v).toLocaleString()}</strong></article>)}</div><div className="dashboard-grid"><section className="chart-card wide"><header><div><span className="eyebrow">MESSAGE VOLUME</span><h3>每日消息趋势</h3></div></header><div className="line-bars">{stats.daily.map(x=><div key={x.day} title={`${x.day} · ${x.count} 条`}><i style={{height:`${Math.max(3,x.count/max*100)}%`}}/><small>{x.day.slice(5)}</small></div>)}</div></section><section className="rank-card"><span className="eyebrow">ACTIVE GROUPS</span><h3>群活跃排行</h3>{stats.active_groups.map((g,i)=><div className="rank" key={g.gid}><b>{i+1}</b><span>{g.name||g.gid}<small>{g.users} 人发言</small></span><strong>{g.count}</strong></div>)}</section><section className="chart-card"><span className="eyebrow">MESSAGE TYPES</span><h3>消息类型</h3><div className="type-bars">{stats.message_types.map(x=><div key={x.name}><span>{x.name}</span><i><b style={{width:`${x.count/typeMax*100}%`}}/></i><strong>{x.count}</strong></div>)}</div></section><section className="chart-card"><span className="eyebrow">WEEK × HOUR</span><h3>活跃时间热力图</h3><div className="heatmap">{Array.from({length:7*24},(_,i)=>{const w=Math.floor(i/24),h=i%24,c=heatMap.get(`${w}:${h}`)||0;return <i key={i} title={`星期${w} ${h}:00 · ${c} 条`} style={{opacity:.08+.92*c/heatMax}}/>})}</div></section></div><section className="health-grid"><article><h3>抓取健康</h3><p className={stats.service?.last_cycle_error?'bad-text':'good-text'}>{stats.service?.last_cycle_error||'最近抓取正常'}</p><dl><div><dt>上次抓取</dt><dd>{relative(stats.service?.last_cycle_at)}</dd></div><div><dt>下次抓取</dt><dd>{fmtTime(stats.service?.next_cycle_at)}</dd></div></dl></article><article><h3>媒体队列</h3><dl><div><dt>已完成</dt><dd>{stats.media_done}</dd></div><div><dt>等待</dt><dd>{stats.media_pending}</dd></div><div><dt>失败</dt><dd>{stats.media_failed}</dd></div></dl></article><article><h3>头像缓存</h3><dl><div><dt>已完成</dt><dd>{stats.avatar_done}</dd></div><div><dt>等待</dt><dd>{stats.avatar_pending}</dd></div><div><dt>失败</dt><dd>{stats.avatar_failed}</dd></div></dl></article><article><h3>本地存储</h3><dl><div><dt>数据库</dt><dd>{fmtBytes(stats.storage.database)}</dd></div><div><dt>媒体</dt><dd>{fmtBytes(stats.storage.media)}</dd></div><div><dt>头像</dt><dd>{fmtBytes(stats.storage.avatars)}</dd></div></dl></article></section></div>
}

export default function App(){
  const[currentTab,setTab]=useState<Tab>('chats');const[theme,setTheme]=useState(localStorage.getItem('theme')||'light');const[groups,setGroups]=useState<Group[]>([]);const[users,setUsers]=useState<User[]>([]);const[reports,setReports]=useState<DailyReport[]>([]);const[selectedReport,setSelectedReport]=useState<DailyReport|null>(null);const[selectedGroup,setSelectedGroup]=useState<Group|null>(null);const[selectedUser,setSelectedUser]=useState<User|null>(null);const[messages,setMessages]=useState<Message[]>([]);const[cursor,setCursor]=useState<string|null>(null);const[loading,setLoading]=useState(false);const[error,setError]=useState('');const[service,setService]=useState<any>({});const[alerts,setAlerts]=useState<Alert[]>([]);const[jobs,setJobs]=useState<Job[]>([]);const[watchModal,setWatchModal]=useState(false);const[contextTarget,setContextTarget]=useState<Message|null>(null);const[stats,setStats]=useState<Stats|null>(null);const[search,setSearch]=useState({q:'',gid:'',uid:'',type:'',since:'',until:''});const[searchPage,setSearchPage]=useState<Page>({items:[],next_cursor:null});const requestId=useRef(0)
  const [reportSettings,setReportSettings]=useState<ReportSettings|null>(null)
  const reportGroupId=selectedGroup&&selectedGroup.gid===reportSettings?.gid?selectedGroup.gid:null
  const reportPrefix=reportSettings?.prefix
  const tab=currentTab==='reports'&&reportGroupId===null?'chats':currentTab
  const metaInFlight=useRef(new Set<string>())
  const refreshMeta=useCallback(async()=>{
    // Apply each response immediately; an auxiliary endpoint must not block chats.
    const refresh=async(path:string,label:string,apply:(value:any)=>void)=>{
      if(metaInFlight.current.has(path))return
      metaInFlight.current.add(path)
      const controller=new AbortController()
      const timeout=window.setTimeout(()=>controller.abort(),10000)
      try{apply(await api<any>(path,{signal:controller.signal}))}
      catch(e){setError(`${label}读取失败：${controller.signal.aborted?'请求超时，请稍后重试':(e as Error).message}`)}
      finally{window.clearTimeout(timeout);metaInFlight.current.delete(path)}
    }
    await Promise.all([
      refresh('/api/groups','群聊',g=>{setGroups(g.items);setSelectedGroup(old=>old&&g.items.find((x:Group)=>x.gid===old.gid)||g.items[0]||null)}),
      refresh('/api/settings/daily-reports','日报设置',setReportSettings),
      refresh('/api/watched-users','监控用户',u=>{setUsers(u.items);setSelectedUser(old=>old&&u.items.find((x:User)=>x.uid===old.uid)||u.items[0]||null)}),
      refresh('/api/health','运行状态',setService),
      refresh('/api/system-alerts?unread=true','提醒',a=>setAlerts(a.items)),
      refresh('/api/jobs?limit=8','任务',j=>setJobs(j.items)),
    ])
  },[])
  const sseConnected=useRef(false)
  const eventRefresh=useRef<(event?:any)=>void>(()=>{})
  useEffect(()=>{document.documentElement.dataset.theme=theme;localStorage.setItem('theme',theme)},[theme])
  const loadConversation=useCallback(async(kind:'group'|'user',id:number,more=false)=>{
    const rid=++requestId.current
    const controller=new AbortController()
    const timeout=window.setTimeout(()=>controller.abort(),10000)
    setLoading(true)
    try{
      const next=more?cursor:null
      const path=kind==='group'?`/api/groups/${id}/messages`:`/api/watched-users/${id}/messages`
      const page=await api<Page>(`${path}?limit=80${next?`&cursor=${encodeURIComponent(next)}`:''}`,{signal:controller.signal})
      if(rid!==requestId.current)return
      setMessages(old=>more?[...old,...page.items]:page.items)
      setCursor(page.next_cursor)
    }catch(e){
      if(rid===requestId.current)setError(controller.signal.aborted?'消息读取超时，请稍后重试':(e as Error).message)
    }finally{
      window.clearTimeout(timeout)
      if(rid===requestId.current)setLoading(false)
    }
  },[cursor])
  useEffect(()=>{eventRefresh.current=(evt?:any)=>{
    const type=evt?.type||''
    if(type==='crawl_started'){
      api<any>('/api/health').then(setService).catch(()=>{})
      api<any>('/api/jobs?limit=8').then(j=>setJobs(j.items)).catch(()=>{})
      return
    }
    if(type==='backfill_progress'){
      if(evt?.result?.new>0)refreshMeta()
      return
    }
    refreshMeta()
    const hasNew=type!=='crawl_complete'||Number(evt?.result?.new_messages||0)>0
    if(hasNew){
      if(tab==='chats'&&selectedGroup)loadConversation('group',selectedGroup.gid)
      if(tab==='watch'&&selectedUser)loadConversation('user',selectedUser.uid)
    }
  }},[refreshMeta,tab,selectedGroup?.gid,selectedUser?.uid,loadConversation])
  useEffect(()=>{
    refreshMeta()
    const source=new EventSource('/api/events')
    source.onopen=()=>{sseConnected.current=true}
    source.onerror=()=>{sseConnected.current=false}
    source.onmessage=msg=>{
      let parsed:any=undefined
      try{parsed=JSON.parse(msg.data)}catch{}
      eventRefresh.current(parsed)
    }
    const timer=setInterval(()=>{if(!sseConnected.current&&!document.hidden)refreshMeta()},15000)
    return()=>{sseConnected.current=false;source.close();clearInterval(timer)}
  },[refreshMeta])
  useEffect(()=>{setMessages([]);setCursor(null);if(tab==='chats'&&selectedGroup)loadConversation('group',selectedGroup.gid);if(tab==='watch'&&selectedUser)loadConversation('user',selectedUser.uid)},[tab,selectedGroup?.gid,selectedUser?.uid])
  const loadStats=useCallback((days=30,gid?:number)=>api<Stats>(`/api/stats?days=${days}${gid?`&gid=${gid}`:''}`).then(setStats).catch(e=>setError(e.message)),[]);useEffect(()=>{if(tab==='stats')loadStats()},[tab,loadStats])
  useEffect(()=>{
    if(currentTab==='reports'&&reportGroupId===null)setTab('chats')
  },[currentTab,reportGroupId])
  useEffect(()=>{
    if(tab!=='reports'||reportGroupId===null)return
    setReports([])
    setSelectedReport(null)
    const controller=new AbortController()
    let pending=false
    const load=async()=>{
      if(pending)return
      pending=true
      try{
        const result=await api<{items:DailyReport[]}>(`/api/daily-reports?gid=${reportGroupId}`,{signal:controller.signal})
        if(controller.signal.aborted)return
        setReports(result.items)
        setSelectedReport(old=>result.items.find(item=>item.media_id===old?.media_id)
          ||result.items.find(item=>item.available)||result.items[0]||null)
      }catch(error){
        if(!controller.signal.aborted)setError((error as Error).message)
      }finally{
        pending=false
      }
    }
    load()
    const timer=setInterval(load,15000)
    return ()=>{controller.abort();clearInterval(timer)}
  },[tab,reportGroupId,reportPrefix])
  const doSearch=async(e?:FormEvent,more=false)=>{e?.preventDefault();setLoading(true);try{const p=new URLSearchParams({limit:'80'});Object.entries(search).forEach(([k,v])=>{if(v)p.set(k,k==='since'||k==='until'?String(new Date(v).getTime()):v)});if(more&&searchPage.next_cursor)p.set('cursor',searchPage.next_cursor);const page=await api<Page>(`/api/search?${p}`);setSearchPage(old=>({items:more?[...old.items,...page.items]:page.items,next_cursor:page.next_cursor}))}catch(e){setError((e as Error).message)}finally{setLoading(false)}}
  const openContext=(message:Message)=>setContextTarget(message)
  const ack=async(id:number)=>{setAlerts(old=>old.filter(alert=>alert.id!==id));try{await api(`/api/system-alerts/${id}/acknowledge`,{method:'POST'})}catch(e){setError(`关闭提醒失败：${(e as Error).message}`);refreshMeta()}}
  const activeTitle=tab==='chats'?(selectedGroup?.name||'群聊'):tab==='watch'?(selectedUser?.name||'监控用户'):tab==='reports'?(selectedReport?.filename||'日报'):tab==='search'?'消息搜索':tab==='stats'?'数据统计':'设置'
  return <main className="app-shell">
    <aside className="rail"><div className="brand">微</div><nav>{([['chats','聊','群聊'],['watch','注','监控'],['search','搜','搜索'],['stats','数','统计'],['settings','设','设置']] as [Tab,string,string][]).map(([id,icon,label])=><button key={id} className={(tab===id||(tab==='reports'&&id==='chats'))?'active':''} onClick={()=>setTab(id)}><span>{icon}</span><small>{label}</small>{id==='settings'&&alerts.length>0&&<b className="nav-badge">{alerts.length}</b>}</button>)}</nav><button className="theme-toggle" onClick={()=>setTheme(theme==='dark'?'light':'dark')}>{theme==='dark'?'日':'夜'}</button></aside>
    <aside className="list-panel"><div className="list-heading"><div><span className="eyebrow">LOCAL ARCHIVE</span><h1>{tab==='watch'?'关注的人':tab==='chats'?'微博群聊':tab==='reports'?'日报':tab==='search'?'检索条件':tab==='stats'?'运行概览':'本机设置'}</h1></div>{tab==='watch'?<button className="round-add" onClick={()=>setWatchModal(true)}>＋</button>:<span className={`status-dot ${service.last_cycle_error?'bad':'good'}`}/>}</div>{tab==='chats'&&<div className="entity-list">{groups.map(g=><button key={g.gid} className={selectedGroup?.gid===g.gid?'selected':''} onClick={()=>setSelectedGroup(g)}><Avatar src={g.avatar} name={g.name}/><div><strong>{g.name||g.gid}</strong><span>{g.message_count||0} 条消息</span></div><time>{relative(g.last_message_at)}</time></button>)}</div>}{tab==='watch'&&<div className="entity-list">{users.map(u=><button key={u.uid} className={selectedUser?.uid===u.uid?'selected':''} onClick={()=>setSelectedUser(u)}><Avatar src={u.avatar} name={u.name}/><div><strong>{u.name||u.uid}</strong><span>UID {u.uid}</span></div><b>{u.message_count||0}</b></button>)}{!users.length&&<p className="list-empty">点击右上角＋添加监控用户</p>}</div>}{tab==='reports'&&<div className="entity-list report-list">{reports.map(report=><button key={report.media_id} className={selectedReport?.media_id===report.media_id?'selected':''} onClick={()=>setSelectedReport(report)}><span className={`report-file-icon ${report.available?'ready':'waiting'}`}>PDF</span><div><strong>{report.report_date||report.filename}</strong><span>{report.sender_name} · {fmtBytes(report.file_size)}</span></div><b>{report.available?'阅读':'待下载'}</b></button>)}{!reports.length&&<p className="list-empty">暂无符合条件的日报</p>}</div>}{tab==='stats'&&<div className="sidebar-note"><span>◌</span><p>内容趋势与运行健康分开展示，所有统计只基于本地归档。</p></div>}{tab==='search'&&<div className="sidebar-note"><span>⌕</span><p>关键词只搜索正文和发送者；群聊通过筛选器精确选择。搜索结果可直接查看前后消息。</p></div>}<div className="service-card"><span className={`pulse ${service.last_cycle_error?'error':''}`}/><div><strong>{service.cycle_running?'正在抓取':service.last_cycle_error?'抓取异常':'后台运行中'}</strong><small>{jobs[0]?`最近任务 #${jobs[0].id} · ${jobs[0].status}`:'每 5 分钟检查新消息'}</small></div></div></aside>
    <section className="workspace"><header className="topbar"><div><h2>{activeTitle}</h2><p>{tab==='chats'?'本机只读群聊归档':tab==='watch'?'跨群查看被监控用户的发言':tab==='reports'?`已归档 ${reports.length} 份 · 直接在面板中阅读 PDF`:tab==='search'?'组合条件检索全部归档':tab==='stats'?'消息趋势、队列和存储健康':'登录、抓取和群聊管理'}</p></div><div className="topbar-actions">
      {tab==='chats'&&reportGroupId!==null&&<button className="report-nav-button" onClick={()=>setTab('reports')}>查看日报</button>}
      {tab==='reports'&&<button className="report-nav-button" onClick={()=>setTab('chats')}>返回群聊</button>}
      {error&&<button className="error-banner" onClick={()=>setError('')}>{error} ×</button>}</div></header>{alerts.length>0&&<div className="alert-stack">{alerts.slice(0,2).map(a=><SystemAlert key={a.id} alert={a} onDismiss={()=>ack(a.id)} onOpenSettings={()=>setTab('settings')}/>)}</div>}{(tab==='chats'||tab==='watch')&&<MessageList messages={messages} loading={loading} hasMore={!!cursor} onMore={()=>{if(tab==='chats'&&selectedGroup)loadConversation('group',selectedGroup.gid,true);if(tab==='watch'&&selectedUser)loadConversation('user',selectedUser.uid,true)}} showGroup={tab==='watch'} onContext={tab==='watch'?openContext:undefined}/>} {tab==='reports'&&<DailyReportViewer reports={reports} selected={selectedReport} onSelect={setSelectedReport}/>} {tab==='search'&&<div className="search-page"><form className="search-filters" onSubmit={e=>doSearch(e,false)}><input value={search.q} onChange={e=>setSearch({...search,q:e.target.value})} placeholder="关键词或发送者"/><select value={search.gid} onChange={e=>setSearch({...search,gid:e.target.value})}><option value="">全部群聊</option>{groups.map(g=><option key={g.gid} value={g.gid}>{g.name}</option>)}</select><select value={search.uid} onChange={e=>setSearch({...search,uid:e.target.value})}><option value="">全部用户</option>{users.map(u=><option key={u.uid} value={u.uid}>{u.name||u.uid}</option>)}</select><input type="date" value={search.since} onChange={e=>setSearch({...search,since:e.target.value})}/><input type="date" value={search.until} onChange={e=>setSearch({...search,until:e.target.value})}/><button>搜索</button></form><p className="result-count">已加载 {searchPage.items.length} 条结果</p><MessageList messages={searchPage.items} loading={loading} hasMore={!!searchPage.next_cursor} onMore={()=>doSearch(undefined,true)} showGroup onContext={openContext}/></div>}{tab==='stats'&&<Dashboard stats={stats} onReload={loadStats}/>} {tab==='settings'&&<Settings service={service} onRefresh={refreshMeta} groups={groups} reportSettings={reportSettings} onReportSettingsSaved={setReportSettings}/>}</section>
    <aside className="detail-panel"><div className="detail-hero">{tab==='reports'?<span className="report-hero-icon">PDF</span>:<Avatar src={tab==='chats'?selectedGroup?.avatar:tab==='watch'?selectedUser?.avatar:undefined} name={activeTitle} size={66}/>}<h3>{activeTitle}</h3><p>{tab==='chats'?selectedGroup?.summary||'本地只读群聊归档':tab==='watch'?`UID ${selectedUser?.uid||''}`:tab==='reports'?(selectedReport?.available?'已保存在本机，可直接阅读':'文件尚未下载完成'):'数据只保存在本机'}</p></div>{tab==='chats'&&selectedGroup&&<dl><div><dt>成员</dt><dd>{selectedGroup.member_count||'—'}</dd></div><div><dt>归档消息</dt><dd>{selectedGroup.message_count||0}</dd></div><div><dt>最近成功</dt><dd>{relative(selectedGroup.last_success_at)}</dd></div><div><dt>历史回填</dt><dd>{selectedGroup.backfill_complete?'完成':'进行中'}</dd></div></dl>}{tab==='reports'&&selectedReport&&<dl><div><dt>日报日期</dt><dd>{selectedReport.report_date||'—'}</dd></div><div><dt>发送人</dt><dd>{selectedReport.sender_name}</dd></div><div><dt>发送时间</dt><dd>{new Date(selectedReport.created_at).toLocaleString('zh-CN')}</dd></div><div><dt>文件大小</dt><dd>{fmtBytes(selectedReport.file_size)}</dd></div><div><dt>归档状态</dt><dd>{selectedReport.available?'可阅读':'待下载'}</dd></div></dl>}</aside>
    {watchModal&&<WatchModal onClose={()=>setWatchModal(false)} onSaved={refreshMeta}/>}
    {contextTarget&&<ContextModal target={contextTarget} onClose={()=>setContextTarget(null)}/>}
  </main>
}
