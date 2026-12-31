// SPDX-License-Identifier: GPL-3.0-only
import {useEffect,useMemo,useRef,useState} from 'react';
import {MapPinned,Globe2,Image as ImageIcon,Plus,X} from 'lucide-react';
import {api} from '../lib/api';

const MAP_TILE_SIZE=256;
function mapWorldPoint(lat:number,lon:number,zoom:number){
 const scale=MAP_TILE_SIZE*Math.pow(2,zoom);
 const safeLat=Math.max(-85.05112878,Math.min(85.05112878,lat));
 const sin=Math.sin(safeLat*Math.PI/180);
 return {
  x:(lon+180)/360*scale,
  y:(0.5-Math.log((1+sin)/(1-sin))/(4*Math.PI))*scale
 };
}
function mapGeoPoint(x:number,y:number,zoom:number){
 const scale=MAP_TILE_SIZE*Math.pow(2,zoom);
 const n=Math.PI-2*Math.PI*y/scale;
 let lon=x/scale*360-180;
 lon=((lon+540)%360)-180;
 const lat=180/Math.PI*Math.atan(Math.sinh(n));
 return {lat,lon};
}
function clampMapZoom(value:number){return Math.max(2,Math.min(19,Math.round(value)))}

export function MapPage(){
 const mapRef=useRef<HTMLDivElement|null>(null);
 const dragRef=useRef<any>(null);
 const [view,setView]=useState({lat:20,lon:0,zoom:2});
 const [size,setSize]=useState({width:1100,height:620});
 const [mapData,setMapData]=useState<any>({items:[],visible_total:0,scale_label:'Регион / край'});
 const [selected,setSelected]=useState<any>(null);
 const [mediaType,setMediaType]=useState('all');
 const [loading,setLoading]=useState(false);
 const [dragging,setDragging]=useState(false);
 const [tileError,setTileError]=useState(false);

 useEffect(()=>{
  const element=mapRef.current;
  if(!element)return;
  const observer=new ResizeObserver(entries=>{
   const rect=entries[0]?.contentRect;
   if(rect)setSize({width:Math.max(1,rect.width),height:Math.max(1,rect.height)});
  });
  observer.observe(element);
  return()=>observer.disconnect();
 },[]);

 const centerWorld=useMemo(()=>mapWorldPoint(view.lat,view.lon,view.zoom),[view.lat,view.lon,view.zoom]);
 const topLeft={x:centerWorld.x-size.width/2,y:centerWorld.y-size.height/2};
 const firstTileX=Math.floor(topLeft.x/MAP_TILE_SIZE);
 const lastTileX=Math.floor((topLeft.x+size.width)/MAP_TILE_SIZE);
 const firstTileY=Math.floor(topLeft.y/MAP_TILE_SIZE);
 const lastTileY=Math.floor((topLeft.y+size.height)/MAP_TILE_SIZE);
 const tiles:any[]=[];
 const tileCount=Math.pow(2,view.zoom);
 for(let y=firstTileY;y<=lastTileY;y++){
  if(y<0||y>=tileCount)continue;
  for(let x=firstTileX;x<=lastTileX;x++){
   const wrappedX=((x%tileCount)+tileCount)%tileCount;
   tiles.push({
    key:view.zoom+':'+x+':'+y,
    url:`/api/map/tiles/${view.zoom}/${wrappedX}/${y}`,
    left:x*MAP_TILE_SIZE-topLeft.x,
    top:y*MAP_TILE_SIZE-topLeft.y
   });
  }
 }

 useEffect(()=>{
  if(size.width<2||size.height<2)return;
  const top=mapGeoPoint(centerWorld.x,centerWorld.y-size.height/2,view.zoom);
  const bottom=mapGeoPoint(centerWorld.x,centerWorld.y+size.height/2,view.zoom);
  const left=mapGeoPoint(centerWorld.x-size.width/2,centerWorld.y,view.zoom);
  const right=mapGeoPoint(centerWorld.x+size.width/2,centerWorld.y,view.zoom);
  const bounds={
   north:Math.min(85.05112878,Math.max(top.lat,bottom.lat)),
   south:Math.max(-85.05112878,Math.min(top.lat,bottom.lat)),
   west:Math.max(-180,left.lon),
   east:Math.min(180,right.lon),
   zoom:view.zoom,
   media_type:mediaType
  };
  // When the viewport spans the whole world, don't let the antimeridian
  // produce a zero-width bbox.
  if(size.width>=MAP_TILE_SIZE*Math.pow(2,view.zoom)-4){bounds.west=-180;bounds.east=180}
  let cancelled=false;
  const timer=window.setTimeout(()=>{
   setLoading(true);
   api.mapPlaces(bounds).then((result:any)=>{
    if(cancelled)return;
    setMapData(result||{items:[],visible_total:0});
    setTileError(false);
   }).catch((error:any)=>{
    if(!cancelled)console.warn('Не удалось загрузить GPS-точки карты:',error);
   }).finally(()=>{if(!cancelled)setLoading(false)});
  },260);
  return()=>{cancelled=true;window.clearTimeout(timer)};
 },[centerWorld.x,centerWorld.y,view.zoom,size.width,size.height,mediaType]);

 const changeZoom=(delta:number)=>{
  setSelected(null);
  setView(v=>({...v,zoom:clampMapZoom(v.zoom+delta)}));
 };
 const zoomAt=(clientX:number,clientY:number,nextZoom:number)=>{
  const rect=mapRef.current?.getBoundingClientRect();
  if(!rect)return;
  const offsetX=clientX-rect.left-size.width/2;
  const offsetY=clientY-rect.top-size.height/2;
  const oldCenter=mapWorldPoint(view.lat,view.lon,view.zoom);
  const anchorOld={x:oldCenter.x+offsetX,y:oldCenter.y+offsetY};
  const anchorGeo=mapGeoPoint(anchorOld.x,anchorOld.y,view.zoom);
  const anchorNew=mapWorldPoint(anchorGeo.lat,anchorGeo.lon,nextZoom);
  const nextCenter=mapGeoPoint(anchorNew.x-offsetX,anchorNew.y-offsetY,nextZoom);
  setSelected(null);
  setView({lat:nextCenter.lat,lon:nextCenter.lon,zoom:nextZoom});
 };
 const onPointerDown=(event:any)=>{
  if(event.button!==0)return;
  dragRef.current={x:event.clientX,y:event.clientY,center:mapWorldPoint(view.lat,view.lon,view.zoom),moved:false};
  event.currentTarget.setPointerCapture?.(event.pointerId);
  setDragging(true);
 };
 const onPointerMove=(event:any)=>{
  const drag=dragRef.current;
  if(!drag)return;
  const dx=event.clientX-drag.x,dy=event.clientY-drag.y;
  if(Math.abs(dx)+Math.abs(dy)>4)drag.moved=true;
  const next=mapGeoPoint(drag.center.x-dx,drag.center.y-dy,view.zoom);
  setView(v=>({...v,lat:next.lat,lon:next.lon}));
 };
 const onPointerUp=()=>{
  dragRef.current=null;
  setDragging(false);
 };
 const onWheel=(event:any)=>{
  event.preventDefault();
  const next=clampMapZoom(view.zoom+(event.deltaY<0?1:-1));
  if(next!==view.zoom)zoomAt(event.clientX,event.clientY,next);
 };
 const markerPosition=(item:any)=>{
  const p=mapWorldPoint(item.lat,item.lon,view.zoom);
  const world=MAP_TILE_SIZE*Math.pow(2,view.zoom);
  let dx=p.x-centerWorld.x;
  if(dx>world/2)dx-=world;
  if(dx< -world/2)dx+=world;
  return {left:size.width/2+dx,top:size.height/2+(p.y-centerWorld.y)};
 };
 const openMarker=(item:any)=>{
  if(item.count>1&&view.zoom<16){
   setSelected(null);
   setView(v=>({lat:item.lat,lon:item.lon,zoom:clampMapZoom(v.zoom+2)}));
  }else{
   setSelected(item);
  }
 };
 const goToAll=()=>{
  setSelected(null);
  setView({lat:20,lon:0,zoom:2});
 };
 const total=Number(mapData.visible_total||0);
 const points=Array.isArray(mapData.items)?mapData.items:[];
 const inViewPoints=points.map((item:any)=>({...item,screen:markerPosition(item)})).filter((item:any)=>
  item.screen.left>-70&&item.screen.left<size.width+70&&item.screen.top>-70&&item.screen.top<size.height+70
 );

 return <div className="map-page">
  <div className="map-toolbar">
   <div className="map-toolbar-copy">
    <div className="map-toolbar-title"><MapPinned size={17}/><b>География медиатеки</b></div>
    <span>{loading?'Обновляю точки…':`${total.toLocaleString('ru-RU')} медиа в этой области`} · {mapData.scale_label||'Карта'}</span>
   </div>
   <div className="map-toolbar-actions">
    <div className="map-type-switch">
     <button className={mediaType==='all'?'active':''} onClick={()=>setMediaType('all')}>Все</button>
     <button className={mediaType==='image'?'active':''} onClick={()=>setMediaType('image')}>Фото</button>
     <button className={mediaType==='video'?'active':''} onClick={()=>setMediaType('video')}>Видео</button>
    </div>
    <button className="subtle-btn" onClick={goToAll}><Globe2 size={14}/> Вся карта</button>
   </div>
  </div>
  <div
   ref={mapRef}
   className={`photo-map-canvas ${dragging?'is-dragging':''}`}
   onPointerDown={onPointerDown}
   onPointerMove={onPointerMove}
   onPointerUp={onPointerUp}
   onPointerCancel={onPointerUp}
   onLostPointerCapture={onPointerUp}
   onWheel={onWheel}
   onDoubleClick={(event:any)=>{event.preventDefault();zoomAt(event.clientX,event.clientY,clampMapZoom(view.zoom+1))}}
  >
   <div className="photo-map-tiles">
    {tiles.map(tile=><img key={tile.key} className="photo-map-tile" src={tile.url} alt="" draggable={false}
      style={{left:tile.left,top:tile.top,width:MAP_TILE_SIZE,height:MAP_TILE_SIZE}}
      onError={()=>setTileError(true)}/>)}
   </div>
   <div className="photo-map-markers">
    {inViewPoints.map((item:any)=><button
      key={item.key}
      className={`photo-map-marker ${item.count>1?'is-cluster':'is-photo'}`}
      style={{left:item.screen.left,top:item.screen.top}}
      title={item.count>1?`${item.count} объектов · ${item.label}`:item.samples?.[0]?.name||'Открыть фотографию'}
      onPointerDown={(event:any)=>event.stopPropagation()}
      onClick={(event:any)=>{event.stopPropagation();openMarker(item)}}
    >
      {item.thumbnail_url?<img src={item.thumbnail_url} alt="" draggable={false}/>:<ImageIcon size={18}/>}
      {item.count>1&&<span className="photo-map-marker-count">{item.count.toLocaleString('ru-RU')}</span>}
    </button>)}
   </div>
   <div className="photo-map-zoom">
    <button onPointerDown={(e:any)=>e.stopPropagation()} onClick={()=>changeZoom(1)} title="Приблизить"><Plus size={18}/></button>
    <button onPointerDown={(e:any)=>e.stopPropagation()} onClick={()=>changeZoom(-1)} title="Отдалить"><span className="map-minus">−</span></button>
   </div>
   <div className="photo-map-scale"><span>Масштаб {view.zoom}/19</span><i/><span>{mapData.scale_label||'Группы'}</span></div>

   {selected&&<div className="photo-map-selection" onPointerDown={(e:any)=>e.stopPropagation()}>
    <div className="photo-map-selection-head">
     <div><small>ПОДБОРКА НА КАРТЕ</small><b>{selected.count.toLocaleString('ru-RU')} {selected.count===1?'медиа':'медиа'} · {selected.label}</b></div>
     <button className="icon-btn" onClick={()=>setSelected(null)} title="Закрыть"><X size={16}/></button>
    </div>
    <div className="photo-map-selection-grid">
     {(selected.samples||[]).map((photo:any)=><button key={photo.id} type="button" className="photo-map-selection-item" title={photo.name} onClick={(e:any)=>{e.stopPropagation();window.dispatchEvent(new CustomEvent('rosh:open-media',{detail:{id:photo.id}}))}}>
      {photo.thumbnail_url?<img src={photo.thumbnail_url} alt="" loading="lazy"/>:<span className="photo-map-selection-placeholder"><ImageIcon size={18}/></span>}
      <span>{photo.name}</span>
      <small>{photo.taken_at?new Date(photo.taken_at).toLocaleDateString('ru-RU'):'Дата неизвестна'} · {photo.media_type==='video'?'Видео':'Фото'}</small>
     </button>)}
    </div>
    {selected.count>(selected.samples||[]).length&&<p className="photo-map-selection-note">Показаны последние {selected.samples.length} из {selected.count} объектов в этой точке/группе. Приблизь карту, чтобы разделить её на более мелкие группы.</p>}
    <div className="photo-map-selection-coords">{selected.lat.toFixed(5)}, {selected.lon.toFixed(5)}</div>
   </div>}

   {tileError&&<div className="photo-map-tile-warning">Не удалось загрузить часть картографических тайлов. Проверь подключение к интернету.</div>}
   {mapData.truncated&&<div className="photo-map-truncated">Показана часть точек для этой области. Приблизь карту, чтобы загрузить остальные.</div>}
   <div className="photo-map-attribution"><a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">© OpenStreetMap contributors</a></div>
   {!loading&&total===0&&<div className="photo-map-empty">
    <div className="photo-map-empty-icon"><MapPinned size={23}/></div>
    <b>В этой области нет медиа с GPS</b>
    <p>Перемести карту или нажми «Вся карта». Здесь отображаются фото и видео, у которых GPS удалось прочитать из EXIF; новые AI-анализы также получают координаты как контекст.</p>
   </div>}
  </div>
  <div className="map-footer">
   <span><MapPinned size={13}/>
    При отдалении отдельные снимки объединяются в региональные, городские и районные группы. Приблизь карту, чтобы раскрыть их.
   </span>
   <a href="https://www.openstreetmap.org/fixthemap" target="_blank" rel="noreferrer">Сообщить об ошибке карты</a>
  </div>
 </div>;
}
