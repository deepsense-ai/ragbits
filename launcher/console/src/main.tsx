import { SignInsPage } from './users/IdentityControls'
import { Suspense, lazy, useEffect, useMemo, useState, type MouseEvent } from 'react'
import { createRoot } from 'react-dom/client'
import './shell.css'
import './style.css'
import { parseAnalyticsLink, type InsightsFeatureId } from './insights/contract'
import { DrillContext, FeatureNotice, InsightsSetup, InsightsTabs, PageStatus } from './insights/InsightsBar'
import { ANALYTICS_ADDRESS_EVENT, followAnalyticsLink } from './insights/navigation'
import { ANALYTICS_READ, INSIGHTS_ROUTES, featureOf, insightsNav, type InsightsContext } from './insights/status'
import { useInsightsStatus } from './insights/useInsightsStatus'
import { type ConversationTarget, conversationHref, conversationTarget, openableConversation } from './conversation/conversationState'
import { compactNumber, formatSpend, timeAgo } from './console/format'
import { Sparkline } from './console/Sparkline'
import { usePulses, type PulseState } from './console/pulse'
import { I, type IconName } from './console/Icons'
import type { Permissions } from './permissions'
import { SignInGate } from './console/SignInGate'
import { BASE, ROUTE_PATHS, type Route, canonicalPath, parsePath, routeAvailable, ROUTE_EXTENSIONS } from './routes'
import type { Plugin } from './plugins/PluginsPage'
import { type ConsoleRole, type SessionInfo, allows } from './users/usersState'
import * as perm from './permissions'
import { PREFERS_DARK, applyConsoleTheme, parseConsoleTheme, parseConsoleThemes, rememberedConsoleTheme, resolveThemeChoice, useConsoleTheme, useThemeChoice, type ConsoleTheme } from './console/theme'

// Each page is its own chunk, fetched the first time it is opened: the shell loads without the
// analytics engine, the workflow editor or any page the operator never visits.
const AnalyticsPage = lazy(() => import('./analytics/AnalyticsPage').then(module => ({ default: module.AnalyticsPage })))
const AccountsPage = lazy(() => import('./access/AccountsPage').then(module => ({ default: module.AccountsPage })))
const ScopesPanel = lazy(() => import('./scopes/ScopesPanel').then(module => ({ default: module.ScopesPanel })))
const AnnotationsPage = lazy(() => import('./annotations/AnnotationsPage').then(module => ({ default: module.AnnotationsPage })))
const ConversationPage = lazy(() => import('./conversation/ConversationPage').then(module => ({ default: module.ConversationPage })))
const ReportsPage = lazy(() => import('./reports/ReportsPage').then(module => ({ default: module.ReportsPage })))
const ConversationsPage = lazy(() => import('./conversation/ConversationsPage').then(module => ({ default: module.ConversationsPage })))
const RolesPage = lazy(() => import('./roles/RolesPage').then(module => ({ default: module.RolesPage })))
const VectorStorePage = lazy(() => import('./vectorStore/VectorStorePage').then(module => ({ default: module.VectorStorePage })))
const WorkflowsPage = lazy(() => import('./workflows/WorkflowsPage').then(module => ({ default: module.WorkflowsPage })))
const EvaluationsPage = lazy(() => import('./evaluations/EvaluationsPage').then(module => ({ default: module.EvaluationsPage })))
const ExperimentsPage = lazy(() => import('./experiments/ExperimentsPage').then(module => ({ default: module.ExperimentsPage })))
const SimulationsPage = lazy(() => import('./simulations/SimulationsPage').then(module => ({ default: module.SimulationsPage })))
const PetsPage = lazy(() => import('./pets/PetsPage').then(module => ({ default: module.PetsPage })))
const ToolsPage = lazy(() => import('./tools/ToolsPage').then(module => ({ default: module.ToolsPage })))
const SubagentsPage = lazy(() => import('./subagents/SubagentsPage').then(module => ({ default: module.SubagentsPage })))
const ChannelsPage = lazy(() => import('./channels/ChannelsPage').then(module => ({ default: module.ChannelsPage })))
const AppConfigPage = lazy(() => import('./appconfig/AppConfigPage').then(module => ({ default: module.AppConfigPage })))
const PluginsPage = lazy(() => import('./plugins/PluginsPage').then(module => ({ default: module.PluginsPage })))


