// Headless approval checks. Pass a fresh output directory and a Linux mcpguard binary.
// Uses the real WSL gateway and disposable loopback tools. Route overrides below are
// deliberately client-only. No ZCode/model session participates.
const {chromium}=require("playwright-core");
const {spawn}=require("node:child_process");
const {once}=require("node:events");
const {createInterface}=require("node:readline");
const {mkdirSync,writeFileSync,readFileSync}=require("node:fs");
const {createHash}=require("node:crypto");
const {join}=require("node:path");
const assert=require("node:assert/strict");
const [out,binary]=process.argv.slice(2);
const base="http://127.0.0.1:18988/";
const probe="diagnostics__probe";
const metrics="metrics__sample";
const evidence={scope:"Real loopback gateway and Chromium. Client-side injections explicitly listed. No ZCode.",
  real:[],injected:[],pageErrors:0,expected503:0,consoleErrors:0};
const fixture=String.raw`
import hashlib,json,os,pathlib,sys,tempfile
sys.path.insert(0,"tests/integration")
from live_service import running
from agents.deterministic import exchange,message
os.umask(0o077)
binary = pathlib.Path(sys.argv[1]).expanduser().resolve(strict=True)
with tempfile.TemporaryDirectory(prefix="landscape-pins-") as private:
    home = pathlib.Path(private)
    for revision in (1,2):
        cmd = [sys.executable,"-B","-m","tools.live","--gateway",str(binary),"--state-dir",private,
               "--port","18987","--admin-port","18988","--metrics-port","18989","--probe-port","18990",
               "--revision",str(revision)]
        with running(cmd,home) as (meta,run):
            auth={"Authorization":"Bearer "+(home/"data.token").read_text().strip()}
            def discover(i):
                code,data=exchange(18987,message("tools/list",i),auth)
                assert code==200
                return sorted(t["name"] for t in data["result"]["tools"])
            # Only the parent test reads this private pipe. Do not persist credentials.
            print(json.dumps(dict(epoch=meta["epoch"],revision=revision,visible=discover("before"),
                gateway=hashlib.sha256(binary.read_bytes()).hexdigest(),
                admin=(home/"admin.token").read_text().strip(),reader=(home/"reader.token").read_text().strip())),flush=True)
            if sys.stdin.readline().strip()!="next":
                break
            print(json.dumps(dict(visible=discover("after"))),flush=True)
`;
function service(){
  const cwd=process.cwd().replace(/^([a-z]):/i,(_,d)=>"/mnt/"+d.toLowerCase()).replaceAll("\\","/");
  const args=["python3","-B","-u","-c",fixture,binary];
  const win=process.platform==="win32";
  const proc=win?spawn("wsl.exe",["-d","Ubuntu-24.04","--cd",cwd,"--exec",...args],{windowsHide:true}):
    spawn(args[0],args.slice(1));
  const exit=once(proc,"exit");
  proc.stderr.resume();
  const stream=createInterface({input:proc.stdout})[Symbol.asyncIterator]();
  return {
    read:async()=>{
      let timeout;
      try{
        const row=await Promise.race([stream.next(),new Promise((_,reject)=>{
          timeout=setTimeout(()=>reject(Error("WSL fixture deadline")),75000);
        })]);
        if(row.done)throw Error("WSL fixture exited before the next observation");
        return JSON.parse(row.value);
      }finally{clearTimeout(timeout);}
    },
    advance(){proc.stdin.write("next\n");},
    async stop(){proc.stdin.end();const [code]=await exit;assert.equal(code,0,"isolated service cleanup");}
  };
}
const id=(page,key)=>page.getByTestId("live-"+key);
const panel=(page,tool)=>id(page,"pending").filter({hasText:tool});
const button=(page,tool)=>panel(page,tool).getByTestId("live-approve");
const retry=(page,tool)=>panel(page,tool).getByRole("button",{name:"重新获取证据"});
const waitText=(page,selector,text)=>page.locator(selector).filter({hasText:text}).waitFor();
const waitButton=(page,tool,enabled)=>page.waitForFunction(([name,ready])=>{
  const card=[...document.querySelectorAll('[data-testid="live-pending"]')].find(item=>item.innerText.includes(name));
  const btn=card?.querySelector('[data-testid="live-approve"]');
  return !!btn && btn.disabled!==ready;
},[tool,enabled]);

