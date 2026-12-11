/* „Nahlásiť problém“: snímka obrazovky + krátka správa, ukladá ju portál (POST /auth/feedback), admin ju vidí v správe
   používateľov. Spoločné pre portál aj obe aplikácie; aplikácia len zavolá window.kbmFeedback() z tlačidla. */
(function(){
var APP=location.pathname.indexOf('/workplan')===0?'workplan':location.pathname.indexOf('/vehicle-logbook')===0?'vehicle-logbook':'portal';
var lib=null,dialog=null,image=null,full=null,width=0;   // full: celá snímka, z nej sa vyberá oblasť

function library(){
  if(!lib)lib=new Promise(function(ok,fail){var s=document.createElement('script');s.src='/static/html-to-image.js';
    s.onload=function(){ok(window.htmlToImage)};s.onerror=function(){lib=null;fail(Error('knižnica'))};document.head.appendChild(s)});
  return lib;
}
// farba pozadia stránky (niektoré aplikácie ju majú na <html>, nie na <body>), inak by snímka mala čierne pozadie
function background(){
  for(var el of [document.body,document.documentElement]){var c=getComputedStyle(el).backgroundColor;if(c&&c!=='transparent'&&c!=='rgba(0, 0, 0, 0)')return c}
  return document.documentElement.getAttribute('data-theme')==='dark'?'#161a19':'#fff';
}
// prilepené prvky (hlavička, lišta s vozidlom a mesiacom) by na snímke posunutej stránky chýbali: na čas fotenia
// ich prepneme na relative a posunieme presne tam, kde ich človek vidí; vráti funkciu, ktorá ich vráti späť
function pinSticky(){
  var undo=[],walk=document.createTreeWalker(document.body,NodeFilter.SHOW_ELEMENT),el;
  while((el=walk.nextNode())){
    if(getComputedStyle(el).position!=='sticky')continue;
    var seen=el.getBoundingClientRect().top,old=el.style.cssText;
    el.style.position='relative';el.style.top='0px';
    var dy=seen-el.getBoundingClientRect().top;
    if(Math.abs(dy)<1){el.style.cssText=old;continue}
    el.style.transform='translateY('+dy+'px)';undo.push([el,old]);
  }
  return function(){undo.forEach(function(u){u[0].style.cssText=u[1]})};
}
// iba viditeľná časť stránky; šírka obrázka najviac ~1600 px, aby sa zmestil do 2 MB
function capture(){
  var ratio=Math.min(window.devicePixelRatio||1,2,1600/innerWidth),unpin=pinSticky();
  var shot=library().then(function(h){return h.toJpeg(document.body,{quality:.75,pixelRatio:ratio,width:innerWidth,height:innerHeight,
    backgroundColor:background(),
    style:{transform:'translate('+(-scrollX)+'px,'+(-scrollY)+'px)',transformOrigin:'0 0'},
    filter:function(node){return node.id!=='kbm-feedback'&&node.id!=='kbm-snip'}})});
  var limit=new Promise(function(_,fail){setTimeout(function(){fail(Error('čas'))},10000)});
  return Promise.race([shot,limit]).then(function(d){unpin();return d},function(e){unpin();throw e});
}
// vlastný obrázok (súbor alebo Ctrl+V) sa prevedie na JPEG s rovnakým limitom
function fromFile(file){
  return new Promise(function(ok,fail){var url=URL.createObjectURL(file),img=new Image();
    img.onload=function(){var scale=Math.min(1,1600/img.width),c=document.createElement('canvas');c.width=Math.round(img.width*scale);c.height=Math.round(img.height*scale);
      var g=c.getContext('2d');g.fillStyle='#fff';g.fillRect(0,0,c.width,c.height);g.drawImage(img,0,0,c.width,c.height);URL.revokeObjectURL(url);ok(c.toDataURL('image/jpeg',.8))};
    img.onerror=function(){URL.revokeObjectURL(url);fail(Error('obrázok'))};img.src=url});
}
// výrez snímky v pixeloch obrazovky (rect) ako JPEG
function crop(data,rect){
  return new Promise(function(ok,fail){var img=new Image();
    img.onload=function(){var s=img.naturalWidth/width,c=document.createElement('canvas');c.width=Math.max(1,Math.round(rect.w*s));c.height=Math.max(1,Math.round(rect.h*s));
      var g=c.getContext('2d');g.fillStyle='#fff';g.fillRect(0,0,c.width,c.height);g.drawImage(img,rect.x*s,rect.y*s,rect.w*s,rect.h*s,0,0,c.width,c.height);ok(c.toDataURL('image/jpeg',.85))};
    img.onerror=function(){fail(Error('obrázok'))};img.src=data});
}
// výber oblasti ako Win+Shift+S: stmavená snímka, ťahaním myšou alebo prstom sa vyberie obdĺžnik.
// Vráti výrez, celú snímku (Enter, „Celá obrazovka“), null („Bez obrázka“) alebo undefined (Esc: nič nemeniť).
function pick(data){
  return new Promise(function(done){
    var box=document.createElement('div');box.id='kbm-snip';box.style.width=width+'px';box.style.height=Math.round(width*innerHeight/innerWidth)+'px';
    box.innerHTML='<img alt="" draggable="false"><div class="ks-dim"></div><div class="ks-sel" hidden></div>'+
      '<div class="ks-bar"><span>Ťahaním vyberte, čo chcete poslať</span><button type="button" data-all>Celá obrazovka</button><button type="button" data-none>Bez obrázka</button></div>';
    box.querySelector('img').src=data;document.body.appendChild(box);
    var sel=box.querySelector('.ks-sel'),dim=box.querySelector('.ks-dim'),start=null,rect=null;
    function finish(value){document.removeEventListener('keydown',key,true);box.remove();done(value)}
    function key(e){if(e.key==='Escape'||e.key==='Enter'){e.preventDefault();e.stopPropagation();finish(e.key==='Enter'?data:undefined)}}
    function draw(e){var x=Math.max(0,Math.min(start[0],e.clientX)),y=Math.max(0,Math.min(start[1],e.clientY));
      rect={x:x,y:y,w:Math.min(width,Math.max(start[0],e.clientX))-x,h:Math.max(start[1],e.clientY)-y};
      sel.style.left=x+'px';sel.style.top=y+'px';sel.style.width=rect.w+'px';sel.style.height=rect.h+'px'}
    document.addEventListener('keydown',key,true);
    box.querySelector('[data-all]').onclick=function(){finish(data)};
    box.querySelector('[data-none]').onclick=function(){finish(null)};
    box.addEventListener('pointerdown',function(e){if(e.target.closest('.ks-bar'))return;e.preventDefault();start=[e.clientX,e.clientY];
      box.setPointerCapture(e.pointerId);dim.hidden=true;sel.hidden=false;draw(e)});
    box.addEventListener('pointermove',function(e){if(start)draw(e)});
    box.addEventListener('pointerup',function(e){if(!start)return;draw(e);start=null;
      if(rect.w<8||rect.h<8){sel.hidden=true;dim.hidden=false;return}   // iba klik: vyberá sa ďalej
      crop(data,rect).then(finish,function(){finish(data)})});
  });
}

var CSS='#kbm-feedback{margin:auto;border:0;border-radius:14px;padding:0;width:min(560px,calc(100vw - 24px));max-height:calc(100vh - 24px);background:#fff;color:#1d2522;box-shadow:0 12px 40px #0006;font:15px/1.45 system-ui,sans-serif}'+
'#kbm-feedback::backdrop{background:#0008}#kbm-feedback form{display:flex;flex-direction:column;gap:12px;padding:20px}'+
'#kbm-feedback h2{margin:0;font-size:19px}#kbm-feedback p{margin:0}.kf-muted{color:#5f6b66;font-size:13px}'+
'.kf-shot{border:1px solid #d7dcd9;border-radius:10px;min-height:90px;max-height:240px;overflow:auto;display:grid;place-items:center;background:#f3f5f4}'+
'.kf-shot img{display:block;width:100%;height:auto}.kf-row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}'+
'#kbm-feedback textarea{min-height:96px;resize:vertical;border:1px solid #c5ccc8;border-radius:10px;padding:10px;font:inherit;color:inherit;background:inherit}'+
'#kbm-feedback button,.kf-file{border:1px solid #c5ccc8;background:transparent;color:inherit;border-radius:9px;padding:8px 14px;font:inherit;font-size:14px;cursor:pointer}'+
'.kf-file{margin:0;display:inline-block;font-weight:500}.kf-file input{display:none}.kf-buttons{display:flex;justify-content:flex-end;gap:8px}#kbm-feedback .kf-primary{background:#1f6b4f;border-color:#1f6b4f;color:#fff;font-weight:600}'+
'#kbm-feedback button:disabled{opacity:.6;cursor:default}.kf-error{color:#b3261e;font-size:14px}.kf-ok{color:#1f6b4f;font-weight:600}'+
'[data-theme=dark] #kbm-feedback{background:#1e2523;color:#e4ebe7}[data-theme=dark] .kf-shot{background:#151a19;border-color:#3a4441}'+
'#kbm-snip{position:fixed;left:0;top:0;z-index:2147483647;cursor:crosshair;touch-action:none;user-select:none;-webkit-user-select:none}'+
'#kbm-snip img{display:block;width:100%;height:100%;pointer-events:none}.ks-dim{position:absolute;inset:0;background:#0007}'+
'.ks-sel{position:absolute;outline:2px solid #fff;box-shadow:0 0 0 99999px #0007}'+
'.ks-bar{position:absolute;top:12px;left:50%;transform:translateX(-50%);display:flex;flex-wrap:wrap;justify-content:center;align-items:center;gap:8px;'+
'width:max-content;max-width:calc(100% - 24px);padding:8px 12px;border-radius:12px;background:#1e2523;color:#fff;font:14px/1.3 system-ui,sans-serif;cursor:default;box-shadow:0 4px 16px #0008}'+
'.ks-bar button{border:1px solid #5b6763;background:transparent;color:inherit;border-radius:8px;padding:6px 12px;font:inherit;cursor:pointer}'+
'[data-theme=dark] #kbm-feedback textarea,[data-theme=dark] #kbm-feedback button,[data-theme=dark] .kf-file{border-color:#4a5551}[data-theme=dark] .kf-muted{color:#a3aeaa}';

function build(){
  var style=document.createElement('style');style.textContent=CSS;document.head.appendChild(style);
  dialog=document.createElement('dialog');dialog.id='kbm-feedback';dialog.setAttribute('aria-labelledby','kf-title');
  dialog.innerHTML='<form><h2 id="kf-title">Nahlásiť problém alebo nápad</h2>'+
    '<p class="kf-muted">Priložený je vybraný kus obrazovky. Napíšte, čo nefunguje alebo čo by ste zmenili.</p>'+
    '<div class="kf-shot"><span class="kf-muted">Fotím obrazovku…</span></div>'+
    '<div class="kf-row"><button type="button" data-pick>Vybrať inú oblasť</button><label class="kf-file">Nahrať vlastný obrázok<input type="file" accept="image/*"></label><button type="button" data-remove>Bez obrázka</button>'+
    '<span class="kf-muted">alebo ho vložte cez Ctrl+V</span></div>'+
    '<textarea required maxlength="2000" aria-label="Správa" placeholder="Napr. toto číslo nesedí, tlačidlo nereaguje…"></textarea>'+
    '<p class="kf-error" role="alert" hidden></p>'+
    '<div class="kf-buttons"><button type="button" data-cancel>Zrušiť</button><button type="submit" class="kf-primary">Odoslať</button></div></form>';
  document.body.appendChild(dialog);
  var form=dialog.querySelector('form');
  dialog.querySelector('[data-cancel]').onclick=function(){dialog.close()};
  dialog.querySelector('[data-remove]').onclick=function(){setImage(null,'Bez obrázka.')};
  dialog.querySelector('[data-pick]').onclick=function(){dialog.close();choose()};
  dialog.querySelector('input[type=file]').onchange=function(e){if(e.target.files[0])useFile(e.target.files[0]);e.target.value=''};
  dialog.addEventListener('paste',function(e){var items=e.clipboardData?e.clipboardData.files:[];if(items.length&&items[0].type.indexOf('image/')===0){e.preventDefault();useFile(items[0])}});
  form.onsubmit=function(e){e.preventDefault();send(form)};
}
function setImage(data,text){
  image=data;var box=dialog.querySelector('.kf-shot');box.textContent='';
  if(data){var img=document.createElement('img');img.src=data;img.alt='Priložený obrázok';box.appendChild(img)}
  else{var span=document.createElement('span');span.className='kf-muted';span.textContent=text;box.appendChild(span)}
}
function useFile(file){fromFile(file).then(function(d){setImage(d)},function(){setImage(null,'Tento obrázok sa nedá načítať. Skúste iný (JPEG alebo PNG).')})}
function error(text){var p=dialog.querySelector('.kf-error');p.textContent=text;p.hidden=!text}
function send(form){
  var text=form.querySelector('textarea').value.trim(),button=form.querySelector('.kf-primary');
  if(!text){error('Napíšte, prosím, krátku správu.');return}
  button.disabled=true;error('');
  var url=location.pathname+location.search+(location.hash.indexOf('#invite=')===0?'':location.hash);
  fetch('/auth/feedback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({app:APP,url:url.slice(0,500),text:text,image:image,screen:innerWidth+'×'+innerHeight})})
    .then(function(r){return r.json().catch(function(){return {}}).then(function(v){if(!r.ok)throw Error(typeof v.detail==='string'?v.detail:'Správu sa nepodarilo odoslať.');})})
    .then(function(){var box=dialog.querySelector('.kf-buttons');var ok=document.createElement('p');ok.className='kf-ok';ok.textContent='Ďakujeme, správa je odoslaná.';
      box.replaceWith(ok);setTimeout(function(){dialog.close();ok.replaceWith(box)},1500)})
    .catch(function(e){error(e.message==='Failed to fetch'?'Server je nedostupný. Skúste to znova.':e.message)})
    .then(function(){button.disabled=false});
}
function open(){dialog.querySelector('[data-pick]').hidden=!full;dialog.showModal();dialog.querySelector('textarea').focus()}
// výber oblasti z celej snímky; Esc nechá doterajší obrázok
function choose(){pick(full).then(function(v){if(v!==undefined)setImage(v,'Bez obrázka.');open()})}
var starting=false;
window.kbmFeedback=function(){
  if(starting||(dialog&&dialog.open)||document.getElementById('kbm-snip'))return;
  starting=true;document.documentElement.style.cursor='progress';
  // počkáme, kým sa zatvorí menu, z ktorého sa tlačidlo otvorilo, aby nebolo na snímke
  setTimeout(function(){
    width=innerWidth;full=null;
    if(!dialog)build();
    dialog.querySelector('form').reset();error('');
    capture().then(function(d){full=d;setImage(d)},function(){setImage(null,'Obrazovku sa nepodarilo odfotiť. Nahrajte vlastný obrázok alebo pošlite správu bez neho.')})
      .then(function(){starting=false;document.documentElement.style.cursor='';if(full)choose();else open()});
  },250);
};
})();