const routeFromPath = (): Route => parsePath(location.pathname).route

type Activity = { updated_at?: number; last_line?: string } | null
type Agent = { name:string; provider:string; framework:string; path:string; state:string; port:number; socket?:string; autostart:boolean; owner:string|null; chat_url:string; chat_label:string; activity:Activity; ragbits_version:string|null }
type Overview = { stats:{agents:number;running:number;uptime_secs:number}; settings:{version:string;server_port:number}; root_project?:string|null }
type Me = { subject:string; display_name:string; role:ConsoleRole; permissions?:Permissions }
type Instance = { id:string; revision:string; replica:number; healthy:boolean; ragbits_version:string|null }
type Detail = Agent & { instances:Instance[]; config:{command:string[];env_file?:string;domain?:string;revisions?:unknown[]}; log_path?:string; live?:Record<string,unknown> }

// The launcher's own version is the "current base" (ADR 0028): an image answers /health with the
// ragbits it was built on, and one older than the launcher is on a stale base: its developer rebuilds
// the image through the deployment's image pipeline (ADR 0028, ADR 0130).
// Images from before the field answer without it and show as "unknown", never as stale.
type Base = { kind:'unknown' } | { kind:'current'; version:string } | { kind:'stale'; version:string; base:string }
const versionParts = (v:string) => v.split(/[.+-]/).map(p => /^\d+$/.test(p) ? Number(p) : NaN)
export const compareVersions = (a:string, b:string) => { const x=versionParts(a), y=versionParts(b); for (let i=0;i<Math.max(x.length,y.length);i++){ const l=x[i]??0, r=y[i]??0; if (Number.isNaN(l)||Number.isNaN(r)) return a===b?0:NaN; if (l!==r) return l<r?-1:1 } return 0 }
export const baseOf = (version:string|null|undefined, launcher:string|undefined): Base => { if (!version) return {kind:'unknown'}; if (launcher && compareVersions(version, launcher) < 0) return {kind:'stale', version, base:launcher}; return {kind:'current', version} }
const BaseChip = ({base}:{base:Base}) => base.kind==='stale' ? <span className="base stale" title={`Built on ragbits ${base.version}; this launcher is ${base.base}. Ask its developer to rebuild the image on ragbits ${base.base}.`}>ragbits {base.version} · stale base</span> : base.kind==='current' ? <span className="base">ragbits {base.version}</span> : <span className="base unknown" title="This image answers /health without a ragbits version — built before the field existed.">ragbits unknown</span>

/** A refusal that keeps its status, so a 401 — the session expired under us — re-renders the gate instead of a mystery toast. */
class HttpError extends Error { constructor(readonly status:number, message:string){ super(message) } }
async function json<T>(url:string, init?:RequestInit):Promise<T> { const response=await fetch(url, init); if(!response.ok) throw new HttpError(response.status, (await response.text()).trim() || `${response.status}`); return response.json() }
/** What the transcript's back button says, by the page it returns to. */
const BACK_LABEL: Record<Route,string> = {overview:'Overview', analytics:'Analytics', conversations:'Conversations', conversation:'Back', reports:'Reports', 'vector-store':'Vector store', workflows:'Workflows', evaluations:'Evaluations', experiments:'Experiments', simulations:'Simulations', pets:'Pets', tools:'Tools', subagents:'Sub-agents', channels:'Channels', 'access-users':'Users', 'access-service':'Service accounts', 'access-roles':'Roles & permissions', annotations:'Annotation dimensions', plugins:'Plugins', 'app-config':'App config'}
const displayTime = (seconds?:number) => seconds ? new Date(seconds * 1000).toLocaleString([], { dateStyle:'medium', timeStyle:'short' }) : 'No launcher activity recorded'

/** A local project has a process on this host: a port or a socket. A remote one has no local transport — the provider it runs on is the honest label. */
const placement = (a:Agent) => a.provider==='local' ? (a.socket ? 'Unix socket' : `Port ${a.port}`) : a.provider
/** The path route is same-origin, so a relative href survives any public URL the launcher was told; an own domain needs the absolute one. */
const chatHref = (a:Pick<Agent,'chat_label'|'chat_url'>) => a.chat_label.startsWith('/') ? a.chat_label : a.chat_url
const initials = (name:string) => name.replace(/[^a-z0-9]/gi,'').slice(0,2).toUpperCase() || '··'

