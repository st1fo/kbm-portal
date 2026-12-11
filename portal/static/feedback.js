/* „Nahlásiť problém“: snímka obrazovky + krátka správa, ukladá ju portál (POST /auth/feedback), admin ju vidí v správe
   používateľov. Spoločné pre portál aj obe aplikácie; aplikácia len zavolá window.kbmFeedback() z tlačidla. */
(function(){
var APP=location.pathname.indexOf('/workplan')===0?'workplan':location.pathname.indexOf('/vehicle-logbook')===0?'vehicle-logbook':'portal';
var lib=null,dialog=null,image=null;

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
// iba viditeľná časť stránky; šírka obrázka najviac ~1600 px, aby sa zmestil do 2 MB
function capture(){
  var ratio=Math.min(window.devicePixelRatio||1,2,1600/innerWidth);
  var shot=library().then(function(h){return h.toJpeg(document.body,{quality:.75,pixelRatio:ratio,width:innerWidth,height:innerHeight,
    backgroundColor:background(),
    style:{transform:'translate('+(-scrollX)+'px,'+(-scrollY)+'px)',transformOrigin:'0 0'},
    filter:function(node){return node.id!=='kbm-feedback'}})});
  var limit=new Promise(function(_,fail){setTimeout(function(){fail(Error('čas'))},10000)});
  return Promise.race([shot,limit]);
}
// vlastný obrázok (súbor alebo Ctrl+V) sa prevedie na JPEG s rovnakým limitom
function fromFile(file){
  return new Promise(function(ok,fail){var url=URL.createObjectURL(file),img=new Image();
    img.onload=function(){var scale=Math.min(1,1600/img.width),c=document.createElement('canvas');c.width=Math.round(img.width*scale);c.height=Math.round(img.height*scale);
      var g=c.getContext('2d');g.fillStyle='#fff';g.fillRect(0,0,c.width,c.height);g.drawImage(img,0,0,c.width,c.height);URL.revokeObjectURL(url);ok(c.toDataURL('image/jpeg',.8))};
    img.onerror=function(){URL.revokeObjectURL(url);fail(Error('obrázok'))};img.src=url});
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
'[data-theme=dark] #kbm-feedback textarea,[data-theme=dark] #kbm-feedback button,[data-theme=dark] .kf-file{border-color:#4a5551}[data-theme=dark] .kf-muted{color:#a3aeaa}';

function build(){
  var style=document.createElement('style');style.textContent=CSS;document.head.appendChild(style);
  dialog=document.createElement('dialog');dialog.id='kbm-feedback';dialog.setAttribute('aria-labelledby','kf-title');
  dialog.innerHTML='<form><h2 id="kf-title">Nahlásiť problém alebo nápad</h2>'+
    '<p class="kf-muted">Priložená je snímka obrazovky. Napíšte, čo nefunguje alebo čo by ste zmenili.</p>'+
    '<div class="kf-shot"><span class="kf-muted">Fotím obrazovku…</span></div>'+
    '<div class="kf-row"><label class="kf-file">Nahrať vlastný obrázok<input type="file" accept="image/*"></label><button type="button" data-remove>Bez obrázka</button>'+
    '<span class="kf-muted">alebo ho vložte cez Ctrl+V</span></div>'+
    '<textarea required maxlength="2000" aria-label="Správa" placeholder="Napr. toto číslo nesedí, tlačidlo nereaguje…"></textarea>'+
    '<p class="kf-error" role="alert" hidden></p>'+
    '<div class="kf-buttons"><button type="button" data-cancel>Zrušiť</button><button type="submit" class="kf-primary">Odoslať</button></div></form>';
  document.body.appendChild(dialog);
  var form=dialog.querySelector('form');
  dialog.querySelector('[data-cancel]').onclick=function(){dialog.close()};
  dialog.querySelector('[data-remove]').onclick=function(){setImage(null,'Bez obrázka.')};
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
window.kbmFeedback=function(){
  if(dialog&&dialog.open)return;
  // počkáme, kým sa zatvorí menu, z ktorého sa tlačidlo otvorilo, aby nebolo na snímke
  setTimeout(function(){
    var shot=capture();
    if(!dialog)build();
    dialog.querySelector('form').reset();error('');setImage(null,'Fotím obrazovku…');
    shot.then(function(d){setImage(d)},function(){setImage(null,'Obrazovku sa nepodarilo odfotiť. Nahrajte vlastný obrázok alebo pošlite správu bez neho.')});
    dialog.showModal();dialog.querySelector('textarea').focus();
  },250);
};
})();
