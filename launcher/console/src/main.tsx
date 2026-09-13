import { WorkflowsPage } from './workflows/WorkflowsPage'
import { useEffect, useMemo, useState, type MouseEvent } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'
import { AnalyticsPage } from './analytics/AnalyticsPage'
import { AccessPage, AccessPanel } from './access/AccessPage'
import { AnnotationsPage } from './annotations/AnnotationsPage'
import { ConversationPage } from './conversation/ConversationPage'
import { ReportsPage } from './reports/ReportsPage'
import { ConversationsPage } from './conversation/ConversationsPage'
import { type ConversationTarget, conversationHref, conversationTarget, openableConversation } from './conversation/conversationState'
import { CardMenu } from './console/CardMenu'
import { useDialogFocus } from './console/useDialogFocus'
import { compactNumber, formatSpend, timeAgo } from './console/format'
import { Sparkline } from './console/Sparkline'
import { usePulses, type PulseState } from './console/pulse'
import type { Permissions } from './permissions'
import { SignInGate } from './console/SignInGate'
import { UsersPage } from './users/UsersPage'
import { RolesPage } from './roles/RolesPage'
import { type ConsoleRole, type SessionInfo, allows } from './users/usersState'
import * as perm from './permissions'

const BASE = '/ragbits/admin'
type Route = 'workflows' | 'business-analytics' | 'users' | 'roles' | 'overview' | 'plugins' | 'analytics' | 'reports' | 'conversations' | 'project' | 'access' | 'annotations' | 'conversation'
const routeFromPath = (): Route => location.pathname.startsWith(`${BASE}/workflows`) ? 'workflows' : location.pathname.startsWith(`${BASE}/business-analytics`) ? 'analytics' : location.pathname.startsWith(`${BASE}/users`) || location.pathname.startsWith(`${BASE}/admins`) ? 'users' : location.pathname.startsWith(`${BASE}/roles`) ? 'roles' : location.pathname.startsWith(`${BASE}/analytics`) ? 'analytics' : location.pathname.startsWith(`${BASE}/conversations`) ? 'conversations' : location.pathname.startsWith(`${BASE}/conversation`) ? 'conversation' : location.pathname.startsWith(`${BASE}/reports`) ? 'reports' : location.pathname.startsWith(`${BASE}/plugins`) ? 'plugins' : location.pathname.endsWith('/access') && location.pathname.startsWith(`${BASE}/projects/`) ? 'access' : location.pathname.endsWith('/annotations') && location.pathname.startsWith(`${BASE}/projects/`) ? 'annotations' : location.pathname.startsWith(`${BASE}/projects/`) ? 'project' : 'overview'
/** The project a `/projects/{name}[/access|/annotations]` path names — read from the segment rather
 *  than the last one, which is `access` or `annotations` on those routes. */
const projectFromPath = (): string => { const segments=location.pathname.slice(BASE.length).split('/').filter(Boolean); return segments[0]==='projects'&&segments[1] ? decodeURIComponent(segments[1]) : '' }

type Activity = { updated_at?: number; last_line?: string } | null
type Agent = { name:string; provider:string; framework:string; path:string; state:string; port:number; socket?:string; autostart:boolean; owner:string|null; chat_url:string; chat_label:string; activity:Activity; ragbits_version:string|null }
type Overview = { stats:{agents:number;running:number;uptime_secs:number}; settings:{version:string;server_port:number} }
type Me = { subject:string; display_name:string; role:ConsoleRole; permissions?:Permissions }
type Plugin = { id:string; projects:string[]; ui_enabled:boolean }
type Instance = { id:string; revision:string; replica:number; healthy:boolean; ragbits_version:string|null }
type Detail = Agent & { instances:Instance[]; config:{command:string[];env_file?:string;domain?:string;revisions?:unknown[]}; log_path?:string; live?:Record<string,unknown> }

