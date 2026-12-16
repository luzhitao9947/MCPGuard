// Windows + WSL2. Only uses temporary state and dynamically allocated ports.
const assert=require("node:assert/strict");
const {settings,inspect,ensure,openConsole,linux}=require("../../tools/desktop/launch.cjs");

async function main(){
  const cfg=settings();
  const makeFixture=[
    "import socket,tempfile,json",
    "ss=[socket.socket() for i in range(4)]",
    "for s in ss:s.bind(('127.0.0.1',0))",
    "print(json.dumps([tempfile.mkdtemp(prefix='mcpguard-bat-'),*[s.getsockname()[1] for s in ss]]))"
  ].join("\n");
  const [dir,...ports]=JSON.parse(linux(["python3","-B","-c",makeFixture]));
  assert(/^\/tmp\/mcpguard-bat-[a-z0-9_]{8}$/.test(dir));
  assert(ports.every(p=>p>18790));
  cfg.dir=dir;
  cfg.extra=["--port","--admin-port","--metrics-port","--probe-port"].flatMap((name,i)=>[name,String(ports[i])]);
  async function checkConsole(state,role) {
    const {page,browser}=await openConsole(cfg,state,role,true);
    try {
      assert.equal(await page.locator("header .role").innerText(),role==="admin"?"管理员":"只读");
      assert.equal(page.url(),"http://127.0.0.1:"+ports[1]+"/");
      assert.equal(await page.locator("input[type=password]").count(),0);
      const storage=await page.context().storageState();
      assert.deepEqual(storage,{cookies:[],origins:[]});
      await page.getByRole("button",{name:"退出",exact:true}).click();
      await page.getByLabel("管理令牌").waitFor({timeout:6000});
      assert.equal(await page.getByLabel("管理令牌").inputValue(),"");
    }finally{await browser.close()}
    assert.equal(inspect(cfg).epoch,state.epoch);
  }
  try{
    assert.equal(inspect(cfg).status,"stopped");
    const initial=await ensure(cfg,"open");
    assert.equal(initial.revision,1);
    await checkConsole(initial,"reader");
    assert.equal((await ensure(cfg,"open")).epoch,initial.epoch);
    const admin=await ensure(cfg,"admin");
    assert.equal(admin.epoch,initial.epoch);
    await checkConsole(admin,"admin");
    const changed=await ensure(cfg,"changed");
    assert.notEqual(changed.epoch,initial.epoch);
    assert.equal(changed.revision,2);
    assert.equal((await ensure(cfg,"open")).epoch,changed.epoch);
    await checkConsole(changed,"admin");
    const restored=await ensure(cfg,"restore");
    assert.notEqual(restored.epoch,changed.epoch);
    assert.equal(restored.revision,1);
    await checkConsole(restored,"reader");
    assert.equal((await ensure(cfg,"stop")).status,"stopped");
    assert.equal(inspect(cfg).status,"stopped");
    console.log("Verified cold launch, reuse, reader/admin login, empty storage, logout, revision 2, restore and stop.",ports);
  } finally {
    if(inspect(cfg).status==="ready") await ensure(cfg,"stop");
    if(inspect(cfg).status==="stopped"){
      linux(["python3","-B","-c","import shutil,sys; shutil.rmtree(sys.argv[1])",dir]);
    }
  }
}
main().catch(e=>{console.error("Launcher test failed",e.name,e.message.slice(0,90).replace(/[a-f0-9]{24,}/gi,"[redacted]"));process.exitCode=1});
