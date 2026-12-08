const {test}=require('node:test');
const assert=require('node:assert/strict');
const {phraseOf,createController}=require('../static/voice-controls.js');
test('exact wake and phrases reject negation, trailing qualifiers and chains',()=>{
  assert.equal(phraseOf('Chakra, START DEMO.'),'start demo');
  assert.equal(phraseOf('Start demo'),null);
  assert.equal(phraseOf('Do not say Chakra, start demo'),null);
  assert.notEqual(phraseOf('Chakra, start demo and confirm action'),'start demo');
  assert.notEqual(phraseOf('Chakra, do not start demo'),'start demo');
});
test('mutable actions require a fresh matching source and room', async()=>{
  let fired=0, stamp=0, scope='one', demo=true;
  const c=createController({commands:[{phrase:'start demo',confirm:true,run:()=>{fired++}}],status:()=>{},context:()=>scope,now:()=>stamp,mayMutate:()=>demo});
  assert.equal(await c.submit('chakra confirm action','browser'),false);
  await c.submit('chakra start demo','browser');assert.equal(fired,0);
  assert.equal(await c.submit('chakra confirm action','manual'),false);assert.equal(fired,0);
  await c.submit('chakra start demo','browser');scope='two';
  assert.equal(await c.submit('chakra confirm action','browser'),false);
  await c.submit('chakra start demo','browser');stamp=13000;
  assert.equal(await c.submit('chakra confirm action','browser'),false);
  await c.submit('chakra start demo','browser');
  await c.submit('chakra cancel action','browser');
  assert.equal(await c.submit('chakra confirm action','browser'),false);
  await c.submit('chakra start demo','browser');
  assert.equal(await c.submit('chakra confirm action','browser'),true);assert.equal(fired,1);
  demo=false;
  assert.equal(await c.submit('chakra start demo','browser'),false);
  assert.equal(fired,1);
});
test('note body is staged as text, not recursive command evaluation', async()=>{
  let note='', hits=0;
  const c=createController({commands:[{phrase:'confirm signoff',run:()=>hits++}],status:()=>{},onNote:(s)=>{note=s}});
  await c.submit('Chakra, note chakra confirm signoff','browser');
  assert.equal(note,'chakra confirm signoff');assert.equal(hits,0);
});