// The launcher's own version is the "current base" (ADR 0028): an image answers /health with the
// ragbits it was built on, and one older than the launcher is on a stale base its developer has to
// `ragbits submit` again — nobody rebuilds it for them since the build left the cluster (ADR 0028).
// Images from before the field answer without it and show as "unknown", never as stale.
type Base = { kind:'unknown' } | { kind:'current'; version:string } | { kind:'stale'; version:string; base:string }
const versionParts = (v:string) => v.split(/[.+-]/).map(p => /^\d+$/.test(p) ? Number(p) : NaN)
export const compareVersions = (a:string, b:string) => { const x=versionParts(a), y=versionParts(b); for (let i=0;i<Math.max(x.length,y.length);i++){ const l=x[i]??0, r=y[i]??0; if (Number.isNaN(l)||Number.isNaN(r)) return a===b?0:NaN; if (l!==r) return l<r?-1:1 } return 0 }
export const baseOf = (version:string|null|undefined, launcher:string|undefined): Base => { if (!version) return {kind:'unknown'}; if (launcher && compareVersions(version, launcher) < 0) return {kind:'stale', version, base:launcher}; return {kind:'current', version} }
const BaseChip = ({base}:{base:Base}) => base.kind==='stale' ? <span className="base stale" title={`Built on ragbits ${base.version}; this launcher is ${base.base}. Ask its developer to run ragbits submit again.`}>ragbits {base.version} · stale base</span> : base.kind==='current' ? <span className="base">ragbits {base.version}</span> : <span className="base unknown" title="This image answers /health without a ragbits version — built before the field existed.">ragbits unknown</span>

/** A refusal that keeps its status, so a 401 — the session expired under us — re-renders the gate instead of a mystery toast. */
class HttpError extends Error { constructor(readonly status:number, message:string){ super(message) } }
async function json<T>(url:string, init?:RequestInit):Promise<T> { const response=await fetch(url, init); if(!response.ok) throw new HttpError(response.status, (await response.text()).trim() || `${response.status}`); return response.json() }
const projectPath = (name:string) => `${BASE}/projects/${encodeURIComponent(name)}`
/** What the transcript's back button says, by the page it returns to. */
const BACK_LABEL: Record<Route,string> = {workflows:'Workflows', 'business-analytics':'Business analytics', users:'Users', roles:'Roles', overview:'All projects', plugins:'Plugins', analytics:'Analytics', reports:'Reports', conversations:'Conversations', project:'Project', access:'User access', annotations:'Annotations', conversation:'Back'}
const displayTime = (seconds?:number) => seconds ? new Date(seconds * 1000).toLocaleString([], { dateStyle:'medium', timeStyle:'short' }) : 'No launcher activity recorded'

/** The card's usage strip: a real last-hour series from the project's analytics pulse, or an honest reason there is none. */
function UsageSpark({pulse}:{pulse?:PulseState}) {
  if(pulse?.kind==='ok') { const turns=pulse.pulse.window_totals.turns; const label=`${turns} turn${turns===1?'':'s'} in the last hour${pulse.pulse.exact?'':' (approximate)'}`; return <div className="sparkline live" title={label}><Sparkline values={pulse.pulse.buckets.map(b=>b.turns)} width={84} height={30} label={label}/></div> }
  return <div className="sparkline" aria-label="Usage telemetry unavailable"><span>{pulse?.kind==='loading'?'loading…':pulse?.kind==='no-analytics'?'no analytics':'no telemetry'}</span></div>
}

/**
 * The card's "who answered, and when" line — a link into that conversation where one can be opened.
 *
 * The pulse has always carried the id of the conversation it is describing and thrown it away. It
 * becomes a link only when the launcher answered from its own copy: a relayed pulse proves the
 * project is up, not that anything was replicated here, and a link would lead to a refusal.
 */
function RecentLine({agent, recent, source, openConversation}:{agent:string; recent:{agent:string; at:string; tenant_id?:string; conversation_id:string}; source:string|undefined; openConversation:(e:MouseEvent|undefined,target:ConversationTarget)=>void}) {
  const said=`${recent.agent} answered ${timeAgo(recent.at,new Date())}`
  const target=openableConversation(agent, recent, source)
  if(!target) return <>{said}</>
  return <a className="recentLink" href={conversationHref(target)} onClick={e=>{e.stopPropagation();openConversation(e,target)}}>{said} <b>→</b></a>
}