/**
 * The project the console is about: a launcher runs one (ADR 0240). The one it was started for
 * when it says so (`/` is that project's chat), else the one it lists.
 */
export function currentProject(agents: {name:string}[], root: string|null|undefined): string {
    const names = agents.map((a) => a.name)
    if (root && names.includes(root)) return root
    return names[0] ?? ''
}

/** The last hour as a small chart, or the honest reason there is none. */
function LastHour({pulse}:{pulse?:PulseState}) {
    if (pulse?.kind !== 'ok') return <p className="usageNote">{pulse?.kind==='loading' ? 'Loading usage…' : pulse?.kind==='no-analytics' ? <>This project has no analytics plugin — install <code>rb2-analytics</code> and restart it to see usage here.</> : 'Usage is unknown while the project is stopped or not answering.'}</p>
    const turns = pulse.pulse.window_totals.turns
    const failed = pulse.pulse.window_totals.failed_turns
    return <div className="hourChart">
        <Sparkline values={pulse.pulse.buckets.map(b=>b.turns)} width={760} height={120} label={`${turns} turn${turns===1?'':'s'} in the last hour${pulse.pulse.exact?'':' (approximate)'}`}/>
        <div className="axis"><span>60 min ago</span><span>{failed ? `${failed} failed` : ''}</span><span>now</span></div>
    </div>
}

/**
 * The project's home: its standing, its numbers, its last hour, and the way into everything that
 * configures it. Deployment facts come from the launcher's own record; usage from the project's
 * analytics pulse, which the launcher relays and is honest about when there is none.
 */
