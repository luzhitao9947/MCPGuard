import test from "node:test";
import assert from "node:assert/strict";
import { cursor, decision, definitionPair, emptyFeed, tone, updateFeed, verdict } from "./src/liveData.ts";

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