/** A local project has a process on this host: a port or a socket. A remote one has no local transport — the provider it runs on is the honest label. */
const placement = (a:Agent) => a.provider==='local' ? (a.socket ? 'Unix socket' : `Port ${a.port}`) : a.provider
const describeAgent = (a:Agent) => [a.framework || (a.provider!=='local' ? `runs on ${a.provider}` : ''), a.owner].filter(Boolean).join(' · ')
/** The path route is same-origin, so a relative href survives any public URL the launcher was told; an own domain needs the absolute one. */
const chatHref = (a:Pick<Agent,'chat_label'|'chat_url'>) => a.chat_label.startsWith('/') ? a.chat_label : a.chat_url
function Projects({agents, overview, pulses, onRefresh, openProject, onManageAccess, openConversation}:{agents:Agent[]; overview:Overview|null; pulses:Record<string,PulseState>; onRefresh:()=>void; openProject:(name:string)=>void; onManageAccess:(name:string)=>void; openConversation:(e:MouseEvent|undefined,target:ConversationTarget)=>void}) {
  // Which card's menu is open — held here so only one ever is.
  const [menuFor,setMenuFor]=useState('')
  return <main><header><div><p className="eyebrow">AGENT CONSOLE / OVERVIEW</p><h1>Projects</h1><p>One calm view of every project, its health, and the work happening inside it.</p></div><div className="health"><i/> {overview?.stats.running??0} of {overview?.stats.agents??0} running</div></header>
    <section className="metrics"><article><small>PROJECTS</small><b>{overview?.stats.agents??'—'}</b><span>registered with the launcher</span></article><article><small>RUNNING NOW</small><b>{overview?.stats.running??'—'}</b><span>reporting a healthy process</span></article><article><small>UPTIME</small><b>{overview ? `${Math.floor(overview.stats.uptime_secs/3600)}h` : '—'}</b><span>since Agent Console started</span></article></section>
    <section className="panel"><div className="panelHead"><div><h2>All projects</h2><p>Click a project for deployment details, access, logs, and actions.</p></div><button onClick={onRefresh}>Refresh</button></div>
      {!agents.length ? <div className="empty"><b>No projects registered</b><code>ragbits new</code></div> : <div className="cards">{agents.map(a => { const pulse=pulses[a.name]; const recent=pulse?.kind==='ok'?pulse.pulse.recent[0]:undefined; return <article className="project" key={a.name} role="button" tabIndex={0} onClick={()=>openProject(a.name)} onKeyDown={e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();openProject(a.name)}}}><CardMenu project={a.name} open={menuFor===a.name} onToggle={()=>setMenuFor(menuFor===a.name?'':a.name)} onManageAccess={()=>{setMenuFor('');onManageAccess(a.name)}} onOpenProject={()=>{setMenuFor('');openProject(a.name)}}/><div className="projectTop"><div className="avatar">{a.name.slice(0,2).toUpperCase()}</div><div><h3>{a.name}</h3><p>{describeAgent(a)}</p></div><span className={`state ${a.state}`}>{a.state}</span></div><div className="cardStats"><span><b>{a.autostart?'Auto-start':'Manual start'}</b><small>deployment</small></span><span><b>{placement(a)}</b><small>{a.provider==='local'?'transport':'provider'}</small></span>{a.state==='healthy'&&<span><b><BaseChip base={baseOf(a.ragbits_version, overview?.settings.version)}/></b><small>base</small></span>}{pulse?.kind==='ok'&&<><span><b>{compactNumber(pulse.pulse.totals.conversations)}</b><small>conversations</small></span><span><b>{formatSpend(pulse.pulse.totals.cost_usd,pulse.pulse.totals.turns)}</b><small>spend</small></span></>}</div><div className="activity"><div><small>RECENT ACTIVITY</small><p>{recent?<RecentLine agent={a.name} recent={recent} source={pulse?.kind==='ok'?pulse.pulse.source:undefined} openConversation={openConversation}/>:(a.activity?.last_line || 'No launcher log activity available')}</p><em>{recent?`${pulse?.kind==='ok'?pulse.pulse.window_totals.turns:0} turns in the last hour`:displayTime(a.activity?.updated_at)}</em></div><UsageSpark pulse={pulse}/></div><div className="cardLinks">{a.state==='healthy'&&<a className="cardLink chat" href={chatHref(a)} target="_blank" rel="noreferrer" onClick={e=>e.stopPropagation()} title={a.chat_url}>Open chat <span>{a.chat_label}</span> <b>↗</b></a>}<span className="cardLink">View project details <b>→</b></span></div></article>})}</div>}
    </section>
  </main>
}

