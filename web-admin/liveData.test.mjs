import test from "node:test";
import assert from "node:assert/strict";
import { approvalEvidence, cursor, decision, definitionPair, emptyFeed, matchesFilter, readPins, tone, updateFeed, verdict } from "./src/liveData.ts";

test("filters keep hidden catalog decisions, tool failures and TCP timeouts visible",()=>{
  const list = {method:"tools/list",outcome:"success",decision:"DENY",http_status:200};
  const ok = {method:"tools/call",outcome:"success",decision:"ALLOW"};
  const rows = [list,ok,{...ok,summary:{tcp_status:"timeout"}},{...ok,outcome:"tool_error"},
    {method:null,outcome:"auth_error"},{method:"server/discover",outcome:"success"}];
  const index = name => rows.flatMap((r,i)=>matchesFilter(r,name)?[i]:[]);
  assert.deepEqual(index("全部"),[0,1,2,3,4,5]);
  assert.deepEqual(index("工具调用"),[1,2,3]);
  assert.deepEqual(index("工具目录"),[0]);
  assert.deepEqual(index("关键事件"),[0,2,3,4]);
});

const epoch = "a".repeat(32);
const other = "b".repeat(32);
const page = (after, latest, id=epoch) => {
  const oldest = latest ? Math.max(1,latest-127) : 0;
  const lost = Math.max(0,oldest-after-1);
  const next = Math.min(latest,after+lost+16);
  const calls = Array.from({length:next-after-lost},(_,i)=>({seq:after+lost+i+1,upstreams:[]}));
  return {epoch:id,oldest,latest,lost,next,more:next<latest,capacity:128,dropped:0,reset:false,calls};
};
const append = (feed,latest) => updateFeed(feed,page(feed.next,latest,feed.epoch),cursor(feed));

test("reopen without a cursor and read all retained pages, then advance within capacity",()=>{
  let feed=emptyFeed(epoch);
  assert.equal(cursor(feed),"/calls?epoch="+epoch+"&after=0");
  feed=append(feed,0);
  assert.equal(feed.calls.length,0);
  for(let i=0;i<8;i++) feed=append(feed,140);
  assert.equal(feed.next,140);
  assert.equal(feed.lost,12);
  assert.deepEqual(feed.calls.map(c=>c.seq),Array.from({length:128},(_,i)=>13+i));
  feed=append(feed,142);
  assert.equal(feed.calls.length,128);
  assert.equal(feed.calls[0].seq,15);
  assert.equal(feed.lost,12);
});

test("reconnected consumer detects overwritten entries without inventing missing identities",()=>{
  let feed=append(emptyFeed(epoch),3);
  feed=append(feed,205);
  assert.equal(feed.lost,74);
  assert.equal(feed.calls[0].seq,78);
  assert.equal(feed.next,93);
  feed=updateFeed(feed,{...page(93,205),dropped:4},cursor(feed));
  assert.equal(feed.dropped,4);
  assert.equal(feed.lost,74);
});

test("late poll and reset cannot overwrite or join a newer gateway epoch",()=>{
  const zero=emptyFeed(epoch), first=append(zero,1);
  assert.equal(updateFeed(first,page(0,2),cursor(zero)),first);
  assert.equal(updateFeed(first,page(1,3,other),cursor(first)),first);
  assert.equal(updateFeed(first,{...page(1,3),reset:true},cursor(first)),first);
  const fresh=emptyFeed(other);
  assert.equal(updateFeed(fresh,page(0,2),cursor(zero)),fresh);
  assert.deepEqual(append(fresh,1).calls.map(c=>c.seq),[1]);
});

test("reject out-of-order pages, missing records, bad cursors and implausible drop counts",()=>{
  const feed=append(emptyFeed(epoch),3);
  for(const override of [{latest:2},{lost:1},{next:1},{dropped:-1},{capacity:129},{more:true},
    {calls:[]},{calls:[{seq:5,upstreams:[]},{seq:4,upstreams:[]}]}]) {
    assert.throws(()=>updateFeed(feed,{...page(3,5),...override},cursor(feed)));
  }
});