function ProjectHome({project, pulse, overview, loadDetail, action, busy, operate, openConversation}:{project:Agent;pulse?:PulseState;overview:Overview|null;loadDetail:(name:string)=>Promise<Detail>;action:(name:string,verb:'start'|'stop')=>void;busy:string;operate:boolean;openConversation:(e:MouseEvent|undefined,target:ConversationTarget)=>void;}) {
    const [detail,setDetail]=useState<Detail|null>(null)
    useEffect(()=>{setDetail(null);loadDetail(project.name).then(setDetail).catch(()=>{})},[project.name,loadDetail])
    const totals = pulse?.kind==='ok' ? pulse.pulse.totals : null
    const recent = pulse?.kind==='ok' ? pulse.pulse.recent[0] : undefined
    const recentTarget = recent ? openableConversation(project.name, recent, pulse?.kind==='ok'?pulse.pulse.source:undefined) : null
    const subtitle = [project.framework || (project.provider!=='local' ? `runs on ${project.provider}` : ''), placement(project), project.state==='healthy' && project.ragbits_version ? `ragbits ${project.ragbits_version}` : '', project.autostart ? 'auto-start' : 'manual start'].filter(Boolean).join(' · ')
    return <main>
        <header>
            <div><p className="eyebrow">Project</p><h1>{project.name}</h1><p>{subtitle}</p></div>
            <div className="headActions">
                <span className={`state large ${project.state}`}>{project.state}</span>
                {project.state==='healthy' && <a className="btn primary" href={chatHref(project)} target="_blank" rel="noreferrer" title={project.chat_url}>Open chat <I name="external" size={14}/></a>}
                {operate && <button className="btn" disabled={!!busy} onClick={()=>action(project.name,project.state==='healthy'?'stop':'start')}>{busy ? 'Working…' : project.state==='healthy' ? 'Stop project' : 'Start project'}</button>}
            </div>
        </header>
        <section className="metrics">
            <article><small>Conversations</small><b>{totals ? compactNumber(totals.conversations) : '—'}</b><span>{totals ? 'all time, from analytics' : 'no analytics data'}</span></article>
            <article><small>Turns</small><b>{totals ? compactNumber(totals.turns) : '—'}</b><span>{pulse?.kind==='ok' ? `${pulse.pulse.window_totals.turns} in the last hour` : 'no analytics data'}</span></article>
            <article><small>Tokens</small><b>{totals ? compactNumber(totals.total_tokens) : '—'}</b><span>prompt and completion</span></article>
            <article><small>Spend</small><b>{totals ? formatSpend(totals.cost_usd, totals.turns) : '—'}</b><span>{totals && totals.cost_usd ? 'priced model calls' : 'no priced calls yet'}</span></article>
        </section>
        <div className="homeGrid">
            <div>
                <section className="panel">
                    <div className="panelHead"><div><h2>Last hour</h2><p>Turns per five minutes, reported by the project’s analytics plugin.</p></div>{pulse?.kind==='ok' && <span className="pill">{pulse.pulse.window_totals.turns} turns · {pulse.pulse.window_totals.failed_turns} failed{pulse.pulse.exact?'':' · approx.'}</span>}</div>
                    <LastHour pulse={pulse}/>
                </section>
                <section className="panel">
                    <div className="panelHead"><div><h2>Recent activity</h2><p>Launcher-owned log lines only; the project’s own numbers live in Analytics.</p></div></div>
                    <div className="logPreview">{project.activity?.last_line || 'No recent launcher log activity is available.'}<small>{displayTime(project.activity?.updated_at)}{recent && <> · {recentTarget ? <a className="recentLink" href={conversationHref(recentTarget)} onClick={e=>openConversation(e,recentTarget)}>{recent.agent} answered {timeAgo(recent.at,new Date())}</a> : `${recent.agent} answered ${timeAgo(recent.at,new Date())}`}</>}</small></div>
                </section>
            </div>
            <div>
                <section className="panel">
                    <div className="panelHead"><div><h2>Deployment</h2></div></div>
                    <dl className="facts">
                        <div><dt>Path</dt><dd className="mono">{project.path}</dd></div>
                        <div><dt>Framework</dt><dd>{project.framework||'—'}</dd></div>
                        <div><dt>Owner</dt><dd>{project.owner??'—'}</dd></div>
                        <div><dt>{project.provider==='local'?'Transport':'Provider'}</dt><dd>{placement(project)}</dd></div>
                        <div><dt>Start policy</dt><dd>{project.autostart?'Automatic':'Manual'}</dd></div>
                        <div><dt>Ragbits base</dt><dd>{project.state==='healthy'?<BaseChip base={baseOf(project.ragbits_version, overview?.settings.version)}/>:'—'}</dd></div>
                        <div><dt>Live config</dt><dd>{detail?.live?'Available':'Unavailable'}</dd></div>
                        {detail?.instances?.length ? <div><dt>Instances</dt><dd>{detail.instances.filter(i=>i.healthy).length} of {detail.instances.length} healthy</dd></div> : null}
                    </dl>
                </section>
            </div>
        </div>
    </main>
}

/** Each Insights feature's nav icon. */
const INSIGHTS_ICONS: Record<InsightsFeatureId, IconName> = {analytics:'chart', evaluations:'chart', annotations:'tag', feedback:'flag', simulations:'play', experiments:'flow'}

/** A page opened by address whose extension the project does not have on. */
function NotInstalled({route}:{route:Route}) {
    return <main><div className="empty"><b>{BACK_LABEL[route]} is not enabled</b><p>This project does not have the extension behind this page installed, or a feature flag switched it off.</p><code>{(ROUTE_EXTENSIONS[route]??[]).join(' / ')}</code></div></main>
}