function Plugins({plugins}:{plugins:Plugin[]}) { return <main><header><div><p className="eyebrow">AGENT CONSOLE / EXTENSIONS</p><h1>Plugins</h1><p>See the system extensions announced by your running projects.</p></div></header><section className="panel pluginIntro"><div className="pluginMark">✦</div><div><h2>Installed and available</h2><p>Inventory is sourced from live project configuration. A plugin appears here when a project announces it.</p></div></section><section className="panel"><div className="panelHead"><div><h2>System plugins</h2><p>{plugins.length ? `${plugins.length} plugin${plugins.length===1?'':'s'} available across your projects.` : 'No running project has announced a plugin yet.'}</p></div></div>{plugins.length ? <div className="pluginList">{plugins.map(plugin=><div className="pluginRow" key={plugin.id}><div className="pluginIcon">{plugin.id.slice(0,1).toUpperCase()}</div><div><h3>{plugin.id}</h3><p>{plugin.projects.join(', ')}</p></div><span className={plugin.ui_enabled?'enabled':''}>{plugin.ui_enabled?'UI enabled':'server extension'}</span></div>)}</div> : <div className="empty">Start a project with installed extensions to see them here.</div>}</section><section className="marketplace"><div><p className="eyebrow">COMING NEXT</p><h2>Marketplace</h2><p>Curated plugins, compatibility details, and one-click installation will arrive here in a future release.</p></div><span>Coming soon</span></section></main> }

function ProjectDetail({project, pulse, overview, onBack, loadDetail, action, manage, busy, operate, canAnnotate, openAnnotations}:{project:Agent;pulse?:PulseState;overview:Overview|null;onBack:()=>void;loadDetail:(name:string)=>Promise<Detail>;action:(name:string,verb:'start'|'stop')=>void;manage:(name:string)=>void;busy:string;operate:boolean;canAnnotate:boolean;openAnnotations:(name:string)=>void}) { const [detail,setDetail]=useState<Detail|null>(null); useEffect(()=>{loadDetail(project.name).then(setDetail).catch(()=>{})},[project.name,loadDetail]); const live=detail?.live as any; return <main><button className="back" onClick={onBack}>← All projects</button><header><div><p className="eyebrow">PROJECT / {project.name.toUpperCase()}</p><h1>{project.name}</h1><p>Deployment context and operational controls for this selected project.</p></div><span className={`state large ${project.state}`}>{project.state}</span></header><section className="detailGrid"><section className="panel"><div className="panelHead"><div><h2>Project overview</h2><p className="mono">{project.path}</p></div></div><div className="detailRows"><div><small>FRAMEWORK</small><b>{project.framework||'—'}</b></div><div><small>OWNER</small><b>{project.owner??'—'}</b></div><div><small>{project.provider==='local'?'TRANSPORT':'PROVIDER'}</small><b>{placement(project)}</b></div><div><small>START POLICY</small><b>{project.autostart?'Automatic':'Manual'}</b></div><div><small>LIVE CONFIG</small><b>{live?'Available':'Unavailable'}</b></div><div><small>RAGBITS BASE</small><b>{project.state==='healthy'?<BaseChip base={baseOf(project.ragbits_version, overview?.settings.version)}/>:'—'}</b></div></div></section><section className="panel actionsPanel"><h2>Actions</h2><a className="primary" href={chatHref(project)} target="_blank">Open project chat ↗</a><button onClick={()=>manage(project.name)}>Manage user access</button>{canAnnotate&&<button onClick={()=>openAnnotations(project.name)}>Annotation dimensions</button>}{operate&&<button disabled={!!busy} onClick={()=>action(project.name,project.state==='healthy'?'stop':'start')}>{busy ? 'Working…' : project.state==='healthy'?'Stop project':'Start project'}</button>}</section></section>{pulse?.kind==='ok'?<section className="panel"><div className="panelHead"><div><h2>Usage</h2><p>Project totals and the last hour, reported by this project’s analytics plugin.</p></div></div><div className="usageRow"><div className="detailRows"><div><small>CONVERSATIONS</small><b>{compactNumber(pulse.pulse.totals.conversations)}</b></div><div><small>TURNS</small><b>{compactNumber(pulse.pulse.totals.turns)}</b></div><div><small>TOKENS</small><b>{compactNumber(pulse.pulse.totals.total_tokens)}</b></div><div><small>SPEND</small><b>{formatSpend(pulse.pulse.totals.cost_usd,pulse.pulse.totals.turns)}</b></div></div><div className="usageSpark"><small>LAST HOUR · {pulse.pulse.window_totals.turns} TURNS{pulse.pulse.window_totals.failed_turns?` · ${pulse.pulse.window_totals.failed_turns} FAILED`:''}{pulse.pulse.exact?'':' · APPROX.'}</small><Sparkline values={pulse.pulse.buckets.map(b=>b.turns)} width={340} height={56} label="turns in the last hour"/>{pulse.pulse.recent.length>0&&<em>{pulse.pulse.recent.map(r=>`${r.agent} · ${timeAgo(r.at,new Date())}`).join('   ')}</em>}</div></div></section>:pulse?.kind==='no-analytics'?<section className="panel"><div className="panelHead"><div><h2>Usage</h2><p>This project has no analytics plugin — install <code>rb2-analytics</code> and restart it to see real usage here and on its card.</p></div></div></section>:null}<section className="panel"><div className="panelHead"><div><h2>Recent activity</h2><p>Launcher-owned activity only; project analytics remain in Analytics.</p></div></div><div className="logPreview">{project.activity?.last_line || 'No recent launcher log activity is available.'}<small>{displayTime(project.activity?.updated_at)}</small></div></section></main> }

