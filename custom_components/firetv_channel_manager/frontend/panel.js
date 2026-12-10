const DOMAIN = "firetv_channel_manager";
const EVENT = DOMAIN + "_operation";
const ACTIONS = [
  ["sync", "TV Guide synchronisieren"], ["restore_original", "Originalsenderliste wiederherstellen"],
  ["usb_status", "USB-Speicherstatus"], ["usb_list", "USB-Dateien anzeigen"],
  ["usb_cleanup", "Alte Senderlisten prüfen"], ["inspect_channel_overview", "Senderbestand"],
  ["inspect_playback", "Wiedergabestatus"], ["inspect_traffic", "Verkehrsdiagnose"],
  ["diagnose", "Senderlisten-Diagnose"]
];
class FireTVManagerPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode:"open"});
    this.sequence = -1;
    this.generation = 0;
    this.devices = [];
    this.shadowRoot.innerHTML = `
      <style>
        :host{display:block;color:var(--primary-text-color);font-family:var(--paper-font-body1_-_font-family,Roboto,sans-serif)}
        main{max-width:760px;margin:24px auto;padding:16px}
        ha-card{padding:20px;display:grid;gap:12px}
        button,select{font:inherit;padding:12px;border:1px solid var(--divider-color);border-radius:8px;color:var(--primary-text-color);background:var(--card-background-color);cursor:pointer}
        button:disabled{opacity:.5;cursor:default}
        dialog{color:var(--primary-text-color);background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:16px;width:min(640px,calc(100% - 48px));max-height:80vh;padding:20px}
        dialog::backdrop{background:rgba(0,0,0,.45)}
        pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:45vh;overflow:auto}
        .buttons{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end}
        h1{font-size:24px} h2{font-size:20px;margin-top:0}
        progress{width:100%;accent-color:var(--primary-color)}
      </style>
      <main><ha-card><h1>Smart TV Manager</h1><label>Fernseher <select id="device"></select></label><div id="actions"></div><p id="notice" role="status"></p></ha-card></main>
      <dialog id="dialog"><h2 id="title"></h2><p id="status" role="status"></p><progress id="progress" hidden></progress><pre id="result"></pre><div class="buttons"><button id="confirm" hidden>Bereinigung bestätigen</button><button id="cancel" hidden>Abbruch anfordern</button><button id="close">Schließen</button></div></dialog>`;
    this.$ = id => this.shadowRoot.getElementById(id);
    for(const [action,label] of ACTIONS){
      const b=document.createElement("button");
      b.textContent=label;b.style.cssText="display:block;width:100%;margin-bottom:8px;text-align:left";
      b.addEventListener("click",()=>this.run(action,label));this.$("actions").append(b);
    }
    this.$("close").onclick=()=>this.$("dialog").close();
    this.$("dialog").addEventListener("cancel",event=>{if(this.busy)event.preventDefault();});
    this.$("cancel").onclick=()=>this.cancel();
    this.$("device").onchange=()=>{this.pendingConversion=null;this.sequence=-1;this.refresh();};
    this.$("confirm").onclick=()=>{
      if(this.pendingConversion){
        const request=this.pendingConversion;
        this.pendingConversion=null;
        if(request.entryId!==this.$("device").value)return;
        this.run("sync","TV Guide synchronisieren",false,request);
      }else this.run("usb_cleanup","Alte Senderlisten bereinigen",true);
    };
    this.$("dialog").addEventListener("close",()=>{
      this.pendingConversion=null;
      this.$("confirm").hidden=true;
    });
  }
  set hass(value){
    const changed=this._hass?.connection!==value.connection;
    this._hass=value;
    if(this.isConnected && (changed || !this.unsubscribe && !this.connecting))this.connect();
  }
  connectedCallback(){if(this._hass)this.connect();}
  disconnectedCallback(){this.generation++;this.unsubscribe?.();this.unsubscribe=null;this.connecting=false;}
  async connect(){
    if(this.connecting)return;
    this.connecting=true;const generation=++this.generation;
    this.unsubscribe?.();this.unsubscribe=null;
    try{
      const unsub=await this._hass.connection.subscribeEvents(event=>{
        if(generation!==this.generation || event.data.entry_id!==this.$("device").value)return;
        this.applyStatus(event.data);
      },EVENT);
      if(generation!==this.generation){unsub();return;}
      this.unsubscribe=unsub;
      const entries=await this._hass.callWS({type:"config_entries/get",domain:DOMAIN});
      if(generation!==this.generation)return;
      const previous=this.$("device").value;
      this.devices=entries.filter(e=>e.domain===DOMAIN && e.state==="loaded");
      this.$("device").replaceChildren(...this.devices.map(e=>{const o=document.createElement("option");o.value=e.entry_id;o.textContent=e.title;return o;}));
      if(this.devices.some(e=>e.entry_id===previous))this.$("device").value=previous;
      this.sequence=-1;
      await this.refresh();
    }catch(error){this.$("notice").textContent=String(error.message||error);}
    finally{if(generation===this.generation)this.connecting=false;}
  }
  async call(service,data={},response=true){
    return this._hass.callWS({type:"call_service",domain:DOMAIN,service,service_data:{entry_id:this.$("device").value,...data},return_response:response});
  }
  async refresh(){
    if(!this.$("device").value)return;
    const entryId=this.$("device").value;
    try{const r=await this.call("operation_status");if(entryId===this.$("device").value)this.applyStatus(r.response||r);}
    catch(error){this.$("notice").textContent=String(error.message||error);}
  }
  applyStatus(state){
    if(typeof state.sequence!=="number"||state.sequence<this.sequence)return;
    this.sequence=state.sequence;
    this.lastState=state;
    const active=["running","cancelling"].includes(state.status);
    this.$("notice").textContent=state.message||"Bereit";
    for(const button of this.$("actions").children)button.disabled=active||this.busy===true;
    if(active && !this.busy && !this.pendingConversion){
      this.operationMode=true;
      this.$("title").textContent="Laufender TV-Vorgang";
      if(!this.$("dialog").open)this.$("dialog").showModal();
    }
    if(this.operationMode && this.$("dialog").open && !this.pendingConversion){
      this.$("status").textContent=state.message||"Bereit";
      this.$("result").textContent=(state.history||[]).map(x=>x.message).join("\n");
      this.$("progress").hidden=!active;
      this.$("cancel").hidden=!active;
    }
  }
  async run(action,label,confirmed=false,conversion=null){
    if(this.busy||!this.$("device").value||["running","cancelling"].includes(this.lastState?.status))return;
    const entryId=this.$("device").value;
    this.pendingConversion=null;
    this.$("confirm").textContent="Bereinigung bestätigen";
    this.busy=true;this.$("device").disabled=true;this.operationMode=["sync","restore_original","diagnose"].includes(action);
    this.$("title").textContent=label;this.$("status").textContent="Vorgang gestartet";
    this.$("result").textContent="";this.$("confirm").hidden=true;this.$("progress").hidden=false;
    if(!this.$("dialog").open)this.$("dialog").showModal();
    for(const button of this.$("actions").children)button.disabled=true;
    try{
      if(action==="sync"){
        if(conversion){
          if(conversion.entryId!==entryId)throw new Error("Geräteauswahl geändert.");
          const reply=await this.call("usb_create",{confirm_uuid:conversion.uuid,accept_data_loss:true});
          const converted=reply.response||reply;
          if(converted.status!=="converted")throw new Error("USB-Umwandlung nicht bestätigt: "+converted.status);
        }else{
          const reply=await this.call("usb_status");
          let storage=reply.response||reply;
          if(!storage.mounted_public?.length && !storage.disks && ["","0","false"].includes(storage.virtual_enabled)){
            this.$("status").textContent="Virtuellen USB-Speicher anlegen …";
            await this.call("usb_create");
            const fresh=await this.call("usb_status");
            storage=fresh.response||fresh;
          }
          if(!storage.mounted_public?.length && storage.private_uuids?.length===1
              && (storage.virtual_disk_identity===true ||
                  (storage.virtual_disk_identity===null && storage.virtual_mount_identity===true))
              && storage.primary_storage_uuid==="null" && storage.primary_on_private===false
              && Array.isArray(storage.packages_on_private) && storage.packages_on_private.length===0
              && storage.mount_details && !/^public:/m.test(storage.volumes||"")){
            this.pendingConversion={entryId,uuid:storage.private_uuids[0]};
            this.$("status").textContent="USB-Umwandlung erforderlich";
            this.$("result").textContent="Der private virtuelle Datenträger "+this.pendingConversion.uuid+
              " muss öffentlich formatiert werden. Alle Daten darauf werden gelöscht. Keine Apps erkannt; weitere Daten können nicht ausgeschlossen werden. Bestätige nur, wenn benötigte Daten gesichert sind.";
            this.$("confirm").textContent="Datenverlust bestätigen und synchronisieren";
            this.$("confirm").hidden=false;
            return;
          }
        }
      }
      const service=action==="sync"?"synchronize":action;
      const r=await this.call(service,action==="usb_cleanup"?{confirm:confirmed}:{},!this.operationMode);
      if(!this.operationMode){
        const result=r.response||r;
        this.$("result").textContent=JSON.stringify(result,null,2);
        this.$("status").textContent="Abgeschlossen";
        this.$("confirm").hidden=!(action==="usb_cleanup"&&!confirmed&&result.candidates?.length);
      }else await this.refresh();
    }catch(error){this.$("status").textContent=String(error.message||error);}
    finally{this.busy=false;this.$("device").disabled=false;const active=["running","cancelling"].includes(this.lastState?.status);this.$("progress").hidden=!active;this.$("cancel").hidden=!active;for(const b of this.$("actions").children)b.disabled=active;}
  }
  async cancel(){try{await this.call("cancel_sync",{},false);this.$("status").textContent="Abbruch angefordert.";}catch(error){this.$("status").textContent=String(error.message||error);}}
}
if(!customElements.get("firetv-manager-panel"))customElements.define("firetv-manager-panel",FireTVManagerPanel);
