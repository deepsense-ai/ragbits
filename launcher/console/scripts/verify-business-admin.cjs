// Runs against a built console preview with mocked API fixtures. Never executes a real workflow.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const schemas = require('./business-schemas.json');
const origin = process.env.CONSOLE_URL || 'http://127.0.0.1:4174';
const output = process.env.UI_SMOKE_OUTPUT || '/tmp/console-smoke';
const permissions = { allow: ['projects.read','conversations.read','analytics.read','analytics.layouts.write','workflows.read','workflows.manage','workflows.run'].map(permission=>({permission})), deny: [] };
const me = { subject:'admin@example.com', display_name:'Console reviewer', role:'admin', permissions };
const bot = { id:'demo', name:'Weekly summary', description:'Compile the weekly activity summary for review.', production:true, enabled:true, triggers:['manual','schedule'], config_schema:{type:'object',properties:{channel:{type:'string', title:'Channel'}, fixed:{type:'string',default:'fixed',admin_editable:false}}},run_params_schema:{type:'object',properties:{message:{type:'string',title:'Message'}}},stats:{last_run_at:'2026-09-09T10:00:00Z',last_status:'success',window_24h:{successful:9,failed:1},window_7d:{successful:63,failed:3}}};
const turns = [Object.fromEntries(Object.entries(schemas.turns).map(([key,type])=>[key,type==='string'?'':type==='datetime'?'2026-09-09T10:00:00Z':0]))];
Object.assign(turns[0],{surface:'slack',session_key:'thread-1',message_id:'m1',user_email:'demo@example.com',total_tokens:1200,estimated_cost:0.02});
const facts = { dimensions:[],label_columns:[],schemas,scope:{limit:100},turns,llm_calls:[],tools:[],annotations:[],stats:{orphaned_annotations:0,truncated:false},summary:{total_conversations:0,measured_conversations:0,turns_with_stats:1,total_tokens:1200,total_cost:.02,unpriced_calls:0,non_chat_sessions:1,stats_coverage:null,annotation_coverage:null}};
const nativeFacts = { scope:{all_tenants:true,agents:['hostapp'],limit:100},dimensions:[],label_columns:[],conversations:[],turns:[],annotations:[],subagents:[],stats:{returned_conversations:0,returned_rows:0,annotated_conversations:0,annotation_facts:0,truncated:false},totals:{turns:0,messages:0,total_tokens:0,cost_usd:null} };
const layout = {version:1,panels:[{id:'turn-pivot',title:'Business turns',table:'turns',config:{plugin:'Datagrid',columns:['surface','user_email','total_tokens','estimated_cost']},x:0,y:0,w:12,h:5}]};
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
   else if(p.endsWith('/agents/hostapp')) body={live:{features:{analytics:{panel:{endpoint:'/api/analytics/facts'}}}}};
   else if(p.endsWith('/workflows')) body=[bot];
   else if(p.includes('/workflows/timeseries')) body={range:url.searchParams.get('range'),buckets:Array.from({length:7},(_,i)=>({start:`2026-09-0${i+1}T00:00:00Z`,successful:10+i,failed:i%3}))};
   else if(p.endsWith('/workflows/demo/config')) {if(method==='GET')body={enabled:true,config:{channel:'weekly',fixed:'fixed'}};else if(saveFails){status=503;body={detail:'Temporary failure'}}}
   else if(p.endsWith('/workflows/demo/runs')) body=[{id:'r1',status:'success',started_at:'2026-09-09T10:00:00Z',summary:'Summary delivered'}];
   else if(p.endsWith('/workflows/demo/run')) body={status:'success',summary:'Mock workflow completed',error:null};
   else if(p.endsWith('/business-analytics/facts')) body=facts;
   else if(p.endsWith('/business-analytics/layouts')) body={personal:null,main:layout,main_updated_by:'admin@example.com',main_updated_at:'2026-09-09T00:00:00Z'};
   else if(p.includes('/business-analytics/layouts/')) {status=204;body=null;}
   else if(p.endsWith('/analytics/facts')) body=nativeFacts;
   else if(p.endsWith('/analytics/layouts/hostapp')) body={personal:null,main:{version:2,panels:[{id:'native',title:'Ragbits conversations',table:'conversations',config:{plugin:'Datagrid',columns:['conversation_id','turns']},x:0,y:0,w:12,h:5}]}};
   else {status=404;body={detail:'No fixture for '+p};}
   await route.fulfill({status,contentType:'application/json',body:body===null?'':JSON.stringify(body)});
  });
  await page.goto(origin+'/ragbits/admin/workflows');await page.getByRole('button',{name:'Configure Weekly summary',exact:true}).waitFor();
  await page.screenshot({path:path.join(output,`workflows-${width}.png`),fullPage:true});
  await page.getByRole('button',{name:'Configure Weekly summary',exact:true}).click();await page.getByLabel('Channel',{exact:true}).fill('edited');await page.getByRole('button',{name:'Save configuration',exact:true}).click();await page.getByRole('alert').waitFor();assert.equal(await page.getByLabel('Channel',{exact:true}).inputValue(),'edited');saveFails=false;
  await page.screenshot({path:path.join(output,`workflow-editor-${width}.png`),fullPage:true});
  await page.getByRole('button',{name:'Save configuration',exact:true}).click();await page.getByRole('dialog').waitFor({state:'hidden'});
  await page.getByRole('button',{name:'Run Weekly summary',exact:true}).click();await page.getByLabel('Message',{exact:true}).fill('test');await page.getByRole('button',{name:'Run now',exact:true}).click();await page.getByText('Mock workflow completed').waitFor();await page.getByRole('button',{name:'Close',exact:true}).click();
  await page.getByRole('link',{name:'Business analytics',exact:false}).click();await page.locator('.businessAnalytics .analytics-status').filter({hasText:'1 measured turns'}).waitFor({timeout:30000});
  await page.locator('.businessAnalytics perspective-viewer').waitFor();await page.screenshot({path:path.join(output,`business-analytics-${width}.png`),fullPage:true});
  await page.locator('.businessAnalytics .panel-heading h2').dblclick();await page.locator('.businessAnalytics .panel-heading input').fill('Renamed panel');await page.locator('.businessAnalytics .panel-heading input').press('Enter');await page.getByRole('button',{name:'Save',exact:true}).click();await page.locator('.businessAnalytics .analytics-layout-message').filter({hasText:'Saved as your layout'}).waitFor();
  await page.getByRole('button',{name:'About this data',exact:true}).click();await page.getByRole('dialog',{name:'About this data',exact:true}).waitFor();await page.getByRole('button',{name:'Close',exact:true}).click();
  // Switching dashboards in one browser must not initialise Perspective WASM twice.
  await page.getByRole('link',{name:'Analytics',exact:true}).click();await page.getByText('Ragbits conversations',{exact:true}).waitFor({timeout:30000});await page.screenshot({path:path.join(output,`native-analytics-${width}.png`),fullPage:true});
  await page.getByRole('link',{name:'Business analytics',exact:false}).click();await page.locator('.businessAnalytics .analytics-status').filter({hasText:'1 measured turns'}).waitFor({timeout:30000});
  assert.deepEqual(errors,[]);assert.equal(requests.filter(r=>r.method==='POST').length,1);assert.ok(requests.filter(r=>r.method==='PUT'&&r.path.includes('/workflows/')).every(r=>!JSON.parse(r.body).config.fixed));assert.ok(requests.some(r=>r.method==='PUT'&&r.path.endsWith('/business-analytics/layouts/personal')));
  results.push({width,pageErrors:errors,manualRuns:1,configurationRecovery:true,bothAnalytics:true});await context.close();
 } } finally {await browser.close();}
 fs.writeFileSync(path.join(output,'results.json'),JSON.stringify(results,null,2));console.log(JSON.stringify(results,null,2));
})().catch(e=>{console.error(e);process.exitCode=1});
