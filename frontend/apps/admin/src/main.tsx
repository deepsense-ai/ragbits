import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'

type Agent = { name:string; framework:string; path:string; state:string; chat_url:string; chat_label:string }
type Overview = { stats:{agents:number;running:number;uptime_secs:number}; settings:{version:string;server_port:number;home_dir:string;config_path:string} }
type Me = { subject:string; display_name:string; roles:string[] }
type User = { user_id:string; email?:string; name?:string; provider?:string; roles:string[]; disabled:boolean }

async function json<T>(url:string, init?:RequestInit):Promise<T> {
  const response=await fetch(url, init)
  if(!response.ok) throw new Error((await response.text()).trim() || `${response.status}`)
  return response.json()
}

function App(){
  const [agents,setAgents]=useState<Agent[]>([]), [overview,setOverview]=useState<Overview|null>(null)
  const [me,setMe]=useState<Me|null>(null), [error,setError]=useState(''), [busy,setBusy]=useState('')
  const [userProject,setUserProject]=useState(''), [users,setUsers]=useState<User[]>([])
  const load=async()=>{ try { const [a,o,m]=await Promise.all([json<{agents:Agent[]}>('/ragbits/api/agents'),json<Overview>('/ragbits/api/overview'),json<Me>('/ragbits/api/me')]); setAgents(a.agents);setOverview(o);setMe(m);setError('') } catch(e){setError(String(e))} }
  useEffect(()=>{load();const timer=setInterval(load,5000);return()=>clearInterval(timer)},[])
  const action=async(name:string,verb:'start'|'stop')=>{setBusy(name+verb);try{await json(`/ragbits/api/agents/${encodeURIComponent(name)}/${verb}`,{method:'POST'});await load()}catch(e){setError(String(e))}finally{setBusy('')}}
  const manage=async(name:string)=>{setUserProject(name);try{setUsers(await json<User[]>(`/ragbits/api/agents/${encodeURIComponent(name)}/users`))}catch(e){setError(String(e));setUserProject('')}}
  const saveUser=async(user:User)=>{setBusy(user.user_id);try{const updated=await json<User>(`/ragbits/api/agents/${encodeURIComponent(userProject)}/users/${encodeURIComponent(user.user_id)}`,{method:'PATCH',headers:{'content-type':'application/json'},body:JSON.stringify({roles:user.roles,disabled:user.disabled})});setUsers(old=>old.map(item=>item.user_id===updated.user_id?updated:item))}catch(e){setError(String(e))}finally{setBusy('')}}
  return <div className="shell">
    <aside><div className="brand"><span>R</span><strong>Ragbits</strong></div><nav><a className="active">Projects</a><a href="/ragbits/analytics/">Analytics</a></nav><div className="identity"><b>{me?.display_name??'Administrator'}</b><small>{me?.subject}</small></div></aside>
    <main><header><div><p className="eyebrow">OPERATOR CONSOLE</p><h1>Projects</h1><p>Supervise deployments, inspect access, and open every agent surface.</p></div><div className="health"><i/> {overview?.stats.running??0} running</div></header>
      {error&&<div className="error">{error}</div>}
      <section className="metrics"><article><small>PROJECTS</small><b>{overview?.stats.agents??'—'}</b></article><article><small>RUNNING</small><b>{overview?.stats.running??'—'}</b></article><article><small>VERSION</small><b className="version">v{overview?.settings.version??'—'}</b></article></section>
      <section className="panel"><div className="panelHead"><div><h2>Registered projects</h2><p>Each project owns its process, agents, users, and embedded data.</p></div><button onClick={load}>Refresh</button></div>
        {!agents.length?<div className="empty"><b>No projects registered</b><code>ragbits new</code></div>:<div className="cards">{agents.map(a=><article className="project" key={a.name}><div className="projectTop"><div className="avatar">{a.name.slice(0,2).toUpperCase()}</div><div><h3>{a.name}</h3><p>{a.framework}</p></div><span className={`state ${a.state}`}>{a.state}</span></div><p className="path">{a.path}</p><div className="actions"><a href={a.chat_label.startsWith('/')?a.chat_label:a.chat_url} target="_blank">Open chat ↗</a><button onClick={()=>manage(a.name)}>Manage users</button><button disabled={!!busy} onClick={()=>action(a.name,a.state==='healthy'?'stop':'start')}>{a.state==='healthy'?'Stop':'Start'}</button></div></article>)}</div>}
      </section>
      {userProject&&<div className="backdrop" onMouseDown={e=>{if(e.target===e.currentTarget)setUserProject('')}}><section className="drawer"><div className="drawerHead"><div><p className="eyebrow">{userProject}</p><h2>User access</h2></div><button onClick={()=>setUserProject('')}>Close</button></div>{users.length===0?<p className="empty">No users have signed in to this project.</p>:users.map((user,index)=><div className="user" key={user.user_id}><div><b>{user.name||user.email||user.user_id}</b><small>{user.email||user.user_id} · {user.provider||'identity provider'}</small></div><label><input type="checkbox" checked={user.roles.includes('admin')} onChange={e=>setUsers(old=>old.map((item,i)=>i===index?{...item,roles:e.target.checked?[...new Set([...item.roles,'admin'])]:item.roles.filter(r=>r!=='admin')}:item))}/> project admin</label><label><input type="checkbox" checked={user.disabled} onChange={e=>setUsers(old=>old.map((item,i)=>i===index?{...item,disabled:e.target.checked}:item))}/> disabled</label><button disabled={busy===user.user_id} onClick={()=>saveUser(user)}>Save</button></div>)}</section></div>}
    </main>
  </div>
}
createRoot(document.getElementById('root')!).render(<App/>)