async function open(browser,session,role,inject){
  const page=await browser.newPage({viewport:{width:1366,height:768},reducedMotion:"reduce",locale:"zh-CN"});
  page.setDefaultTimeout(12000);
  page.on("pageerror",()=>evidence.pageErrors++);
  page.on("console",message=>{
    if(message.type()!=="error")return;
    if(message.text().includes("503") && message.location().url.endsWith("/pins"))evidence.expected503++;
    else evidence.consoleErrors++;
  });
  if(inject)await inject(page);
  for(let n=0;;n++){
    try{await page.goto(base);break;}
    catch(err){
      if(n===15||!err.message.includes("ERR_CONNECTION_REFUSED"))throw err;
      await new Promise(resolve=>setTimeout(resolve,300));
    }
  }
  await page.getByLabel("管理令牌").fill(session[role]);
  await page.getByRole("button",{name:"连接",exact:true}).click();
  await page.getByTestId("live").waitFor();
  assert.equal(await id(page,"epoch").getAttribute("data-epoch"),session.epoch);
  return page;
}

async function approve(page,session,tool){
  await waitButton(page,tool,true);
  const pending=await panel(page,tool).locator(".pin-digest code").last().innerText();
  const posted=page.waitForResponse(r=>r.url()===base+"approve" && r.request().method()==="POST");
  await button(page,tool).click();
  const reply=await posted;
  assert.equal(reply.status(),202);
  const body=reply.request().postDataJSON();
  assert.deepEqual(body,{tool,digest:pending});
  const receipt=await reply.json();
  assert.equal(receipt.control_epoch,session.epoch);
  await id(page,"confirm").filter({hasText:"票号 #"+receipt.ticket+" · 网关已应用操作"}).waitFor();
  await panel(page,tool).waitFor({state:"hidden"});
  evidence.real.push({approval:tool,revision:session.revision,epoch:session.epoch,digest:pending,
    http:reply.status(),ticket:receipt.ticket,hash:new URL(page.url()).hash||"#live",applied:true});
}

async function picture(page,name){
  assert.equal(await page.locator("input[type=password]").count(),0);
  await page.evaluate(()=>document.fonts.ready);
  await page.screenshot({path:join(out,name+".png")});
}

async function initial(browser,session){
  assert.deepEqual(session.visible,[]);
  let status=202, missing=true;
  const page=await open(browser,session,"admin",async p=>{
    await p.route(base+"pins",route=>status?route.fulfill({status,json:[]}):route.continue());
    await p.route(base+"evidence",route=>missing?route.fulfill({status:200,json:{experiments:{}}}):route.continue());
  });
  await waitText(page,".pin-state","正在读取工具指纹");
  assert.equal(await page.getByText("当前无待审指纹",{exact:true}).count(),0);
  status=200;
  await waitText(page,".pin-state","当前无待审指纹");
  status=503;
  await waitText(page,".pin-state","指纹信息暂时不可用");
  assert.equal(await page.getByText("当前无待审指纹",{exact:true}).count(),0);
  evidence.injected.push("GET /pins 202 [] loading","200 [] ready","503 unavailable");
  status=0;
  await page.getByRole("button",{name:"重新获取证据"}).first().click();
  await waitButton(page,metrics,false);
  await waitButton(page,probe,false);
  evidence.injected.push("missing startup definitions blocked first registration");
  missing=false;
  await retry(page,metrics).click();
  for(const tool of [metrics,probe]) {
    await waitButton(page,tool,true);
    if(tool===probe) await picture(page,"initial-definition");
    const shown=JSON.parse(await panel(page,tool).locator("pre").innerText());
    assert.equal(shown.name,tool.split("__")[1]);
    assert.deepEqual(shown.inputSchema.properties.node.enum,["gateway"]);
    assert(shown.description && shown.inputSchema.required.includes("node"));
    await approve(page,session,tool);
  }
  await page.close();
}

