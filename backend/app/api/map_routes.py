# SPDX-License-Identifier: GPL-3.0-only
import asyncio, json, os, time
from pathlib import Path
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from app.db.models import User
from app.core.config import settings, resolve_data_path
from app.security.auth import require_user

map_router=APIRouter()

# The map requests only tiles currently visible in the user's viewport. A small
# same-origin cache avoids browser-side third-party blocking while identifying
# GraphSieve to OSM and preserving the originating page's Referer.
MAP_TILE_URL_TEMPLATE=os.environ.get(
    'GRAPHSIEVE_MAP_TILE_URL',
    'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
)
MAP_TILE_USER_AGENT='GraphSieve/0.13.2 (+https://github.com/RomanKarb/GraphSieve)'
_MAP_TILE_LOCKS:dict[str,asyncio.Lock]={}
_MAP_TILE_LOCKS_GUARD=asyncio.Lock()
_MAP_TILE_FALLBACK_TTL=7*24*60*60


async def _map_tile_lock(key:str)->asyncio.Lock:
    async with _MAP_TILE_LOCKS_GUARD:
        lock=_MAP_TILE_LOCKS.get(key)
        if lock is None:
            lock=asyncio.Lock()
            _MAP_TILE_LOCKS[key]=lock
        # Bound idle lock metadata without evicting locks that have in-flight
        # requests waiting on them.
        if len(_MAP_TILE_LOCKS)>4096:
            for old_key,old_lock in list(_MAP_TILE_LOCKS.items()):
                if old_key!=key and not old_lock.locked():
                    _MAP_TILE_LOCKS.pop(old_key,None)
                    if len(_MAP_TILE_LOCKS)<=3072:
                        break
        return lock


def _map_tile_ttl(headers:dict)->int:
    cache_control=str(headers.get('cache-control') or '')
    max_age=None
    for directive in cache_control.split(','):
        key,separator,value=directive.strip().partition('=')
        if separator and key.strip().casefold()=='max-age':
            try:
                max_age=max(0,int(value.strip().strip('"')))
            except (TypeError,ValueError):
                max_age=None
            break
    if max_age is not None:
        age=int(headers.get('age') or 0) if str(headers.get('age') or '').isdigit() else 0
        return max(0,max_age-age)
    expires=headers.get('expires')
    if expires:
        try:
            from email.utils import parsedate_to_datetime
            return max(0,int(parsedate_to_datetime(expires).timestamp()-time.time()))
        except Exception:
            pass
    return _MAP_TILE_FALLBACK_TTL


def _write_map_tile_metadata(path:Path,metadata:dict)->None:
    temporary=path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(metadata,ensure_ascii=False),encoding='utf-8')
    temporary.replace(path)