test("distinguish a filtered catalog from denial, HTTP errors, authentication and tool errors",()=>{
  const filtered={outcome:"success",method:"tools/list",decision:"DENY",http_status:200};
  assert.equal(verdict(filtered),"目录已过滤");
  assert.equal(decision(filtered),"目录包含拒绝项");
  assert.equal(tone(filtered),"warning");
  assert.equal(verdict({outcome:"auth_error",decision:"DENY"}),"认证失败");
  assert.equal(verdict({outcome:"http_error",http_status:403}),"HTTP 错误");
  assert.equal(verdict({outcome:"tool_error",http_status:200}),"工具报错");
  assert.equal(verdict({outcome:"denied"}),"策略拒绝");
  assert.equal(verdict({outcome:"other"}),"未确认");
  assert.equal(verdict({outcome:"success",summary:{tcp_status:"timeout"}}),"TCP 超时");
});

test("definition diff is shown only when approved and pending digests both match snapshots",()=>{
  const pin={tool:"diagnostics__probe",approved:"a".repeat(64),pending:"b".repeat(64),changed_sections:["inputSchema"]};
  const def=maxLength=>({inputSchema:{properties:{node:{maxLength}}}});
  const evidence={[pin.tool]:{baseline:{definition:def(48),digest:pin.approved},current:def(16),current_digest:pin.pending}};
  assert.deepEqual(definitionPair(pin,evidence).limits,[48,16]);
  for(const change of [{approved:null},{approved:pin.pending},{pending:null},{tool:"unrelated"},{pending:pin.approved}])
    assert.equal(definitionPair({...pin,...change},evidence),null);
  assert.equal(definitionPair({...pin,changed_sections:null},evidence).limits,null);
  assert.equal(definitionPair(pin,undefined),null);
});

test("the empty 202 pin cache cannot be presented as the empty 200 inventory",async()=>{
  assert.deepEqual(await readPins(Response.json([], {status:202})),{kind:"loading"});
  assert.deepEqual(await readPins(Response.json([], {status:200})),{kind:"ready", rows:[]});
  assert.deepEqual(await readPins(Response.json([], {status:503})),{kind:"unavailable"});
  assert.deepEqual(await readPins(new Response("bad JSON")),{kind:"unavailable"});
});

const pending = {tool:"diagnostics__probe",approved:"a".repeat(64),pending:"b".repeat(64),
  changed_sections:["description","inputSchema"]};
const definition = maxLength => ({name:"probe",description:"Registered node length limit "+maxLength,
  inputSchema:{type:"object",properties:{node:{type:"string",maxLength}}}});
const previous = {digest:pending.approved,definition:definition(48)};
const revision = {baseline:previous,current:definition(16),current_digest:pending.pending};
const review = (pin, snapshot)=>approvalEvidence(pin,{[pending.tool]:snapshot});

test("pin reads reject duplicate tools, omitted approval state and malformed digests",async()=>{
  assert.deepEqual(await readPins(Response.json([pending])),{kind:"ready",rows:[pending]});
  for(const invalid of [[pending,pending],[{...pending,approved:undefined}],[{...pending,approved:""}],
    [{...pending,changed_sections:"description"}],[{...pending,pending:"0"}],null,{}]) {
    assert.equal((await readPins(Response.json(invalid))).kind,"unavailable");
  }
});

test("live approval needs both real definitions and cannot reuse old or mismatched material",()=>{
  assert.deepEqual(review(pending,revision),{before:previous.definition,after:revision.current,limits:[48,16]});
  for(const incomplete of [{baseline:null},{baseline:{digest:pending.approved}},
      {baseline:{...previous,digest:pending.pending}},{current_digest:pending.approved},
      {current:undefined},{current:{}},{current:{...revision.current,name:"other"}},
      {current:{...revision.current,inputSchema:{type:"object"}}}]) {
    assert.equal(review(pending,{...revision,...incomplete}),null);
  }
  assert.equal(review({...pending,pending:"c".repeat(64)},revision),null);
  assert.equal(review({...pending,pending:null},revision),null);
  assert.equal(review({...pending,tool:"other__probe"},revision),null);
  assert.equal(approvalEvidence(pending,null),null);
});

test("first registration requires explicit absence of an approval and a matching current snapshot",()=>{
  const pin={...pending,approved:null};
  const first={...revision,baseline:null};
  assert.deepEqual(review(pin,first),{before:null,after:revision.current,limits:null});
  assert.equal(review(pin,revision),null);
  assert.equal(review({...pin,approved:undefined},first),null);
  assert.equal(review(pin,{...first,current_digest:pending.approved}),null);
  assert.equal(review(pin,{...first,current:null}),null);
});