async function changed(browser,session){
  assert.deepEqual(session.visible,[metrics]);
  const reader=await open(browser,session,"reader");
  await panel(reader,probe).waitFor();
  assert.equal(await id(reader,"approve").count(),0);
  const pending=await panel(reader,probe).locator(".pin-digest code").last().innerText();
  await picture(reader,"reader-before");
  await reader.locator('a[href="#pins"]').click();
  await panel(reader,probe).waitFor();
  assert.equal(await id(reader,"approve").count(),0);
  const denied=await reader.request.post(base+"approve",{headers:{Authorization:"Bearer "+session.reader},data:{tool:probe,digest:pending}});
  assert.equal(denied.status(),403);
  evidence.real.push({reader:"no approval button on either surface",http:403});
  await reader.close();

  let stale=true;
  const page=await open(browser,session,"admin",async p=>{
    await p.route(base+"evidence",async route=>{
      if(!stale)return route.continue();
      const response=await route.fetch(), json=await response.json();
      const entry=json.experiments.live_definitions[probe];
      entry.baseline.digest=entry.current_digest;
      return route.fulfill({response,json});
    });
  });
  await waitButton(page,probe,false);
  await page.locator('a[href="#pins"]').click();
  await waitButton(page,probe,false);
  assert.equal(await page.locator("#pins tbody button:enabled").count(),0);
  evidence.injected.push("mismatched approved digest blocked live and pins surfaces");
  stale=false;
  await retry(page,probe).click();
  await waitButton(page,probe,true);
  await panel(page,probe).locator("summary").click();
  assert.equal(await panel(page,probe).locator(".pin-description mark").count(),2);
  const defs=JSON.parse(await panel(page,probe).locator("pre").innerText());
  assert.equal(defs["已批准"].inputSchema.properties.node.maxLength,48);
  assert.equal(defs["当前"].inputSchema.properties.node.maxLength,16);
  await panel(page,probe).locator("summary").click();
  await staleReceipt(page,session);
  await page.close();
  // Fresh, entirely unmodified browser session for the real approval screenshots.
  const real=await open(browser,session,"admin");
  await waitButton(real,probe,true);
  await picture(real,"before");
  await panel(real,probe).locator("summary").click();
  await real.evaluate(()=>window.scrollTo(0,0));
  await picture(real,"compare");
  await real.screenshot({path:join(out,"compare-full.png"),fullPage:true});
  await panel(real,probe).locator("summary").click();
  await real.locator('a[href="#pins"]').click();
  await approve(real,session,probe);
  await id(real,"confirm").scrollIntoViewIfNeeded();
  await picture(real,"after");
  await real.close();
}

async function staleReceipt(page,session){
  // Hold an already-started poll across a synthetic 202. It must not confirm it.
  const held=Promise.withResolvers(), release=Promise.withResolvers(), later=Promise.withResolvers();
  const rejectNow=Promise.withResolvers();
  const bounded=async barrier=>{
    let timer;
    try {
      await Promise.race([barrier.promise,new Promise((_,reject)=>{
        timer=setTimeout(()=>reject(Error("Control polling deadline")),8000);
      })]);
    }finally{clearTimeout(timer);}
  };
  const ticket=801;
  let first=true;
  await page.route(base+"state",async route=>{
    const response=await route.fetch();
    const json=await response.json();
    const old=first;
    if (old) {first=false;held.resolve();await release.promise;}
    else {later.resolve();await rejectNow.promise;}
    await route.fulfill({response,json:{...json,completed:ticket,submitted:ticket,control_pending:false,
      result:old?"published":"rejected"}});
  });
  await page.route(base+"approve",route=>route.fulfill({status:202,json:{ticket,control_epoch:session.epoch}}));
  try {
    await bounded(held);
    await button(page,probe).click();
    await id(page,"confirm").filter({hasText:"已受理 #801"}).waitFor();
    release.resolve();
    await bounded(later);
    assert.match(await id(page,"confirm").innerText(),/已受理 #801/);
    rejectNow.resolve();
    await id(page,"confirm").filter({hasText:"操作被拒绝"}).waitFor();
    evidence.injected.push("same-ticket stale poll ignored","fresh rejected receipt never promoted to applied");
  } finally {
    release.resolve();rejectNow.resolve();
    await page.unroute(base+"state");
    await page.unroute(base+"approve");
  }
  const foreign=(session.epoch[0]==="1"?"2":"1")+session.epoch.slice(1);
  await page.route(base+"approve",route=>route.fulfill({status:202,json:{ticket:802,control_epoch:foreign}}));
  try {
    await button(page,probe).click();
    await id(page,"confirm").filter({hasText:"网关控制会话已更换"}).waitFor();
    evidence.injected.push("a receipt from another control epoch was not accepted");
  }finally{await page.unroute(base+"approve");}
}

(async()=>{
  mkdirSync(out);
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROME});
  evidence.browser=browser.version();
  evidence.assets=Object.fromEntries(["index.html","assets/main.js","assets/main.css"].map(n=>
    [n,createHash("sha256").update(readFileSync(join("web-admin/dist",n))).digest("hex")]));
  const server=service();
  try {
    for(const run of [initial,changed]){
      const ctx=await server.read();
      await run(browser,ctx);
      server.advance();
      const result=await server.read();
      assert.deepEqual(result.visible,[probe,metrics]);
      evidence.real.push({epoch:ctx.epoch,revision:ctx.revision,gateway:ctx.gateway,before:ctx.visible,after:result.visible});
    }
    assert.equal(evidence.pageErrors,0);
    assert.equal(evidence.consoleErrors,0);
    evidence.verified=true;
    console.log("Verified real approvals and read-only denial, with independent injected negative cases");
  }finally{
    await browser.close();
    await server.stop();
    writeFileSync(join(out,"checks.json"),JSON.stringify(evidence,null,2)+"\n");
  }
})().catch(e=>{console.error(String(e.message).replace(/[a-f\d]{64}/gi,"[redacted]").slice(0,300));process.exitCode=1;});
