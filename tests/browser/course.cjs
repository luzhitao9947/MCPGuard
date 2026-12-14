// CLI test dependency only. Use an external playwright-core and installed Chromium browser.
const { chromium } = require("playwright-core");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { once } = require("node:events");
const readline = require("node:readline");
const { setTimeout: wait } = require("node:timers/promises");
const { createHash } = require("node:crypto");

const out = process.argv[2];
const binary = process.argv[3];
const cwd = process.cwd();
const write = (file, value) => fs.writeFileSync(path.join(out,file),JSON.stringify(value,null,2)+"\n",{flag:"wx"});
const sha = bytes => createHash("sha256").update(bytes).digest("hex");

function start() {
  const script = [
    "import sys, tempfile", "from pathlib import Path", "from tools.demo_v2 import demo",
    "root=Path.home()/'.cache/mcpguard/demo'", "root.mkdir(parents=True,exist_ok=True,mode=0o700)",
    "demo(Path(sys.argv[1]).resolve(strict=True), Path('web-admin/dist').resolve(strict=True),",
    "     Path(tempfile.mkdtemp(dir=root,prefix='run-')), wait_for_exit=sys.stdin.readline)",
  ].join("\n");
  const args = ["python3","-B","-u","-c",script,binary];
  const win = process.platform==="win32";
  const proc = win ? spawn("wsl.exe",["-d",process.env.WSL_DISTRO_NAME || "Ubuntu-24.04","--cd",
    cwd.replace(/^([a-z]):/i,(_,d)=>"/mnt/"+d.toLowerCase()).replaceAll("\\","/"),"--exec",...args],{windowsHide:true})
    : spawn(args[0],args.slice(1));
  proc.stderr.resume();
  const exit = once(proc,"exit");
  const ready = new Promise((resolve,reject)=>{
    const timer = setTimeout(()=>reject(Error("Demo startup deadline")),90000);
    const info = {};
    readline.createInterface({input:proc.stdout}).on("line", line=>{
      const m = /^(Console|Administrator|Reader|Run directory) (.+)$/.exec(line);
      if (m) info[m[1]] = m[2];
      if (Object.keys(info).length===4) { clearTimeout(timer); resolve(info); }
    });
    proc.on("exit",()=>{clearTimeout(timer);reject(Error("Demo exited"));});
  });
  return {ready, stop:async()=>{ proc.stdin.end("\n"); const [code] = await exit; assert.equal(code,0,"demo cleanup"); }};
}

