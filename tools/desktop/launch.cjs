// Windows entry point for this machine's pre-enrolled WSL2 live environment.
const {spawn,execFileSync} = require("node:child_process");
const {readFileSync,existsSync} = require("node:fs");
const {resolve,join} = require("node:path");
const {setTimeout:delay} = require("node:timers/promises");
const root = resolve(__dirname, "../..");
const linuxRoot = root.replace(/^([a-z]):/i,(_,letter)=>"/mnt/"+letter.toLowerCase()).replaceAll("\\","/");
const wsl = join(process.env.SystemRoot, "System32", "wsl.exe");
const powershell=join(process.env.SystemRoot,"System32/WindowsPowerShell/v1.0/powershell.exe");
const base = ["-d","Ubuntu-24.04","--cd",linuxRoot,"--exec"];
const hidden = {windowsHide:true,stdio:["ignore","pipe","pipe"],encoding:"utf8",timeout:45000};
function linux(args) {
  return execFileSync(wsl,[...base,...args],hidden).trim();
}
function settings() {
  const home=linux(["printenv","HOME"]);
  if (!home.startsWith("/") || /[\r\n]/.test(home)) throw Error("home");
  return {binary:home+"/.cache/mcpguard/zcode-20261214-build/mcpguard",
    dir:home+"/.local/state/mcpguard-live",extra:[]};
}
function inspect(cfg,action="status") {
  return JSON.parse(linux(["python3","-B","-m","tools.live_session",action,"--state-dir",cfg.dir,...cfg.extra]));
}
function need(state,expected) {
  if (state.status!==expected) throw Error("conflict");
  return state;
}
async function ensure(cfg,action) {
  const revision=action==="changed"?2:action==="restore"?1:null;
  let state=inspect(cfg);
  if (action==="stop") return need(inspect(cfg,"stop"),"stopped");
  if (state.status==="conflict") throw Error("conflict");
  if (revision && state.status==="ready" && revision!==state.revision) {
    state=need(inspect(cfg,"stop"),"stopped");
  }
  if (state.status==="stopped") {
    linux(["test","-x",cfg.binary]);
    // Keep the WSL foreground command alive independently of the console window.
    const child=spawn(wsl,[...base,"python3","-B","-m","tools.live","--gateway",cfg.binary,
      "--state-dir",cfg.dir,"--revision",String(revision||1),...cfg.extra],
      {windowsHide:true,detached:true,stdio:"ignore"});
    await new Promise((ok,fail)=>{child.once("spawn",ok);child.once("error",fail)});
    child.unref();
  }
  const until=Date.now()+35000;
  while(state.status!=="ready" && Date.now()<until) {
    await delay(550);
    state=inspect(cfg);
    if(state.status==="conflict")throw Error("conflict");
  }
  if(revision && state.revision!==revision)throw Error("revision");
  return need(state,"ready");
}

