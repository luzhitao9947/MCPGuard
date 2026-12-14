// CLI-driven, headless real browser. No MCP calls, experiment jobs, or synthetic responses.
const {chromium}=require("playwright-core");
const {execFileSync}=require("node:child_process");
const {mkdirSync, writeFileSync}=require("node:fs");
const {join}=require("node:path");
const assert=require("node:assert/strict");

const [out,mode="read",count="1"]=process.argv.slice(2);
const admin=mode==="approve";
const url="http://127.0.0.1:18788/";
const snapshot={mode, writes:[],errors:[],reconnectErrors:[],screenshots:[]};
function credential() {
  const file=".local/state/mcpguard-live/"+(admin?"admin":"reader")+".token";
  const value=process.platform==="win32" ? execFileSync("wsl.exe",["-d","Ubuntu-24.04","--cd","~","--exec","cat",file],
    {windowsHide:true,stdio:["ignore","pipe","ignore"]}) : require("node:fs").readFileSync(join(require("node:os").homedir(),file));
  const s=value.toString().trim();
  if(!/^[0-9a-f]{64}$/.test(s)) throw Error("No local management credential");
  return s;
}

(async()=>{
  mkdirSync(out);
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROME});
  const page=await browser.newPage({viewport:{width:1366,height:768},reducedMotion:"reduce",locale:"zh-CN"});
  let offline=false, shutdownExpected=false;
  const id=t=>page.getByTestId("live-"+t);
  const auth=credential();
  const rows=page.locator('[data-testid="live-row"][data-method="tools/call"]');
  const call=async path=>{
    const response=await page.request.get(url+path,{headers:{Authorization:"Bearer "+auth}});
    assert.equal(response.status(),200);
    return response.json();
  };
  async function snap(name) {
    const dimensions=await page.evaluate(()=>[innerWidth,innerHeight,document.documentElement.scrollWidth]);
    assert(dimensions[2]<=dimensions[0],JSON.stringify(dimensions));
    assert.equal(await page.locator('input[type=password]').count(),0);
    assert(!(await page.locator("body").innerText()).includes(auth));
    snapshot.screenshots.push({name,dimensions});
    await page.screenshot({path:join(out,name+".png")});
  }
  try {
    snapshot.browser=browser.version();
    page.on("console",m=>{
      if(m.type()!=="error") return;
      const expected=offline && m.text().includes("net::ERR_INTERNET_DISCONNECTED") ||
        shutdownExpected && /net::ERR_CONNECTION_(REFUSED|RESET|CLOSED)/.test(m.text());
      (expected?snapshot.reconnectErrors:snapshot.errors).push(m.text().slice(0,160));
    });
    page.on("pageerror",err=>snapshot.errors.push(err.message.slice(0,160)));
    page.on("request",r=>{if(r.method()!=="GET") snapshot.writes.push(new URL(r.url()).pathname)});
    await page.addInitScript(()=>{
      window.observed={};
      const onChange=()=>{
        for(const row of document.querySelectorAll('[data-testid="live-row"]')) {
          const d=row.dataset;
          if(!window.observed[d.trace] && row.getBoundingClientRect().height>0) {
            window.observed[d.trace]={seq:Number(d.seq),tool:d.tool,method:d.method,status:d.status,
              received:Date.now(),ended:Number(d.endedMs),deltaMs:Date.now()-Number(d.endedMs)};
          }
        }
      };
      new MutationObserver(onChange).observe(document,{childList:true,subtree:true});
    });
    await page.goto(url);
    await page.getByLabel("管理令牌").fill(auth);
    await page.getByRole("button",{name:"连接",exact:true}).click();
    await page.getByTestId("live").waitFor();
    snapshot.epoch=await id("epoch").getAttribute("data-epoch");
    snapshot.before=await call("calls");
    assert.equal(snapshot.before.epoch,snapshot.epoch);
    if(mode==="watch"||mode==="restart") {
      if(mode==="watch") {
        await id("empty").waitFor();
        await snap("waiting");
      } else {
        await rows.first().waitFor();
      }
      shutdownExpected=mode==="restart";
      writeFileSync(join(out,"ready"),snapshot.epoch);
      if(mode==="watch"){
        const expected=Number(count);
        await rows.nth(expected-1).waitFor({timeout:420000});
        await rows.first().click();
        assert.match(await id("follow").innerText(),/恢复跟随/);
        await id("follow").click();
        assert.match(await id("follow").innerText(),/暂停跟随/);
      } else {
        await page.getByLabel("管理令牌").waitFor({timeout:180000});
        assert.equal(await rows.count(),0);
        snapshot.relogin=true;
        shutdownExpected=false;
        await page.getByLabel("管理令牌").fill(auth);
        await page.getByRole("button",{name:"连接",exact:true}).click();
        await id("empty").waitFor();
        snapshot.newEpoch=await id("epoch").getAttribute("data-epoch");
        assert.notEqual(snapshot.epoch,snapshot.newEpoch);
        assert.equal(await rows.count(),0);
        await snap("new-instance");
      }
    } else if(mode==="approve" || mode==="pending"){
      await id("pending").first().waitFor();
      const panel=id("pending").filter({hasText:"diagnostics__probe"});
      await panel.locator("summary").click();
      const text=await panel.innerText();
      assert(text.includes("48") && text.includes("16"));
      await panel.locator("summary").click();
      await snap(mode);
      if(admin){
        await id("approve").click();
        await id("confirm").filter({hasText:"网关已应用操作"}).waitFor();
        snapshot.approval=await id("confirm").innerText();
        await id("pending").first().waitFor({state:"hidden"});
      }else{
        assert.equal(await id("approve").count(),0);
      }
    } else {
      await rows.first().waitFor();
      await page.reload();
      await page.getByLabel("管理令牌").fill(auth);
      await page.getByRole("button",{name:"连接",exact:true}).click();
      await rows.first().waitFor();
      assert.equal(await id("epoch").getAttribute("data-epoch"),snapshot.epoch);
      offline=true;
      await page.context().setOffline(true);
      await page.getByRole("alert").filter({hasText:"连接中断"}).waitFor();
      await page.context().setOffline(false);
      await page.getByText("已连接",{exact:true}).waitFor();
      offline=false;
      snapshot.reconnected=true;
    }
    if(!snapshot.relogin){
      snapshot.after=await call("calls");
      assert.equal(snapshot.after.epoch,snapshot.epoch);
      await snap("monitor");
      if(mode==="watch" || mode==="read"){
        for(const tool of ["metrics__sample","diagnostics__probe"]){
          const row=rows.and(page.locator('[data-tool="'+tool+'"]')).first();
          if(await row.count()){
            await row.click();
            const trace=await row.getAttribute("data-trace");
            assert((await id("detail").innerText()).includes(trace));
            await snap(tool);
          }
        }
        await page.setViewportSize({width:450,height:860});
        await snap("narrow");
      }
      snapshot.visible=await page.evaluate(()=>window.observed);
    }
    assert.deepEqual(snapshot.writes,admin?["/approve"]:[]);
    assert.deepEqual(snapshot.errors,[]);
    console.log(mode, snapshot.epoch, "verified");
    snapshot.verified=true;
  } finally {
    writeFileSync(join(out,"result.json"),JSON.stringify(snapshot,null,2)+"\n");
    await browser.close();
  }
})().catch(error=>{console.error(error.message.slice(0,430));process.exitCode=1});
