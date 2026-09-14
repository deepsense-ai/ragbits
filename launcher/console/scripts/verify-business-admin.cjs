// Runs against a built console preview with mocked API fixtures. Never executes a real workflow.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const origin = process.env.CONSOLE_URL || 'http://127.0.0.1:4174';
const output = process.env.UI_SMOKE_OUTPUT || '/tmp/console-smoke';
const permissions = { allow: ['projects.read','conversations.read','analytics.read','analytics.layouts.write','analytics.query','workflows.read','workflows.manage','workflows.run'].map(permission=>({permission})), deny: [] };
const me = { subject:'admin@example.com', display_name:'Console reviewer', role:'admin', permissions };
const bot = { id:'demo', name:'Weekly summary', description:'Compile the weekly activity summary for review.', production:true, enabled:true, triggers:['manual','schedule'], config_schema:{type:'object',properties:{channel:{type:'string', title:'Channel'}, fixed:{type:'string',default:'fixed',admin_editable:false}}},run_params_schema:{type:'object',properties:{message:{type:'string',title:'Message'}}},stats:{last_run_at:'2026-09-09T10:00:00Z',last_status:'success',window_24h:{successful:9,failed:1},window_7d:{successful:63,failed:3}}};
// An application dataset that replaced a table the application used to serve under `app_turns`.
const column = (name,type,role=null)=>({name,type,title:name,role,filters:[],description:''});
const panel = {id:'pivot',title:'All exchanges',plugin:'Datagrid',columns:[],group_by:[],split_by:[],aggregates:{},sort:[['at','desc']],filter:[],time_bucket:null,width:12,height:5,legacy_ids:['app-turn-pivot']};
const dataset = {id:'acme.turns',version:1,title:'Exchanges',description:'One row per exchange.',legacy_tables:['app_turns'],columns:[column('at','datetime','time'),column('surface','string','category'),column('user_email','string'),column('total_tokens','integer','value'),column('estimated_cost','float','value')],metrics:[{id:'total_cost',title:'spend',format:'currency_usd'}],panels:[panel],limits:{default_rows:100,max_rows:100}};
const discovery = {schema_version:1,imports:true,datasets:[dataset]};
const answer = {dataset:{id:'acme.turns',version:1},rows:[{at:'2026-09-09T10:00:00+00:00',surface:'slack',user_email:'demo@example.com',total_tokens:1200,estimated_cost:0.02}],metrics:{total_cost:0.02},stats:{returned_rows:1,limit:100,truncated:false,complete:true,total_rows:null,stop_reason:null}};
const imported = {panels:[{dataset:'acme.turns',title:'Earlier exchanges',config:{plugin:'Datagrid',columns:['surface','user_email','total_tokens','estimated_cost']}}]};
const nativeFacts = { scope:{all_tenants:true,agents:['hostapp'],limit:100},dimensions:[],label_columns:[],conversations:[],turns:[],annotations:[],subagents:[],stats:{returned_conversations:0,returned_rows:0,annotated_conversations:0,annotation_facts:0,truncated:false},totals:{turns:0,messages:0,total_tokens:0,cost_usd:null} };
(async()=>{
 fs.mkdirSync(output,{recursive:true}); const browser=await chromium.launch({headless:true});const results=[];
 try { for(const width of [1440,390]) {
  const context=await browser.newContext({viewport:{width,height:1000}});const page=await context.newPage();const errors=[];const requests=[];let saveFails=true;
  page.on('pageerror',e=>errors.push(e.message));page.on('dialog',dialog=>dialog.accept());
  await page.route('**/ragbits/api/**',async route=>{
   const req=route.request(),url=new URL(req.url()),p=url.pathname,method=req.method();requests.push({path:p,method,body:req.postData()});let body={},status=200;
   if(p.endsWith('/session')) body={...me,authenticated:true,must_change_password:false,providers:[]};
   else if(p.endsWith('/me')) body=me;
   else if(p.endsWith('/agents')) body={agents:[{name:'hostapp',provider:'local',state:'healthy',path:'/hostapp',framework:'ragbits',autostart:true}]};
   else if(p.endsWith('/overview')) body={stats:{agents:1,running:1,uptime_secs:100},settings:{version:'0.1.0',server_port:8000}};
   else if(p.endsWith('/plugins')) body={plugins:[]};
   else if(p.endsWith('/agents/hostapp')) body={live:{features:{analytics:{panel:{endpoint:'/api/analytics/facts'},datasets:{endpoint:'/api/analytics/datasets'}}}}};
   else if(p.endsWith('/workflows')) body=[bot];
   else if(p.includes('/workflows/timeseries')) body={range:url.searchParams.get('range'),buckets:Array.from({length:7},(_,i)=>({start:`2026-09-0${i+1}T00:00:00Z`,successful:10+i,failed:i%3}))};
   else if(p.endsWith('/workflows/demo/config')) {if(method==='GET')body={enabled:true,config:{channel:'weekly',fixed:'fixed'}};else if(saveFails){status=503;body={detail:'Temporary failure'}}}
   else if(p.endsWith('/workflows/demo/runs')) body=[{id:'r1',status:'success',started_at:'2026-09-09T10:00:00Z',summary:'Summary delivered'}];
   else if(p.endsWith('/workflows/demo/run')) body={status:'success',summary:'Mock workflow completed',error:null};
   else if(p.endsWith('/analytics/datasets')) body=discovery;
   else if(p.endsWith('/analytics/datasets/imports')) body=imported;
   else if(p.endsWith('/analytics/datasets/acme.turns/query')) body=answer;
   else if(p.endsWith('/analytics/query')) body={title:'Tokens by agent',explanation:'Total tokens grouped by agent.',table:'turns',config:{plugin:'Datagrid',group_by:['agent'],columns:['total_tokens']}};
   else if(p.includes('/analytics/tables/')) body={source:'aggregate',rows:[{key:['tenant','conversation',url.searchParams.has('after')?2:1],value:{event_type:'TOOL_CALL_START',event:{toolCallName:'search'}}}],next:url.searchParams.has('after')?null:['tenant','conversation',1]};
   else if(p.endsWith('/analytics/layouts/hostapp/personal')) {status=204;body=null;}
   else if(p.endsWith('/analytics/facts')) body=nativeFacts;
   else if(p.endsWith('/analytics/layouts/hostapp')) body={personal:null,main:{version:2,panels:[{id:'native',title:'Ragbits conversations',table:'conversations',config:{plugin:'Datagrid',columns:['conversation_id','turns']},x:0,y:0,w:12,h:5},{id:'app-turn-pivot',title:'Saved exchanges',table:'app_turns',config:{plugin:'Datagrid',columns:['surface','total_tokens']},x:0,y:5,w:12,h:5}]}};
   else {status=404;body={detail:'No fixture for '+p};}
   await route.fulfill({status,contentType:'application/json',body:body===null?'':JSON.stringify(body)});
  });
  await page.goto(origin+'/ragbits/admin/workflows');await page.getByRole('button',{name:'Configure Weekly summary',exact:true}).waitFor();
  await page.screenshot({path:path.join(output,`workflows-${width}.png`),fullPage:true});
  await page.getByRole('button',{name:'Configure Weekly summary',exact:true}).click();await page.getByLabel('Channel',{exact:true}).fill('edited');await page.getByRole('button',{name:'Save configuration',exact:true}).click();await page.getByRole('alert').waitFor();assert.equal(await page.getByLabel('Channel',{exact:true}).inputValue(),'edited');saveFails=false;
  await page.screenshot({path:path.join(output,`workflow-editor-${width}.png`),fullPage:true});
  await page.getByRole('button',{name:'Save configuration',exact:true}).click();await page.getByRole('dialog').waitFor({state:'hidden'});
  await page.getByRole('button',{name:'Run Weekly summary',exact:true}).click();await page.getByLabel('Message',{exact:true}).fill('test');await page.getByRole('button',{name:'Run now',exact:true}).click();await page.getByText('Mock workflow completed').waitFor();await page.getByRole('button',{name:'Close',exact:true}).click();
  assert.equal(await page.getByRole('link',{name:'Business analytics',exact:true}).count(),0);
  await page.getByRole('link',{name:'Analytics',exact:true}).click();
  await page.getByText('Ragbits conversations',{exact:true}).waitFor({timeout:30000});
  await page.locator('#layout-status').filter({hasText:'project layout'}).waitFor();
  await page.locator('.analytics-menu summary').filter({hasText:'layout'}).click();
  // A saved panel on the retired key reads the dataset that declared it.
  await page.getByText('Saved exchanges',{exact:true}).waitFor();
  await page.getByRole('button',{name:'import earlier saved panels',exact:true}).click();
  await page.getByText('Earlier exchanges',{exact:true}).waitFor();
  await page.getByRole('textbox',{name:'Ask analytics'}).fill('Show tokens by agent');
  await page.getByRole('button',{name:'Generate panel',exact:true}).click();
  await page.getByText('Tokens by agent',{exact:true}).waitFor();
  await page.locator('.analytics-menu summary').filter({hasText:'layout'}).click();
  await page.getByRole('button',{name:'save as mine',exact:true}).click();
  await page.locator('#layout-status').filter({hasText:'your layout'}).waitFor();
  await page.getByRole('button',{name:'Browse original history records'}).click();
  await page.getByRole('combobox',{name:/^History table/}).selectOption('tool_calls');
  await page.getByText('Launcher aggregate · page 1 · 1 records',{exact:true}).waitFor();
  await page.getByRole('button',{name:'Next page',exact:true}).click();
  await page.getByText('Launcher aggregate · page 2 · 1 records',{exact:true}).waitFor();
  await page.screenshot({path:path.join(output,`unified-analytics-${width}.png`),fullPage:true});
  await page.goto(origin+'/ragbits/admin/business-analytics');
  await page.getByText('Ragbits conversations',{exact:true}).waitFor({timeout:30000});
  assert.deepEqual(errors,[]);assert.equal(requests.filter(r=>r.method==='POST'&&r.path.includes('/workflows/')).length,1);assert.ok(requests.filter(r=>r.method==='PUT'&&r.path.includes('/workflows/')).every(r=>!JSON.parse(r.body).config.fixed));const saved=requests.find(r=>r.method==='PUT'&&r.path.endsWith('/analytics/layouts/hostapp/personal'));assert.ok(saved);assert.ok(JSON.parse(saved.body).panels.some(p=>p.id==='app-turn-pivot'&&p.table==='app_turns'));assert.equal(requests.filter(r=>r.path.includes('business-analytics')).length,0);
  results.push({width,pageErrors:errors,manualRuns:1,configurationRecovery:true,unifiedAnalytics:true,queryPanel:true,historyPagination:true});await context.close();
 } } finally {await browser.close();}
 fs.writeFileSync(path.join(output,'results.json'),JSON.stringify(results,null,2));console.log(JSON.stringify(results,null,2));
})().catch(e=>{console.error(e);process.exitCode=1});
