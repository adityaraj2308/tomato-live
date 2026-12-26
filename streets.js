// Browser-only street layer. Only synthetic Bengaluru positions are projected.
const street = (() => {
  const field=document.getElementById("field")
  const pane=document.createElement("div")
  pane.id="streets"
  field.prepend(pane)
  const tiles=document.createElement("div")
  const ns="http://www.w3.org/2000/svg"
  const svg=document.createElementNS(ns,"svg")
  pane.append(tiles,svg)
  let paths={},z=13,offset=[0,0],last=null,drag=null,frame=0,shown=false,errors=0
  const start=[446,245],cache=new Map(),positions=new Map()
  function mercator([x,y]){
    const lon=77.55+x/10000,lat=(12.99-y/10000)*Math.PI/180,N=256*2**z
    return [(lon+180)/360*N,(1-Math.asinh(Math.tan(lat))/Math.PI)/2*N]
  }
  function origin(){
    let [x,y]=mercator(start)
    return [Math.round(x-field.clientWidth/2-offset[0]),Math.round(y-field.clientHeight/2-offset[1])]
  }
  function screen(p){
    const [x,y]=mercator(p),[a,b]=origin()
    return [x-a,y-b]
  }
  function backdrop(){
    const [a,b]=origin(),used=new Set()
    for(let x=Math.floor(a/256);x*256<a+field.clientWidth;x++){
      for(let y=Math.floor(b/256);y*256<b+field.clientHeight;y++){
        const key=z+'/'+x+'/'+y
        let img=cache.get(key)
        if(!img){
          img=new Image()
          img.alt=''
          img.draggable=false
          img.onload=()=>{if(!shown){shown=true;toggle(true)}}
          img.onerror=()=>{if(++errors>=4)toggle(false)}
          img.src='https://tile.openstreetmap.org/'+key+'.png'
          cache.set(key,img)
          tiles.append(img)
        }
        img.style.transform='translate('+[x*256-a+'px',y*256-b+'px'].join(',')+')'
        used.add(key)
      }
    }
    for(let [k,img] of cache)if(!used.has(k)){img.remove();cache.delete(k)}
  }
  function toggle(on){
    pane.hidden=!on
    document.getElementById('city').style.visibility=on?'hidden':'visible'
    document.getElementById('credit').hidden=!on
    document.getElementById('mode').textContent=on?'Schematic':'Street map'
    if(on)redraw()
  }
  function dot(p,k,color,id,label,size){
    const [x,y]=screen(p)
    return '<g class="mark" data-id="'+id+'" transform="translate('+x+' '+y+')"><title>'+label+'</title><circle r="'+size+'" stroke="white" stroke-width="2.5" fill="'+color+'"/><path transform="translate(-9 -9) scale(.75)" d="'+pathsIcon(k)+'" stroke="white" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/></g>'
  }
  function draw(){
    if(!last||pane.hidden)return
    let {orders,riders,selected,all}=last,lines='',markers='',moving=false
    const now=performance.now()
    const visible=orders.filter(o=>o.status!=='DELIVERED'&&o.id!==selected.id).concat([selected])
    for(const o of visible){
      const focus=o.id===selected.id,leg=paths[o.road],delivery=paths[o.delivery]
      if(!delivery)continue
      if(focus||all){
        let pts=leg?.points||delivery.points
        if(o.status==='READY'&&leg)pts=pts.concat(delivery.points)
        const line=pts.map(p=>screen(p).map(Math.round).join(',')).join(' ')
        lines+='<polyline points="'+line+'" stroke="white" stroke-width="7"/><polyline points="'+line+'" stroke="'+(focus?'#e6382a':'#7589ab')+'" stroke-width="'+(focus?4:3)+'"/>'
        markers+=dot(delivery.points.at(-1),'home','#2564c9',o.id,'Drop-off',15)
      }
      markers+=dot(delivery.points[0],'shop','#25334b',o.id,o.shop,focus?17:13)
    }
    riders.forEach((r,i)=>{
      let job=visible.find(o=>o.rider===i&&o.status!=='DELIVERED')
      if(!job)return
      let p=positions.get(i),fraction=p?Math.min(1,(now-p.at)/1300):1
      const pos=p?p.from.map((x,j)=>x+(r.pos[j]-x)*fraction):r.pos
      if(fraction<1)moving=true
      markers+=dot(pos,'bike','#e33b2e',job.id,r.name,job.id===selected.id?19:15)
    })
    svg.innerHTML='<g fill="none" stroke-linecap="round" stroke-linejoin="round">'+lines+'</g>'+markers
    if(moving)frame=requestAnimationFrame(draw)
  }
  const pathsIcon=k=>window.tomatoIcons[k]
  function redraw(){cancelAnimationFrame(frame);draw()}
  function update(orders,riders,selected,all){
    if(riders!==last?.riders){
      riders.forEach((r,i)=>positions.set(i,{from:last?.riders[i]?.pos||r.pos,at:performance.now()}))
    }
    last={orders,riders,selected,all}
    redraw()
  }
  function change(dir){
    if(pane.hidden)return false
    let before=z
    if(!dir){fit();offset=[0,0]}
    else{z=Math.min(16,Math.max(11,z+dir));offset=offset.map(x=>x*2**(z-before))}
    backdrop();redraw();return true
  }
  function fit(){
    z=field.clientWidth>950?14:field.clientWidth>=505?13:12
  }
  pane.onpointerdown=e=>{
    if(e.target.closest('[data-id]'))return
    e.stopPropagation();drag=[e.clientX,e.clientY,...offset];pane.setPointerCapture(e.pointerId)
  }
  pane.onpointermove=e=>{
    if(!drag)return
    offset=[drag[2]+e.clientX-drag[0],drag[3]+e.clientY-drag[1]].map(n=>Math.max(-1500,Math.min(1500,n)))
    backdrop();redraw()
  }
  pane.onpointerup=pane.onpointercancel=()=>drag=null
  pane.hidden=true
  document.getElementById('mode').onclick=()=>toggle(pane.hidden)
  fetch('/api/showcase/roads').then(r=>r.json()).then(data=>{
    paths=data
    new ResizeObserver(()=>{if(field.clientWidth){fit();backdrop();redraw()}}).observe(field)
  }).catch(()=>{document.getElementById('mode').hidden=true})
  return {update,change}
})()

