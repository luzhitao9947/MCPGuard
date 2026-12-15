// Observe only: no MCP submissions or simulated responses. Run before the external client.
const {chromium}=require("playwright-core");
const {execFileSync}=require("node:child_process");
const {mkdirSync,readFileSync,writeFileSync}=require("node:fs");
const {join}=require("node:path");
const {createHash}=require("node:crypto");
const assert=require("node:assert/strict");

const [out, mode="watch", required="2"]=process.argv.slice(2);
const address="http://127.0.0.1:18788/";
const file=".local/state/mcpguard-live/reader.token";
const token=(process.platform==="win32"?execFileSync("wsl.exe",["-d","Ubuntu-24.04","--cd","~","--exec","cat",file],
  {windowsHide:true,stdio:["ignore","pipe","ignore"]}):readFileSync(join(require("node:os").homedir(),file))).toString().trim();
if(!/^[0-9a-f]{64}$/.test(token)) throw Error("Invalid local reader credential");
const stats={mode,errors:[],writes:[],views:[],assets:{}};
const hash=body=>createHash("sha256").update(body).digest("hex");
const save=(name,body)=>writeFileSync(join(out,name),JSON.stringify(body,null,2)+"\n");

(async()=>{
  mkdirSync(out);
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROME});
  stats.browser=browser.version();
  const page=await browser.newPage({viewport:{width:1366,height:768},locale:"zh-CN",reducedMotion:"reduce"});
  const test=id=>page.getByTestId("live-"+id);
  const nav=name=>page.getByRole("link",{name,exact:true}).click();
  const tools=page.locator('[data-testid="live-row"][data-method="tools/call"]');
  const filters=page.getByRole("group",{name:"请求类型"});
  const filter=name=>filters.getByRole("button",{name:new RegExp("^"+name)}).click();
  async function snap(name,width=1366,height=768) {
    await page.setViewportSize({width,height});
    await page.evaluate(()=>document.fonts.ready);
    await page.waitForTimeout(250);
    const scroll=await page.evaluate(()=>document.documentElement.scrollWidth);
    assert(scroll<=width, name+" overflow "+scroll);
    const brand=page.locator(".brand-icon");
    assert.equal(await brand.innerText(),"",name+" text logo");
    const mark=await brand.locator("svg").boundingBox();
    assert(mark && mark.width>=32 && Math.abs(mark.width-mark.height)<1,name+" brand size");
    if(name!=="login"){
      const sun=await page.locator("main .river-scroll > g > circle").boundingBox();
      assert(sun && Math.abs(sun.width-sun.height)<1,name+" stretched sun");
    }
    if (width>=1200 && await test("list").isVisible()) {
      assert(await page.locator(".live-stamp,.live-time").evaluateAll(items=>items.every(el=>{
        const r=document.createRange(); r.selectNodeContents(el.firstChild);
        return r.getClientRects().length===1;
      })),name+" timestamp or duration wrapped");
    }
    assert(!(await page.locator("body").innerText()).includes(token));
    if(await page.locator("input[type=password]").count()) assert.equal(await page.locator("input[type=password]").inputValue(),"");
    stats.views.push({name,width,height,scroll});
    await page.screenshot({path:join(out,name+".png")});
  }
  async function read(path){
    const response=await page.request.get(address+path,{headers:{Authorization:"Bearer "+token}});
    assert.equal(response.status(),200);
    return response.json();
  }
  try{
    const requests=[];
    // Only the layout check swaps the stylesheet. All rows and approvals come from the running gateway.
    if (mode==="styles") {
      stats.localStylesheet=true;
      await page.route(address+"assets/main.css",route=>route.fulfill({
        path:join("web-admin","dist","assets","main.css"),contentType:"text/css"
      }));
    }
    page.on("pageerror",e=>stats.errors.push(e.message));
    page.on("console",msg=>{if(msg.type()==="error") stats.errors.push(msg.text())});
    page.on("request",r=>{if(r.method()!=="GET") stats.writes.push(new URL(r.url()).pathname)});
    page.on("response",r=>{
      const path=new URL(r.url()).pathname;
      if(["/","/assets/main.js","/assets/main.css"].includes(path))
        requests.push(r.body().then(b=>{stats.assets[path]={status:r.status(),sha256:hash(b)}}));
    });
    await page.goto(address);
    await page.getByLabel("管理令牌").waitFor();
    await snap("login");
    await page.getByLabel("管理令牌").fill(token);
    await page.getByRole("button",{name:"连接",exact:true}).click();
    await test("epoch").waitFor();
    await page.getByText("当前无待审指纹",{exact:true}).waitFor();
    stats.epoch=await test("epoch").getAttribute("data-epoch");
    stats.before=await read("calls");
    assert.equal(stats.before.epoch,stats.epoch);
    await page.waitForFunction(()=>document.querySelector(".live-empty,.live-list button"));
    await snap("initial");
    save("ready.json",{epoch:stats.epoch,started:Date.now()});
    if(mode==="watch"){
      await tools.nth(Number(required)-1).waitFor({timeout:720000});
    }
    if(mode!=="preview"){
      const data=await read("calls");
      assert.equal(data.epoch,stats.epoch);
      stats.after=data;
      assert(data.calls.some(c=>c.method==="tools/call"));
      await tools.first().waitFor();
      await snap("all");
      await filter("工具调用");
      assert.equal(await test("row").count(),await tools.count());
      for(const tool of ["diagnostics__probe","metrics__sample"]){
        const b=tools.and(page.locator('[data-tool="'+tool+'"]')).first();
        if(!await b.count()) continue;
        await b.click();
        const trace=await b.getAttribute("data-trace");
        assert((await test("detail").innerText()).includes(trace));
        await snap(tool);
        await test("follow").click();
      }
      await filter("工具目录");
      await test("row").first().waitFor();
      assert((await test("row").evaluateAll(rs=>rs.map(r=>r.dataset.method))).every(m=>m==="tools/list"));
      await filter("关键事件");
      assert(await test("row").count()!==0 || await test("empty").isVisible());
      await filter("全部");
      await snap("full-hd",1920,1080);
      await snap("split",920,860);
      await snap("phone",420,820);
      await page.setViewportSize({width:1366,height:768});
      await nav("运行概览");
      await page.locator(".chart canvas").waitFor();
      await snap("overview");
      await nav("工具指纹");
      await page.locator("#pins").getByText("metrics__sample").waitFor();
      await nav("实时调用");
      await tools.first().waitFor();
      assert.equal(await test("epoch").getAttribute("data-epoch"),stats.epoch);
    }
    await Promise.all(requests);
    for(const [path,asset] of Object.entries(stats.assets)){
      assert.equal(asset.status,200);
      assert.equal(asset.sha256,hash(readFileSync("web-admin/dist"+(path==="/" ? "/index.html" : path))));
    }
    assert.equal(Object.keys(stats.assets).length,3);
    assert.deepEqual(stats.errors,[]);
    assert.deepEqual(stats.writes,[]);
    stats.verified=true;
    console.log("Verified",mode,stats.epoch,stats.views.length,"views");
  } finally {
    save("browser.json",stats);
    await browser.close();
  }
})().catch(e=>{console.error(e.message.slice(0,330));process.exitCode=1});