function App({session, signOut, onAuthLost}:{session:SessionInfo|null; signOut:(()=>void)|null; onAuthLost:()=>void}){
  const [agents,setAgents]=useState<Agent[]>([]),[overview,setOverview]=useState<Overview|null>(null),[plugins,setPlugins]=useState<Plugin[]>([]),[me,setMe]=useState<Me|null>(null),[error,setError]=useState(''),[busy,setBusy]=useState(''),[userProject,setUserProject]=useState(''),[route,setRoute]=useState<Route>(routeFromPath),[selected,setSelected]=useState(projectFromPath)
  const [conversation,setConversation]=useState<ConversationTarget|null>(()=>conversationTarget(location.search))
  // Where opening a transcript came from, so leaving it goes back there rather than to a page the
  // operator never chose. A deep link has no origin; the project page is the honest default.
  const [cameFrom,setCameFrom]=useState<Route>('project')
  // Analytics is mounted from its first visit to the end of the session, not for each visit:
  // leaving it hides it rather than tearing it down, so the project picked and the filters typed
  // are still there on return. Not before that first visit, though — mounting it boots Perspective
  // and runs a full scan of a project's database, which an operator who only opened the overview
  // never asked for. Hidden elements have no size, so returning asks the panels to measure again.
  const [analyticsMounted,setAnalyticsMounted]=useState(route==='analytics')
  useEffect(()=>{if(route!=='analytics')return;setAnalyticsMounted(true);window.dispatchEvent(new Event('resize'))},[route])
  useEffect(()=>{const onPop=()=>{setRoute(routeFromPath());setSelected(projectFromPath());setConversation(conversationTarget(location.search))};addEventListener('popstate',onPop);return()=>removeEventListener('popstate',onPop)},[])
  const navigate=(e:MouseEvent|undefined,to:Route,name?:string)=>{e?.preventDefault();const path=to==='workflows'?`${BASE}/workflows`:to==='business-analytics'?`${BASE}/business-analytics`:to==='users'?`${BASE}/users`:to==='roles'?`${BASE}/roles`:to==='analytics'?`${BASE}/analytics`:to==='reports'?`${BASE}/reports`:to==='conversations'?`${BASE}/conversations`:to==='plugins'?`${BASE}/plugins`:to==='access'&&name?`${projectPath(name)}/access`:to==='annotations'&&name?`${projectPath(name)}/annotations`:to==='project'&&name?projectPath(name):`${BASE}/`;history.pushState(null,'',path);setRoute(to);if(name)setSelected(name)}
  // A transcript is addressed by all three of (project, tenant, id): the launcher's record is
  // cross-tenant, so the id alone names nothing.
  const openConversation=(e:MouseEvent|undefined,target:ConversationTarget)=>{e?.preventDefault();if(!allows(me?.permissions??session?.permissions,perm.CONVERSATIONS_READ,target.agent)){setError('Conversation access is required to read conversations.');return}setCameFrom(route==='conversation'?cameFrom:route);history.pushState(null,'',conversationHref(target));setConversation(target);setSelected(target.agent);setRoute('conversation')}
  const load=async()=>{try{const [a,o,m,p]=await Promise.all([json<{agents:Agent[]}>('/ragbits/api/agents'),json<Overview>('/ragbits/api/overview'),json<Me>('/ragbits/api/me'),json<{plugins:Plugin[]}>('/ragbits/api/plugins')]);setAgents(a.agents);setOverview(o);setMe(m);setPlugins(p.plugins);setError('')}catch(e){if(e instanceof HttpError&&(e.status===401||e.status===409||e.status===403)){onAuthLost();return}setError(String(e))}}
  useEffect(()=>{load();const timer=setInterval(load,5000);return()=>clearInterval(timer)},[])
  // Real usage per project, on its own slow cadence — a pulse costs the project a scan.
  const pulses=usePulses(agents)
  const loadDetail=useMemo(()=>async(name:string)=>json<Detail>(`/ragbits/api/agents/${encodeURIComponent(name)}`),[])
  const action=async(name:string,verb:'start'|'stop')=>{setBusy(name+verb);try{await json(`/ragbits/api/agents/${encodeURIComponent(name)}/${verb}`,{method:'POST'});await load()}catch(e){setError(String(e))}finally{setBusy('')}}
  // A revisioned project keeps a user directory per instance, so the drawer always names the instance it
  // reads and edits: the first healthy one by default, any other by the picker.
    const manage=(name:string)=>setUserProject(name)
  // `aria-modal` promises focus is inside the drawer; this is what keeps that promise.
  const drawer=useDialogFocus(!!userProject)
  useEffect(()=>{if(!userProject)return;const onKey=(e:KeyboardEvent)=>{if(e.key==='Escape')setUserProject('')};addEventListener('keydown',onKey);return()=>removeEventListener('keydown',onKey)},[userProject])
  const selectedProject=agents.find(a=>a.name===selected)
  // What this person's role lets the chrome offer. The server enforces regardless — this only
  // avoids offering a button whose answer would be 403.
  // /me repolls every 5s while the gate's session is fetched once — the fresh one wins, so a
  // demotion moves the chrome on the next poll instead of after a manual reload.
  // Off the resolved permission set, not the role id: with configurable roles two people on one
  // role hold different things the moment either carries an override, so a role name decides
  // nothing here. /me repolls every 5s while the gate's session is fetched once — the fresh one
  // wins, so a permission change moves the chrome on the next poll rather than after a reload.
  const held=me?.permissions??session?.permissions
  // Per project, which is what makes a scoped grant visible rather than merely enforced: Start and
  // Stop are offered on the projects this person may operate and nowhere else.
  const canOperate=(name:string)=>allows(held,perm.PROJECTS_OPERATE,name)
  const seeUsers=allows(held,perm.CONSOLE_USERS_READ), seeRoles=allows(held,perm.CONSOLE_ROLES_MANAGE)
  const seeWorkflows=perm.allowsAnywhere(held,perm.WORKFLOWS_READ)
  const seeConversations=perm.allowsAnywhere(held,perm.CONVERSATIONS_READ)
  return <div className="shell"><aside><a className="brand" href={`${BASE}/`} onClick={e=>navigate(e,'overview')}><span>✦</span><strong>Agent Console</strong></a><nav><p>WORKSPACE</p><a className={route==='overview'||route==='project'||route==='access'||route==='annotations'?'active':''} href={`${BASE}/`} onClick={e=>navigate(e,'overview')}>⌂ <span>Overview</span></a><a className={route==='plugins'?'active':''} href={`${BASE}/plugins`} onClick={e=>navigate(e,'plugins')}>✣ <span>Plugins</span></a><a aria-label="Analytics" className={route==='analytics'?'active':''} href={`${BASE}/analytics`} onClick={e=>navigate(e,'analytics')}>◒ <span>Analytics</span></a>{seeWorkflows&&<a aria-label="Workflows" className={route==='workflows'?'active':''} href={`${BASE}/workflows`} onClick={e=>navigate(e,'workflows')}>⚙ <span>Workflows</span></a>}{seeConversations&&<a className={route==='conversations'||route==='conversation'?'active':''} href={`${BASE}/conversations`} onClick={e=>navigate(e,'conversations')}>☰ <span>Conversations</span></a>}{seeConversations&&<a className={route==='reports'?'active':''} href={`${BASE}/reports`} onClick={e=>navigate(e,'reports')}>⚑ <span>Reports</span></a>}{seeUsers&&<a className={route==='users'?'active':''} href={`${BASE}/users`} onClick={e=>navigate(e,'users')}>⛨ <span>Users</span></a>}{seeRoles&&<a className={route==='roles'?'active':''} href={`${BASE}/roles`} onClick={e=>navigate(e,'roles')}>◈ <span>Roles</span></a>}</nav><div className="projectNav"><p>PROJECTS</p>{agents.slice(0,5).map(a=><a className={selected===a.name?'selected':''} key={a.name} href={projectPath(a.name)} onClick={e=>navigate(e,'project',a.name)}><i className={a.state==='healthy'?'online':''}/>{a.name}</a>)}{agents.length>5&&<small>+ {agents.length-5} more in overview</small>}</div><div className="identity"><b>{me?.display_name??'Administrator'}</b><small>{me?.subject??'Local administrator'}</small>{signOut&&<button className="signOut" onClick={signOut}>Sign out</button>}</div></aside>{error&&<div className="error toast">{error}</div>}{route!=='analytics'&&(route==='workflows'?<WorkflowsPage projects={agents.map(a=>a.name)} permissions={held}/>:['reports','conversations','conversation'].includes(route)&&!seeConversations?<main><p className="error">Conversation access is required to read conversations and reports.</p></main>:route==='users'&&seeUsers?<UsersPage projects={agents.map(a=>a.name)} self={session?.subject} providers={session?.providers??[]}/>:route==='roles'&&seeRoles?<RolesPage projects={agents.map(a=>a.name)} mayEdit={seeRoles}/>:route==='reports'?<ReportsPage openConversation={openConversation}/>:route==='conversations'?<ConversationsPage openConversation={openConversation}/>:route==='conversation'&&conversation?<ConversationPage target={conversation} backLabel={BACK_LABEL[cameFrom]} onBack={()=>navigate(undefined,cameFrom,conversation.agent)}/>:route==='plugins'?<Plugins plugins={plugins}/>:route==='annotations'&&selected?(perm.allows(held,perm.ANNOTATIONS_READ,selected)?<AnnotationsPage project={selected} held={held} onBack={()=>navigate(undefined,'project',selected)}/>:<main><p className="error">Annotation access is required to configure a project's dimensions.</p></main>):route==='access'&&selected?<AccessPage project={selected} onBack={()=>navigate(undefined,'project',selected)}/>:route==='project'&&selectedProject?<ProjectDetail project={selectedProject} pulse={pulses[selectedProject.name]} overview={overview} onBack={()=>navigate(undefined,'overview')} loadDetail={loadDetail} action={action} manage={manage} busy={busy} operate={canOperate(selectedProject.name)} canAnnotate={perm.allows(held,perm.ANNOTATIONS_READ,selectedProject.name)} openAnnotations={name=>navigate(undefined,'annotations',name)}/>:<Projects agents={agents} overview={overview} pulses={pulses} onRefresh={load} openProject={name=>navigate(undefined,'project',name)} onManageAccess={manage} openConversation={openConversation}/>)}{analyticsMounted&&<div style={route==='analytics'?undefined:{display:'none'}}><AnalyticsPage openConversation={target=>openConversation(undefined,target)}/></div>} {userProject&&<div className="backdrop" onMouseDown={e=>{if(e.target===e.currentTarget)setUserProject('')}}><section className="drawer" role="dialog" aria-modal="true" tabIndex={-1} ref={drawer as React.RefObject<HTMLElement>} aria-label={`User access for ${userProject}`}><div className="drawerHead"><div><p className="eyebrow">{userProject}</p><h2>User access</h2></div><div className="drawerActions"><a href={`${projectPath(userProject)}/access`} onClick={e=>{navigate(e,'access',userProject);setUserProject('')}}>Open as page ↗</a><button onClick={()=>setUserProject('')}>Close</button></div></div><AccessPanel project={userProject} compact/></section></div>}</div>
}
createRoot(document.getElementById('root')!).render(<SignInGate>{(session,signOut,recheck)=><App session={session} signOut={signOut} onAuthLost={recheck}/>}</SignInGate>)