function App({session, signOut, onAuthLost}:{session:SessionInfo|null; signOut:(()=>void)|null; onAuthLost:()=>void}){
    // The project's theme (ADR 0272): undefined until /api/plugins first answers, null for none.
    const [consoleTheme,setConsoleTheme]=useState<ConsoleTheme|null|undefined>(undefined)
    // Every theme the project added — what the Plugins page's theme menu offers (ADR 0274).
    const [consoleThemes,setConsoleThemes]=useState<ConsoleTheme[]>([])
    const [agents,setAgents]=useState<Agent[]>([]),[overview,setOverview]=useState<Overview|null>(null),[plugins,setPlugins]=useState<Plugin[]>([]),[pluginsLive,setPluginsLive]=useState(false),[me,setMe]=useState<Me|null>(null),[error,setError]=useState(''),[busy,setBusy]=useState(''),[denied,setDenied]=useState(false),[route,setRoute]=useState<Route>(routeFromPath)
    const [conversation,setConversation]=useState<ConversationTarget|null>(()=>conversationTarget(location.search))
    // Where opening a transcript came from, so leaving it goes back there rather than to a page the
    // operator never chose. A deep link has no origin; the overview is the honest default.
    const [cameFrom,setCameFrom]=useState<Route>('overview')
    // Analytics is mounted from its first visit to the end of the session, not for each visit:
    // leaving it hides it rather than tearing it down, so the filters typed are still there on
    // return. Not before that first visit, though — mounting it boots Perspective and runs a full
    // scan of a project's database, which an operator who only opened the overview never asked
    // for. Hidden elements have no size, so returning asks the panels to measure again.
    const [analyticsMounted,setAnalyticsMounted]=useState(route==='analytics')
    useEffect(()=>{if(route!=='analytics')return;setAnalyticsMounted(true);window.dispatchEvent(new Event('resize'))},[route])
    // An old address keeps working and the bar shows the one it now lives at.
    useEffect(()=>{const canonical=canonicalPath(location.pathname);if(canonical)history.replaceState(null,'',`${canonical}${location.search}`)},[])
    // Bumped when the address changes without the route doing so (a drill-in followed on Analytics,
    // the back button between two of them), so what the shell reads from the query is read again.
    const [,setAddressTick]=useState(0)
    useEffect(()=>{const onPop=()=>{setRoute(parsePath(location.pathname).route);setConversation(conversationTarget(location.search));setAddressTick(n=>n+1)};addEventListener('popstate',onPop);return()=>removeEventListener('popstate',onPop)},[])
    // Analytics closing its own drill-in changes the address without a navigation; follow it.
    useEffect(()=>{const onAddress=()=>setAddressTick(n=>n+1);document.addEventListener(ANALYTICS_ADDRESS_EVENT,onAddress);return()=>document.removeEventListener(ANALYTICS_ADDRESS_EVENT,onAddress)},[])
    const navigate=(e:MouseEvent|undefined,to:Route)=>{e?.preventDefault();history.pushState(null,'',`${BASE}${ROUTE_PATHS[to]}`);setRoute(to);scrollTo(0,0)}
    // An Analytics drill-in keeps its query (`navigate` would drop it) and reaches an open page too.
    const drillIn=(href:string,e:MouseEvent)=>{followAnalyticsLink(href,()=>{setRoute('analytics');setAddressTick(n=>n+1);scrollTo(0,0)},e)}
    // A transcript is addressed by all three of (project, tenant, id): the launcher's record is
    // cross-tenant, so the id alone names nothing.
    const openConversation=(e:MouseEvent|undefined,target:ConversationTarget)=>{e?.preventDefault();if(!allows(me?.permissions??session?.permissions, perm.CONVERSATIONS_READ)){setError('Conversation access is required to read conversations.');return}setCameFrom(route==='conversation'?cameFrom:route);history.pushState(null,'',conversationHref(target));setConversation(target);setRoute('conversation')}
    // A 403 is a signed-in person without a console role, not a lost session: say so rather than
    // re-checking a session that is fine and rendering the empty project the reads never filled.
    const load=async()=>{try{const m=await json<Me>('/api/me');setMe(m);const [a,o,p]=await Promise.all([json<{agents:Agent[]}>('/api/agents'),json<Overview>('/api/overview'),json<{plugins:Plugin[];live?:boolean;theme?:unknown;themes?:unknown}>('/api/plugins')]);setAgents(a.agents);setOverview(o);setPlugins(p.plugins);setPluginsLive(p.live===true);if(p.live===true){setConsoleTheme(parseConsoleTheme(p.theme));setConsoleThemes(parseConsoleThemes(p.themes))}setDenied(false);setError('')}catch(e){if(e instanceof HttpError&&(e.status===401||e.status===409)){onAuthLost();return}if(e instanceof HttpError&&e.status===403){setDenied(true);return}setError(String(e))}}
    useEffect(()=>{load();const timer=setInterval(load,5000);return()=>clearInterval(timer)},[])
    // Real usage per project, on its own slow cadence — a pulse costs the project a scan.
    const pulses=usePulses(agents)
    const loadDetail=useMemo(()=>async(name:string)=>json<Detail>(`/api/agents/${encodeURIComponent(name)}`),[])
    const action=async(name:string,verb:'start'|'stop')=>{setBusy(name+verb);try{await json(`/api/agents/${encodeURIComponent(name)}/${verb}`,{method:'POST'});await load()}catch(e){setError(String(e))}finally{setBusy('')}}
    const project=currentProject(agents, overview?.root_project)
    // The operator's pick in the theme menu, over the project's own: until the project first
    // answers, the remembered theme holds (undefined).
    const [themeChoice,chooseTheme]=useThemeChoice(project)
    useConsoleTheme(consoleTheme===undefined?undefined:resolveThemeChoice(themeChoice,consoleTheme,consoleThemes))
    useEffect(()=>{document.title=project?`${project} · Ragbits console`:'Ragbits console'},[project])
    const selectedProject=agents.find(a=>a.name===project)
    // What this person's permissions let the chrome offer. The server enforces regardless — this
    // only avoids offering a page whose answer would be 403. Off the resolved permission set, not
    // the role id: with configurable roles two people on one role hold different things the moment
    // either carries an override. /me repolls every 5s while the gate's session is fetched once —
    // the fresh one wins, so a permission change moves the chrome on the next poll.
    const held=me?.permissions??session?.permissions
    const canOperate=allows(held, perm.PROJECTS_OPERATE)
    const seeUsers=allows(held, perm.CONSOLE_USERS_READ), seeRoles=allows(held, perm.CONSOLE_ROLES_MANAGE)
    const seeProjectUsers=allows(held, perm.PROJECT_USERS_READ), seeScopes=allows(held, perm.PROJECT_SCOPES_READ)
    const seeAccess=seeUsers||seeProjectUsers
    const seeWorkflows=perm.allows(held, perm.WORKFLOWS_READ)
    const seeConversations=perm.allows(held, perm.CONVERSATIONS_READ)
    const seeReports=perm.allows(held, perm.REPORTS_READ)
    const mayReadConversation=()=>allows(held, perm.CONVERSATIONS_READ)
    const seeTools=perm.allows(held, perm.TOOLS_READ)
    const seeSubagents=perm.allows(held, perm.SUBAGENTS_READ)
    const seeChannels=perm.allows(held, perm.CHANNELS_READ)
    const seeAnnotations=perm.allows(held, perm.ANNOTATIONS_READ)
    // Which extensions the project has on, so a page whose extension is not installed — or a
    // feature flag switched off — is not offered. Only from a project that answered: a stopped one
    // says nothing about what it has, and hiding its pages then would make them flicker on restart.
    const enabledExtensions=useMemo(()=>pluginsLive?new Set(plugins.filter(p=>p.enabled!==false).map(p=>p.id)):null,[plugins,pluginsLive])
    const installed=(r:Route)=>routeAvailable(r, enabledExtensions)
    // The Insights area (contract §4–§5): its nav group, and the status each of its pages shows.
    // Analytics is its overview; nothing here is read unless an Insights page is open.
    const insightsCtx=useMemo<InsightsContext>(()=>({enabled:enabledExtensions, held}),[enabledExtensions, held])
    const seeAnalytics=allows(held, ANALYTICS_READ)
    const showAnalytics=installed('analytics')&&seeAnalytics
    const onInsights=!denied&&INSIGHTS_ROUTES.includes(route)
    const insights=useInsightsStatus(project, insightsCtx, onInsights&&!!project)
    const insightsItems=insightsNav(insightsCtx)
    const routeStatus=insights.statuses.find(s=>s.feature.route===route)
    type Item = {route:Route;label:string;icon:IconName;show:boolean}
    const groups: {cap:string; items:Item[]}[] = [
        {cap:'Project', items:[
            {route:'overview',label:'Overview',icon:'home',show:true},
            {route:'conversations',label:'Conversations',icon:'chat',show:seeConversations},
            {route:'vector-store',label:'Vector store',icon:'flow',show:perm.allows(held, perm.VECTOR_STORE_READ)},
            {route:'workflows',label:'Workflows',icon:'flow',show:seeWorkflows},
            {route:'tools',label:'Tools',icon:'tool',show:seeTools},
            {route:'subagents',label:'Sub-agents',icon:'subagent',show:seeSubagents},
        ]},
        // Analytics first, as the overview; Feedback is the Reports page (contract §5).
        {cap:'Insights', items:insightsItems.map(item=>({route:item.route,label:item.label,icon:INSIGHTS_ICONS[item.feature.id],show:true}))},
        {cap:'Configuration', items:[
            {route:'channels',label:'Channels',icon:'channel',show:seeChannels},
            {route:'pets',label:'Pets',icon:'play',show:perm.allows(held, perm.PETS_READ)},
            {route:'app-config',label:'App config',icon:'settings',show:perm.allows(held, perm.CONFIG_READ)},
            {route:'plugins',label:'Plugins',icon:'plug',show:true},
        ]},
        {cap:'Access', items:[
            {route:'access-users',label:'Users',icon:'users',show:seeAccess},
            {route:'access-service',label:'Service accounts',icon:'key',show:seeProjectUsers},
            {route:'access-roles',label:'Roles & permissions',icon:'role',show:seeRoles||seeScopes},
        ]},
    ]
    const active = (r:Route) => route===r || (r==='conversations' && route==='conversation')
    const drillLink = route==='analytics' ? parseAnalyticsLink(location.search) : null
    const page = () => {
        if (denied) return <main><div className="empty"><b>No console access</b><p>{me?.subject ?? session?.subject ?? 'This account'} holds no console role. Ask a console administrator to grant one.</p><a className="btn" href="/">Open the chat</a></div></main>
        const feature=featureOf(route)
        // An Insights page out of this operator's reach says why and what to ask for — before the
        // page mounts, so none of its reads are made. Not before the permissions are known, though.
        if (feature && routeStatus?.state==='unauthorized') return held ? <FeatureNotice status={routeStatus}/> : null
        // Reports also serves bug reports, so it keeps its own words for "neither is on".
        if (!installed(route)) return feature && feature.id!=='feedback' && routeStatus ? <FeatureNotice status={routeStatus}/> : <NotInstalled route={route}/>
        if (route==='vector-store') return <VectorStorePage project={project} permissions={held}/>
        if (route==='workflows') return <WorkflowsPage projects={agents.map(a=>a.name)} project={project} permissions={held}/>
        if (['conversations','conversation'].includes(route) && !seeConversations) return <main><p className="error">Conversation access is required to read conversations.</p></main>
        if (route==='reports' && !seeReports) return <main><p className="error">Report access is required to read reports.</p></main>
        if (route==='access-users' || route==='access-service') return (route==='access-users' ? seeAccess : seeProjectUsers)
            ? <AccountsPage project={project} kind={route==='access-users' ? 'people' : 'service'} held={held} projects={agents.map(a=>a.name)} self={session?.subject} providers={session?.providers??[]}/>
            : <main><p className="error">User access is required to read accounts.</p></main>
        if (route==='access-roles') return seeRoles||seeScopes
            ? <RolesPage mayEdit={seeRoles}>{seeScopes && <ScopesPanel project={project} held={held}/>}</RolesPage>
            : <main><p className="error">Role access is required to read roles.</p></main>
        if (route==='reports') return <ReportsPage openConversation={openConversation} mayReadConversation={mayReadConversation}/>
        if (route==='conversations') return <ConversationsPage preferred={project} openConversation={openConversation}/>
        if (route==='conversation' && conversation) return <ConversationPage target={conversation} backLabel={BACK_LABEL[cameFrom]} onBack={()=>navigate(undefined,cameFrom)}/>
        if (route==='plugins') return <PluginsPage plugins={plugins} project={project} permissions={held} themes={{offered:consoleThemes,project:consoleTheme??null,choice:themeChoice,choose:chooseTheme}}/>
        // Before the first read answers there is no project yet, not "no project".
        if (!project) return overview ? <main><div className="empty"><b>No project configured</b><code>Configure [project] and restart Ragbits</code></div></main> : null
        if (route==='evaluations') return <EvaluationsPage project={project} permissions={held}/>
        if (route==='experiments') return <ExperimentsPage project={project} permissions={held}/>
        if (route==='simulations') return <SimulationsPage project={project} permissions={held}/>
        if (route==='pets') return <PetsPage key={project} project={project} permissions={held}/>
        if (route==='tools') return <ToolsPage project={project} permissions={held}/>
        if (route==='app-config') return <AppConfigPage project={project} permissions={held}/>
        if (route==='subagents') return <SubagentsPage project={project} permissions={held}/>
        if (route==='channels') return <ChannelsPage project={project} permissions={held}/>
        if (route==='annotations') return seeAnnotations ? <AnnotationsPage project={project} held={held}/> : <main><p className="error">Annotation access is required to configure a project's dimensions.</p></main>
        if (!selectedProject) return null
        return <ProjectHome project={selectedProject} pulse={pulses[project]} overview={overview} loadDetail={loadDetail} action={action} busy={busy} operate={canOperate} openConversation={openConversation}/>
    }
    return <div className="shell">
        <aside>
            <a className="brand" href={`${BASE}/`} onClick={e=>navigate(e,'overview')}><span className="brandMark">{initials(project||'ragbits')}</span><div><b>{project||'Console'}</b><small>Ragbits console</small></div></a>
            {selectedProject && <div className="projectCard"><i className={`dot ${selectedProject.state}`}/><div><b>{selectedProject.state}</b><small>{[selectedProject.framework, placement(selectedProject)].filter(Boolean).join(' · ')}</small></div>{selectedProject.state==='healthy' && <a className="chatLink" href={chatHref(selectedProject)} target="_blank" rel="noreferrer" title={selectedProject.chat_url}>Chat <I name="external" size={13}/></a>}</div>}
            {!denied && groups.map(group => { const items=group.items.filter(i=>i.show&&installed(i.route)); return items.length ? <nav key={group.cap} aria-label={group.cap}><p>{group.cap}</p>{items.map(item => <a key={item.route} className={active(item.route)?'active':''} href={`${BASE}${ROUTE_PATHS[item.route]}`} onClick={e=>navigate(e,item.route)}><I name={item.icon}/><span>{item.label}</span></a>)}</nav> : null })}
            <div className="identity"><span className="avatar">{initials(me?.display_name??session?.display_name??'Administrator')}</span><div><b>{me?.display_name??session?.display_name??'Administrator'}</b><small>{me?.subject??session?.subject??'Local administrator'}</small></div>{signOut&&<button className="signOut" onClick={signOut}>Sign out</button>}</div>
        </aside>
        {error&&<div className="error toast">{error}</div>}
        <div className={`workspace${route==='analytics'&&showAnalytics&&!denied?' fill':''}`}>
            {onInsights&&project&&<div className="insightsBar">
                <InsightsTabs items={insightsItems} statuses={insights.statuses} current={route} onNavigate={navigate}/>
                {route==='analytics'
                    ? <>{drillLink&&<DrillContext link={drillLink} statuses={insights.statuses} onNavigate={navigate}/>}<InsightsSetup statuses={insights.statuses} pending={insights.pending} onRefresh={insights.refresh} onNavigate={navigate} onDrill={drillIn}/></>
                    : routeStatus&&<PageStatus status={routeStatus} pending={insights.pending.has(routeStatus.feature.id)} onNavigate={navigate} onDrill={drillIn}/>}
            </div>}
            <Suspense fallback={null}>{(denied || route!=='analytics' || !showAnalytics) && page()}</Suspense>
            {analyticsMounted&&!denied&&showAnalytics&&<div className="analyticsHost" style={route==='analytics'?undefined:{display:'none'}}><Suspense fallback={null}><AnalyticsPage project={project} openConversation={target=>openConversation(undefined,target)} browseHistory={seeConversations}/></Suspense></div>}
        </div>
    </div>
}
// The last theme worn, before anything renders: the sign-in gate and the first frame wear it too.
applyConsoleTheme(rememberedConsoleTheme(), typeof matchMedia === 'function' && matchMedia(PREFERS_DARK).matches)
createRoot(document.getElementById('root')!).render(<SignInGate>{(session,signOut,recheck)=>location.pathname === '/admin/sign-ins' ? <SignInsPage /> : <App session={session} signOut={signOut} onAuthLost={recheck}/>}</SignInGate>)