async function round(browser, number) {
  const demo = start();
  const context = await browser.newContext({viewport:{width:1366,height:768},locale:"zh-CN",reducedMotion:"reduce"});
  const page = await context.newPage();
  page.setDefaultTimeout(30000);
  const capture = {browser:browser.version(),round:number,dimensions:[],assets:{},controls:[],steps:[],errors:[],offline:[]};
  let offline = false;
  try {
    const info = await demo.ready;
    const address = info.Console;
    capture.session = info["Run directory"];
    const admin = info.Administrator, reader = info.Reader;
    assert.match(address,/^http:\/\/127\.0\.0\.1:\d+\/$/);
    page.on("pageerror",e=>capture.errors.push(e.message));
    page.on("console",msg=>{if (msg.type()==="error") (offline ? capture.offline : capture.errors).push(
      (msg.location().url || "").replace(address,"/") + " " + msg.text());});
    const tasks = [];
    page.on("response",response=>{
      const uri=new URL(response.url()).pathname;
      if (["/","/assets/main.js","/assets/main.css"].includes(uri)) {
        tasks.push(response.body().then(b=>{
          capture.assets[uri]={status:response.status(),sha256:sha(b)};
        }));
      }
      if (response.request().method()==="POST") tasks.push(response.json().then(body=>{
        capture.controls.push({uri,status:response.status(),...body});
      }));
    });
    const get = async uri=>{
      const response = await context.request.get(address+uri,{headers:{Authorization:"Bearer "+reader}});
      assert.equal(response.status(),200,uri);
      return response.json();
    };
    const snapshot = async (name,width,height)=>{
      await page.setViewportSize({width,height});
      await page.evaluate(()=>document.fonts.ready);
      const dims = await page.evaluate(()=>({width:innerWidth,height:innerHeight,scroll:document.documentElement.scrollWidth}));
      assert.ok(dims.scroll<=width, JSON.stringify(dims));
      capture.dimensions.push({name,...dims});
      if (number===1) {
        assert.equal(await page.locator("input[type=password]").count(),0);
        const text = await page.locator("body").innerText();
        assert(!text.includes(admin) && !text.includes(reader));
        await page.screenshot({path:path.join(out,name+".png")});
      }
    };
    const button = name=>page.getByRole("button",{name,exact:true});
    async function login(secret) {
      await page.getByLabel("管理令牌").fill(secret);
      await button("连接").click();
      await page.getByRole("link",{name:"场景演示"}).click();
      await page.locator(".steps").waitFor();
    }
    // Windows may start forwarding the WSL loopback port after the launcher is ready.
    for (let attempt=0;;attempt++) {
      try { await page.goto(address); break; }
      catch (e) {
        if (attempt===15 || !e.message.includes("ERR_CONNECTION_REFUSED")) throw e;
        await wait(400);
      }
    }
    await login(reader);
    await page.getByText(/只读角色可查看证据/).waitFor();
    assert(await button("运行诊断").isDisabled());
    capture.readerDisabled = true;
    await button("退出").click();
    await login(admin);
    const state = await get("state");
    assert.equal(state.faults_stopped,false);
    assert.equal(state.config_version,"normal");
    capture.epoch=state.control_epoch;
    await page.locator(".actual").getByText("实际结果 · 尚未执行").waitFor();
    await snapshot("start",1366,768);
    const buttons=["运行诊断","探测稳定版本","切换定义并探测","批准待审指纹并复测","发布故障并探测","停止故障注入"];
    for (let step=0;step<6;step++) {
      if (step) await page.getByRole("button",{name:/下一步/}).click();
      const action=button(buttons[step]);
      if (step===3) {
        const diff = page.locator(".diff");
        assert.match(await diff.innerText(),/32 个字符.*8 个字符/s);
        await diff.locator("summary").click();
        const pair=JSON.parse(await diff.locator("pre").innerText());
        assert.deepEqual(pair["原定义"],capture.steps[1].definition);
        assert.deepEqual(pair["变更定义"],capture.steps[2].definition);
        await diff.locator("summary").click();
        await Promise.all(tasks);
        await page.waitForFunction(()=>!document.querySelector(".step-actions button")?.disabled);
        assert(!capture.controls.some(c=>c.uri==="/approve"));
        await snapshot("approval",1366,768);
        await snapshot("narrow",420,820);
        await page.setViewportSize({width:1366,height:768});
      }
      console.log("round",number,"click",step);
      await action.click();
      await page.locator(".steps li").nth(step).getByText(/已验证/).waitFor();
      const proof = page.locator(".proof");
      await proof.locator("summary").filter({hasText:"控制回执与审计"}).click();
      await proof.getByText(/已由本页确认应用/).first().waitFor();
      await proof.getByText(/experiment_run/).waitFor();
      const id=Number((await proof.locator(".proof-title").innerText()).match(/#(\d+)/)[1]);
      const job=await get("experiments/jobs/"+id);
      assert.equal(job.state,"SUCCEEDED");
      const data=await get("experiments/jobs/"+id+"/results");
      assert.equal(data.job_id,id);
      const trace=JSON.parse(data.files["trace.json"]);
      const traceId=trace.nodes[0].id[0];
      assert(trace.edges.some(e=>e.relation==="parent"));
      assert((await proof.innerText()).includes(traceId));
      const audit = await get("audit");
      assert(audit.some(a=>a.ticket===id && a.operation==="experiment_run" && a.outcome==="published"));
      if (step===0) {
        const flow=JSON.parse(data.files["workflow.json"]);
        assert.equal(flow.outcome,"complete");
        assert.equal(flow.tcp_status,"connected");
        for(const k of ["logs","metrics","active"]) assert.equal(flow.steps[k].attempts.at(-1).status,200);
        capture.steps.push({id,traceId,spans:trace.nodes.length,flow});
        await proof.locator("summary").filter({hasText:"查看调用链与跨度"}).click();
        await page.locator(".proof canvas").waitFor();
        await proof.locator(".trace-graph").scrollIntoViewIfNeeded();
        await snapshot("trace",1920,1080);
        await page.setViewportSize({width:1366,height:768});
      } else {
        const report=JSON.parse(data.files["report.json"]);
        assert.equal(report.status,[0,200,403,200,503,200][step]);
        assert.equal(report.request_id,"course-fault");
        assert.equal(report.control_epoch,state.control_epoch);
        assert.equal(report.trace_id,traceId);
        if(step===2) {
          assert.equal(report.reply.error.data.reason,"definition_quarantined");
          assert.notEqual(report.pending,report.approved);
          assert.equal(capture.steps[1].approved,report.approved);
        } else if(step===4) {
          assert(report.spans.some(s=>s.attributes["fault.rule_id"]==="course-fault" && s.attributes["fault.outcome"]==="applied"));
        } else {
          assert.equal(report.reply.result.structuredContent.variant,step===1?"stable":"schema");
          if(step>=3) assert.equal(report.approved,capture.steps[2].pending);
        }
        if(step>=3) {
          const operation=["approve","reload","stop_faults"][step-3];
          await proof.getByText(new RegExp(" · "+operation+" · ")).waitFor();
        }
        capture.steps.push({id,traceId,...report});
        await page.evaluate(()=>window.scrollTo(0,0));
        if(step===2 || step===4 || step===5) await snapshot(["","","quarantine","","fault","restored"][step],1366,768);
      }
    }
    assert.equal(new Set(capture.steps.map(s=>s.traceId)).size,6);
    assert.equal((await get("state")).faults_stopped,true);
    await page.getByRole("link",{name:"运行概览"}).click();
    await page.getByRole("heading",{name:"平均请求耗时"}).waitFor();
    await page.getByRole("link",{name:"工具指纹"}).click();
    await page.locator("#pins").getByText("catalog__inspect").waitFor();
    await page.getByRole("link",{name:"运行实验"}).click();
    await button("查看最近历史").click();
    await button("退出").click();
    await login(reader);
    await page.getByText("只读",{exact:true}).waitFor();
    await page.locator(".steps-title span").getByText("6 / 6").waitFor();
    assert.equal(await page.getByRole("button",{name:/批准待审指纹并复测|切换定义并探测|运行诊断|发布故障并探测|停止故障注入/}).count(),0);
    const denied=await context.request.post(address+"experiments/run",{headers:{Authorization:"Bearer "+reader},
      data:{experiment_id:"course",step:2}});
    capture.readerPost=denied.status();
    assert.equal(capture.readerPost,403);
    await snapshot("reader",1366,768);
    offline=true;
    await context.setOffline(true);
    await page.getByRole("alert").filter({hasText:"连接中断"}).waitFor();
    await snapshot("disconnected",1366,768);
    await context.setOffline(false);
    await page.getByText("已连接",{exact:true}).waitFor();
    offline=false;
    capture.reconnected=true;
    await Promise.all(tasks);
    for (const file of ["index.html","assets/main.css","assets/main.js"]) {
      const asset=capture.assets[file==="index.html"?"/":"/"+file];
      assert.equal(asset.status,200);
      assert.equal(asset.sha256,sha(fs.readFileSync(path.join("web-admin/dist",file))));
    }
    assert.equal(capture.controls.length,9);
    assert(capture.controls.every(c=>c.status===202 && c.control_epoch===capture.epoch));
    assert.deepEqual(capture.errors,[]);
    return capture;
  } catch(e) {
    console.error("Last visible status:",await page.locator(".scene").innerText({timeout:1200}).then(s=>s.slice(0,630)).catch(()=>"not loaded"));
    throw e;
  } finally {
    await context.close();
    await demo.stop();
    capture.exited=true;
    write("round-"+number+".json",capture);
  }
}

async function launch() {
  fs.mkdirSync(out);
  const browser=await chromium.launch({executablePath:process.env.CHROME,headless:true});
  try {
    const first=await round(browser,1);
    const second=await round(browser,2);
    assert.notEqual(first.epoch,second.epoch);
    assert.notEqual(first.session,second.session);
    console.log("Verified two isolated rounds, distinct epochs and clean shutdowns.");
  } finally {await browser.close();}
}
launch().catch(err=>{ console.error(err.message); process.exitCode=1; });