@map_router.get('/map/tiles/{z}/{x}/{y}')
async def map_tile(z:int,x:int,y:int,request:Request,actor:User=Depends(require_user)):
    """Fetch one visible OSM tile and cache it according to the provider headers."""
    from fastapi.responses import Response

    if z<0 or z>19:
        raise HTTPException(404,'Недопустимый масштаб картографической плитки.')
    tile_count=1<<z
    if x<0 or y<0 or x>=tile_count or y>=tile_count:
        raise HTTPException(404,'Координаты картографической плитки вне диапазона.')

    cache_root=resolve_data_path(settings.data_dir)/'map_tiles'/str(z)/str(x)
    tile_path=cache_root/f'{y}.png'
    metadata_path=cache_root/f'{y}.json'
    cache_key=f'{z}/{x}/{y}'
    lock=await _map_tile_lock(cache_key)

    async with lock:
        now=time.time()
        metadata={}
        if metadata_path.is_file():
            try:
                metadata=json.loads(metadata_path.read_text(encoding='utf-8'))
            except Exception:
                metadata={}
        has_cached=tile_path.is_file() and tile_path.stat().st_size>0
        cache_control=str(metadata.get('cache_control') or 'public, max-age=604800')
        etag=str(metadata.get('etag') or '')
        last_modified=str(metadata.get('last_modified') or '')
        expires_at=float(metadata.get('expires_at') or 0)

        response_headers={'Cache-Control':cache_control,'X-Map-Tile-Cache':'HIT'}
        if etag:
            response_headers['ETag']=etag
        if last_modified:
            response_headers['Last-Modified']=last_modified

        if has_cached and expires_at>now:
            if etag and request.headers.get('if-none-match')==etag:
                return Response(status_code=304,headers=response_headers)
            return Response(tile_path.read_bytes(),media_type='image/png',headers=response_headers)

        upstream_headers={
            'User-Agent':MAP_TILE_USER_AGENT,
            # OSM policy requires website Referer to be retained through a proxy.
            'Referer':request.headers.get('referer') or str(request.base_url),
            'Accept':'image/png,image/*;q=0.9,*/*;q=0.5',
        }
        if has_cached and etag:
            upstream_headers['If-None-Match']=etag
        if has_cached and last_modified:
            upstream_headers['If-Modified-Since']=last_modified

        try:
            tile_url=MAP_TILE_URL_TEMPLATE.format(z=z,x=x,y=y)
            if not tile_url.startswith('https://'):
                raise ValueError('Адрес картографических плиток должен использовать HTTPS.')
            async with httpx.AsyncClient(timeout=20,follow_redirects=True) as client:
                upstream=await client.get(tile_url,headers=upstream_headers)

            if upstream.status_code==304 and has_cached:
                cache_control=str(upstream.headers.get('cache-control') or cache_control)
                ttl=_map_tile_ttl(dict(upstream.headers)) if upstream.headers else _MAP_TILE_FALLBACK_TTL
                metadata.update({
                    'cache_control':cache_control,
                    'etag':upstream.headers.get('etag') or etag,
                    'last_modified':upstream.headers.get('last-modified') or last_modified,
                    'expires_at':time.time()+ttl,
                })
                _write_map_tile_metadata(metadata_path,metadata)
                response_headers={
                    'Cache-Control':cache_control,
                    'X-Map-Tile-Cache':'REVALIDATED',
                }
                if metadata.get('etag'):
                    response_headers['ETag']=metadata['etag']
                if metadata.get('last_modified'):
                    response_headers['Last-Modified']=metadata['last_modified']
                return Response(tile_path.read_bytes(),media_type='image/png',headers=response_headers)

            if upstream.status_code!=200:
                if has_cached:
                    response_headers['X-Map-Tile-Cache']='STALE'
                    response_headers['Warning']='110 - "Response is stale; upstream tile unavailable"'
                    return Response(tile_path.read_bytes(),media_type='image/png',headers=response_headers)
                raise HTTPException(503,f'Картографический сервер вернул HTTP {upstream.status_code}.')
            content_type=str(upstream.headers.get('content-type') or '')
            if not content_type.lower().startswith('image/'):
                raise HTTPException(502,'Картографический сервер вернул не изображение.')

            cache_root.mkdir(parents=True,exist_ok=True)
            temporary=tile_path.with_suffix('.png.tmp')
            temporary.write_bytes(upstream.content)
            temporary.replace(tile_path)

            cache_control=str(upstream.headers.get('cache-control') or 'public, max-age=604800')
            metadata={
                'cache_control':cache_control,
                'etag':upstream.headers.get('etag') or '',
                'last_modified':upstream.headers.get('last-modified') or '',
                'expires_at':time.time()+_map_tile_ttl(dict(upstream.headers)),
                'content_type':content_type,
            }
            _write_map_tile_metadata(metadata_path,metadata)
            response_headers={
                'Cache-Control':cache_control,
                'X-Map-Tile-Cache':'MISS',
            }
            if metadata['etag']:
                response_headers['ETag']=metadata['etag']
            if metadata['last_modified']:
                response_headers['Last-Modified']=metadata['last_modified']
            return Response(upstream.content,media_type='image/png',headers=response_headers)

        except HTTPException:
            raise
        except (httpx.HTTPError,ValueError,OSError) as exc:
            if has_cached:
                response_headers['X-Map-Tile-Cache']='STALE'
                response_headers['Warning']='110 - "Response is stale; upstream tile unavailable"'
                return Response(tile_path.read_bytes(),media_type='image/png',headers=response_headers)
            raise HTTPException(503,f'Не удалось загрузить карту OpenStreetMap: {exc}') from exc