function installedChrome() {
  const paths=[process.env.ProgramFiles,process.env["ProgramFiles(x86)"],process.env.LOCALAPPDATA].filter(Boolean);
  for (const p of paths) for(const app of ["Google/Chrome/Application/chrome.exe","Microsoft/Edge/Application/msedge.exe"]) {
    if(existsSync(join(p,app)))return join(p,app);
  }
  throw Error("browser");
}
function verifyRelay(port) {
  if(!Number.isInteger(port) || port<1 || port>65535)throw Error("relay");
  const check=[
    "$ErrorActionPreference='Stop'",
    "$listeners=@(Get-NetTCPConnection -State Listen -LocalPort "+port+" | Where-Object { $_.LocalAddress -in '127.0.0.1','0.0.0.0','::' })",
    "if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1') { exit 1 }",
    "$process=Get-Process -Id $listeners[0].OwningProcess",
    "if ($process.Path -ne (Join-Path $env:ProgramFiles 'WSL/wslrelay.exe')) { exit 1 }"
  ].join("; ");
  try{execFileSync(powershell,["-NoProfile","-NonInteractive","-Command",check],hidden)}
  catch{throw Error("relay")}
}
async function openConsole(cfg,state,role,headless=false) {
  if(!["reader","admin"].includes(role))throw Error("role");
  // Use a temporary browser profile and a private pipe. Do not log Playwright calls.
  delete process.env.DEBUG; delete process.env.PWDEBUG;
  const {chromium}=require("playwright-core");
  const origin="http://127.0.0.1:"+state.ports.admin;
  const assets=new Map(["/","/assets/main.js","/assets/main.css"].map(p=>[p,readFileSync(join(root,"web-admin/dist",p==="/"?"index.html":p))]));
  const browser=await chromium.launch({headless,chromiumSandbox:true,executablePath:installedChrome(),args:["--start-maximized","--no-proxy-server"]});
  try {
    const context=await browser.newContext({viewport:null,locale:"zh-CN",serviceWorkers:"block",acceptDownloads:false});
    const page=await context.newPage();
    const seen=new Set();
    let invalid=false;
    // Never submit a local credential to an unverified login page or a redirect.
    await context.route("**/*",async route=>{
      const url=new URL(route.request().url());
      if (url.origin!==origin) return route.abort();
      const expected=assets.get(url.pathname);
      if(!expected)return route.continue();
      try {
        const direct=await route.fetch({maxRedirects:0,timeout:6000});
        if(direct.status()!==200 || !(await direct.body()).equals(expected)){
          invalid=true;return route.abort();
        }
        seen.add(url.pathname);
        await route.fulfill({response:direct});
      } catch { await route.abort().catch(()=>{}); }
    });
    const login=page.getByLabel("管理令牌",{exact:true});
    for(let i=0;i<12;i++){
      try{
        await page.goto(origin+"/",{timeout:7000});
        await login.waitFor({timeout:3000});
        break;
      }catch{
        if(invalid)throw Error("assets");
        if(i===11)throw Error("connection");
        await delay(450);
      }
    }
    if(invalid || seen.size!==assets.size || page.url()!==origin+"/") throw Error("assets");
    verifyRelay(state.ports.admin);
    const latest=need(inspect(cfg),"ready");
    if(latest.epoch!==state.epoch || latest.instance!==state.instance) throw Error("changed");
    const secret=linux(["python3","-B","-c",
      "from tools.live_session import private_file; import sys; sys.stdout.buffer.write(private_file(sys.argv[1],65))",
      cfg.dir+"/"+role+".token"]);
    if(!/^[0-9a-f]{64}$/.test(secret))throw Error("credential");
    await login.fill(secret,{timeout:4000});
    await page.getByRole("button",{name:"连接",exact:true}).click({timeout:4000});
    const epoch=page.getByTestId("live-epoch");
    await epoch.waitFor({timeout:12000});
    if(await epoch.getAttribute("data-epoch")!==state.epoch ||
       await page.locator("header .role").innerText()!==(role==="reader"?"只读":"管理员"))throw Error("role");
    page.once("close",()=>browser.close().catch(()=>{}));
    return {browser,page};
  } catch(err) {
    await browser.close().catch(()=>{});
    throw err;
  }
}

function notice(text,error=false) {
  // Fixed messages only. No credentials, browser logs or process arguments in dialogs.
  const command="(New-Object -ComObject WScript.Shell).Popup('"+text+"',0,'MCPGuard',"+(error?16:64)+") | Out-Null";
  execFileSync(powershell,
    ["-NoProfile","-NonInteractive","-EncodedCommand",Buffer.from(command,"utf16le").toString("base64")],
    {windowsHide:true,stdio:"ignore"});
}

async function main(action) {
  if(!["open","admin","stop","changed","restore","check"].includes(action))throw Error("action");
  const cfg=settings();
  const state=await ensure(cfg,action);
  if(action==="stop")return notice("网关及两个工具服务已停止。再次双击启动即可。");
  if(action==="check"){
    const {browser}=await openConsole(cfg,state,"reader",true);
    await browser.close();
    console.log("Verified WSL2 gateway, Windows relay, local assets and read-only console login.");
    return;
  }
  await openConsole(cfg,state,action==="open"?"reader":"admin");
}
module.exports={settings,inspect,ensure,openConsole,linux};
if(require.main===module)main(process.argv[2]||"open").catch(err=>{
  const messages={
    conflict:"服务未就绪或端口被占用，无法确认归属。没有停止其他程序。请检查 WSL 中的 18787 至 18790 端口。",
    assets:"控制台文件与本机工程不一致，已取消自动登录。请核对当前运行的服务和网页构建。",
    relay:"无法确认 Windows 管理端口属于本机 WSL，已取消自动登录。请检查端口转发。",
    changed:"网关在连接过程中重启。请重新双击启动。",
    browser:"未找到 Chrome 或 Edge。",
    revision:"工具配置没有切换成功，请检查网关是否正在启动。"
  };
  const msg=messages[err.message]||"未能打开控制台。请确认 Ubuntu-24.04 可以启动、网关文件和本机登录配置完整。";
  if(process.argv[2]==="check")console.error(msg);else notice(msg,true);
  process.exitCode=1;
});
