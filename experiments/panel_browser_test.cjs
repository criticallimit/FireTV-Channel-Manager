const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
(async()=>{
 const browser=await chromium.launch({headless:true});
 try {
  const page=await browser.newPage({viewport:{width:390,height:844}});
  await page.setContent("<html><body></body></html>");
  await page.addScriptTag({path:path.resolve("custom_components/firetv_channel_manager/frontend/panel.js")});
  await page.evaluate(()=>{
   window.calls=[];
   window.storage={mounted_public:[],disks:"disk:7,8",virtual_enabled:"true",private_uuids:["c9a252c2-385b-49cb-a609-07a96576ef4c"],virtual_disk_identity:null,virtual_mount_identity:true,primary_storage_uuid:"null",primary_on_private:false,packages_on_private:[],mount_details:"fixture",volumes:"private:7,10 mounted c9a252c2-385b-49cb-a609-07a96576ef4c"};
   const el=document.createElement("firetv-manager-panel");
   document.body.append(el);
   let seq=0, state={sequence:0,status:"idle",message:"Bereit",history:[]};
   el.hass={connection:{subscribeEvents:async(cb)=>{window.emit=cb;return ()=>{};}},callWS:async(req)=>{
    if(req.type==="config_entries/get")return [{entry_id:"tv1",domain:"firetv_channel_manager",state:"loaded",title:"Test TV"}];
    window.calls.push(req);
    if(req.service==="operation_status")return {response:state};
    if(req.service==="usb_status")return {response:window.storage};
    if(req.service==="usb_create"){window.storage={mounted_public:["AB70-1511"]};return {response:{status:"converted"}};}
    if(req.service==="synchronize"){
     state={sequence:++seq,status:"completed",message:"Synchronisiert",history:[{message:"Synchronisiert"}]};
     window.emit({data:{entry_id:"tv1",...state}});return {};
    }
    if(req.service==="usb_cleanup")return {response:{candidates:[]}};
    return {response:{}};
   }};
  });
  const panel=page.locator("firetv-manager-panel");
  await panel.locator("#device").locator("option").waitFor({state:"attached"});
  assert.equal(await panel.locator("#device").inputValue(),"tv1");
  await panel.getByRole("button",{name:"TV Guide synchronisieren",exact:true}).click();
  await panel.getByText("USB-Umwandlung erforderlich",{exact:true}).waitFor();
  assert.equal(await page.evaluate(()=>calls.filter(x=>x.service==="usb_create").length),0);
  await panel.getByRole("button",{name:"Schließen",exact:true}).click();
  assert.equal(await page.evaluate(()=>calls.filter(x=>x.service==="usb_create").length),0);
  await panel.getByRole("button",{name:"TV Guide synchronisieren",exact:true}).click();
  await panel.getByRole("button",{name:"Datenverlust bestätigen und synchronisieren"}).click();
  await panel.locator("#status").getByText("Synchronisiert",{exact:true}).waitFor();
  const calls=await page.evaluate(()=>window.calls);
  const conversion=calls.filter(x=>x.service==="usb_create");
  assert.equal(conversion.length,1);
  assert.equal(conversion[0].service_data.accept_data_loss,true);
  assert.equal(conversion[0].service_data.entry_id,"tv1");
  assert.equal(calls.filter(x=>x.service==="synchronize").length,1);
  await panel.getByRole("button",{name:"Schließen",exact:true}).click();
  await panel.getByRole("button",{name:"TV Guide synchronisieren",exact:true}).click();
  await panel.locator("#status").getByText("Synchronisiert",{exact:true}).waitFor();
  assert.equal(await page.evaluate(()=>calls.filter(x=>x.service==="usb_create").length),1);
  console.log("Browser dialog tests passed");
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
