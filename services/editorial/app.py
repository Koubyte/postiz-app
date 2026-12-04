import asyncio
import json
import os
import re
import threading
from contextlib import asynccontextmanager
from datetime import datetime,timezone,timedelta
from pathlib import Path
import requests
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from blog_series import BlogSeries
from store import Store, Conflict, now, uid, dumps, PARIS, monday_next
from generation import Generator, GenerationError, validate_plan, validate_content, safe_sources
from publisher import Publisher
from media import MediaBlocked
from conversation import Conversation
from companion import Companion
from agent import AgentService, BearerGate, build_mcp, INSTRUCTIONS, BOT_PROMPT
from spacing import calendar_times as read_calendar, reservations, available_slot
from overview import list_contents, content_detail
from strategy import Strategy, JOBS as STRATEGY_JOBS
from public_images import optimized_article, public_image_path, SUPPORTED_DERIVATIVE_SUFFIXES

ROOT=Path(__file__).parent
store=Store(os.environ.get('EDITORIAL_DATA','/data'))
generator=Generator(store)
publisher=Publisher(store,generator)
conversation=Conversation(store,generator)
companion=Companion(store,generator)
stop=threading.Event()

def calendar_times(exclude_ids=()):return read_calendar(publisher,exclude_ids)

agent_service=AgentService(store,calendar_times,publisher)
strategy=Strategy(store,generator,publisher,agent_service)
agent_service.strategy=strategy
agent_mcp=build_mcp(agent_service)
agent_asgi=BearerGate(agent_mcp.streamable_http_app(),agent_service)

def safe_error(exc):
    return str(exc)[:500] if isinstance(exc,(Conflict,GenerationError,MediaBlocked)) else 'Une étape a échoué. Aucun nouvel envoi ne sera effectué sans vérification.'

def render_demand(id):
    # Resolve the missing product/reference without regenerating supplied copy.
    conversation.resolve_product(id)
    generator.render(id)

def work(chat_only=False):
    while not stop.wait(3):
        if store.paused():continue
        with store.db() as db:
            row=db.execute("SELECT * FROM jobs WHERE status='queued' AND (kind='chat')=? ORDER BY updated LIMIT 1",(int(chat_only),)).fetchone()
            if not row:continue
            job=dict(row)
            db.execute("UPDATE jobs SET status='running',attempts=attempts+1,updated=? WHERE id=?",(now(),job['id']))
            if job['kind'] in STRATEGY_JOBS:strategy.started(db,job['kind'],job['target'])
            if job['kind']=='plan':db.execute("UPDATE weeks SET status='preparing' WHERE id=?",(job['target'],))
            if job['kind'] in ('render','demand_render'):db.execute("UPDATE items SET status='rendering' WHERE id=?",(job['target'],))
            if job['kind'] in ('draft','draft_text','demand','companion'):db.execute("UPDATE items SET status='generating' WHERE id=? AND status IN ('queued','failed')",(job['target'],))
        try:
            if job['kind'] in STRATEGY_JOBS:strategy.run(job['kind'],job['target'])
            else:{'plan':generator.plan,'draft':generator.draft,'draft_text':lambda target:generator.draft(target,text_only=True),'render':generator.render,'demand_render':render_demand,'revise':generator.revise,'chat':conversation.answer,'demand':conversation.draft,'companion':companion.run}[job['kind']](job['target'])
            with store.db() as db:
                db.execute("UPDATE jobs SET status='done',updated=? WHERE id=?",(now(),job['id']))
                db.execute("UPDATE weeks SET status='review' WHERE status='generating' AND EXISTS(SELECT 1 FROM items WHERE week_id=weeks.id) AND NOT EXISTS(SELECT 1 FROM items WHERE week_id=weeks.id AND status IN ('queued','generating','rendering'))")
        except Exception as exc:
            message=safe_error(exc)
            with store.db() as db:
                # Bounded retries for generation only. Publishing is a separate path.
                retry=job['attempts']<1
                db.execute('UPDATE jobs SET status=?,updated=? WHERE id=?',('queued' if retry else 'failed',now(),job['id']))
                if job['kind'] in STRATEGY_JOBS:
                    strategy.failed(db,job['kind'],job['target'],message,retry)
                elif job['kind']=='chat':
                    db.execute('UPDATE messages SET status=?,error=? WHERE id=?',('queued' if retry else 'failed',message,job['target']))
                elif job['kind']=='revise':
                    if not retry:store.fail_revision(db,job['target'],message)
                else:
                    table='weeks' if job['kind']=='plan' else 'items'
                    # A queued retry is still active work, not a terminal failure.
                    # Keep manual retry/edit controls unavailable until this job ends.
                    status=('preparing' if job['kind']=='plan' else 'queued') if retry else 'failed'
                    db.execute(f"UPDATE {table} SET status=?,error=? WHERE id=?",(status,None if retry else message,job['target']))
                store.event(db,message)
                if not retry:db.execute("UPDATE weeks SET status='review' WHERE status='generating' AND EXISTS(SELECT 1 FROM items WHERE week_id=weeks.id) AND NOT EXISTS(SELECT 1 FROM items WHERE week_id=weeks.id AND status IN ('queued','generating','rendering'))")

def schedule():
    count=0
    while not stop.wait(15):
        if store.paused():continue
        # Catch up the current due slot once; these jobs only research/read or draft.
        try:strategy.tick()
        except Conflict:pass  # Pause or a full queue can be retried next tick.
        local=datetime.now(timezone.utc).astimezone(PARIS)
        if local.weekday()>4 or (local.weekday()==4 and local.hour>=9):store.prepare()
        with store.db() as db:due=[r[0] for r in db.execute("SELECT id FROM items WHERE status='approved' AND (kind='social' OR scheduled_at<=?) ORDER BY scheduled_at",(now(),))]
        for id in due:
            try:publisher.deliver(id)
            except Exception as exc:
                with store.db() as db:
                    db.execute("UPDATE items SET status='blocked',error=? WHERE id=?",(safe_error(exc),id));store.event(db,safe_error(exc))
        count+=1
        if count%4==0:
            try:publisher.reconcile()
            except Exception:pass  # Later reconciliation is safe and never creates a post.

@asynccontextmanager
async def lifespan(app):
    store.recover()
    strategy.recover()
    threads=[]
    if os.environ.get('EDITORIAL_WORKER','true')=='true':
        # One process per persistent store; no duplicate workers across uvicorn instances.
        import fcntl
        lock=open(store.root/'worker.lock','w')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for target in (work,schedule):
            t=threading.Thread(target=target,daemon=True);t.start();threads.append(t)
        t=threading.Thread(target=work,args=(True,),daemon=True);t.start();threads.append(t)
        series_mode = os.environ.get('EDITORIAL_BLOG_SERIES_MODE', 'off')
        if series_mode in ('draft', 'publish'):
            blog_series = BlogSeries(store, generator)
            t = threading.Thread(target=blog_series.run, args=(stop, series_mode), daemon=True, name='blog-series')
            t.start(); threads.append(t)
    async with agent_mcp.session_manager.run():
        try:yield
        finally:stop.set()

app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
app.mount('/editorial/agent',agent_asgi)
app.mount('/editorial/static',StaticFiles(directory=ROOT/'static'),name='static')

@app.middleware('http')
async def headers(request,call_next):
    response=await call_next(request)
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='same-origin'
    response.headers['X-Frame-Options']='SAMEORIGIN'
    response.headers['Content-Security-Policy']="default-src 'self'; img-src 'self' https: data:; style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'"
    response.headers.setdefault('Cache-Control','no-store')
    return response

@app.exception_handler(Conflict)
@app.exception_handler(GenerationError)
async def problem(request,exc):return JSONResponse({'error':safe_error(exc)},status_code=409)

async def actor(request):
    cookie=request.headers.get('cookie','')
    if not cookie:raise HTTPException(401,'Connectez-vous à Postiz.')
    try:
        response=await asyncio.to_thread(requests.get,os.environ['POSTIZ_INTERNAL_URL'].rstrip('/')+'/api/user/self',headers={'Cookie':cookie,'Host':os.environ['PUBLIC_URL'].split('://')[1]},timeout=8,allow_redirects=False)
        data=response.json() if response.status_code==200 else {}
    except Exception:raise HTTPException(401,'Connexion Postiz indisponible.')
    if data.get('orgId')!=os.environ['POSTIZ_ORG_ID'] or data.get('email','').casefold()!=os.environ['EDITORIAL_OWNER_EMAIL'].casefold() or data.get('impersonate'):
        raise HTTPException(403,'Ce studio est réservé au propriétaire Planète Laser.')
    return str(data['id'])

async def body(request):
    if request.headers.get('origin')!=os.environ['PUBLIC_URL'].rstrip('/') or request.headers.get('x-editorial-action')!='1':raise HTTPException(403,'Origine de la demande refusée.')
    chunks=[];size=0
    async for chunk in request.stream():
        size+=len(chunk)
        if size>512*1024:raise HTTPException(413,'Demande trop volumineuse.')
        chunks.append(chunk)
    try:data=json.loads(b''.join(chunks))
    except ValueError:raise HTTPException(400,'JSON invalide.')
    if not isinstance(data,dict):raise HTTPException(400,'Objet JSON requis.')
    return data

def date(value):
    try:
        d=datetime.fromisoformat(value.replace('Z','+00:00'))
        if not d.tzinfo:raise ValueError()
        return d.astimezone(timezone.utc).isoformat()
    except (ValueError,AttributeError):raise Conflict('La date doit comporter un fuseau horaire.')

def editable_content(value,item):
    if not isinstance(value,dict):raise Conflict('Contenu invalide.')
    allowed_input=('title','headline','facebook','instagram','markdown','excerpt','slug','category','alt','sources','seo_title','seo_description','tags','template','carousel_slides','visual_instructions')
    merged={**item['content'],**{k:v for k,v in value.items() if k in allowed_input}}
    if 'visual_instructions' in merged:
        vi=str(merged['visual_instructions'] or '').strip()[:2000]
        if vi:merged['visual_instructions']=vi
        else:merged.pop('visual_instructions',None)
    # Do not flag a catalogue price that was already injected by the studio.
    checked=dict(merged)
    price=item['content'].get('price_text')
    if price:
        for field in ('facebook','instagram','markdown'):
            if field in checked:checked[field]=checked[field].replace('Prix : '+price+'.','').replace('Prix Planète Laser : '+price+'.','')
    checked=validate_content(checked,item['kind'])
    for key in ('title','headline','excerpt','slug','category','alt','sources','seo_title','seo_description','tags','template','carousel_slides'):
        if key in checked:merged[key]=checked[key]
    for key in ('seo_title','seo_description','tags','carousel_slides','visual_instructions'):
        if key in value and key not in checked and not merged.get(key):merged.pop(key,None)
    # Quality notes describe the agent's last submission; the live review panel replaces them.
    kept=[n for n in item['content'].get('editorial_notes',[]) if not n.startswith('Qualité : ')]
    merged['editorial_notes']=list(dict.fromkeys(kept+checked['editorial_notes']))
    return merged

@app.get('/health')
def health():return {'status':'ok'}
@app.get('/editorial')
def redirect():return FileResponse(ROOT/'static'/'index.html')
@app.get('/editorial/')
def index():return FileResponse(ROOT/'static'/'index.html')

@app.get('/editorial/api/state')
async def state(request:Request):
    await actor(request)
    with store.db() as db:
        weeks=[]
        for row in db.execute('SELECT * FROM weeks ORDER BY week DESC LIMIT 12'):
            week=dict(row);week['plan']=json.loads(week['plan']);week['items']=[]
            for ir in db.execute('SELECT id FROM items WHERE week_id=? ORDER BY kind DESC,slot',(week['id'],)):
                item=store.item(ir[0],db)
                for key,field in [('media','media_url'),('blog_media','blog_media_url'),('source_media','source_media_url'),('source_media_2','source_media_2_url'),('source_media_3','source_media_3_url'),('mask_media','mask_media_url')]:
                    item[field]='/editorial/media/'+item['media'][key] if item['media'].get(key) else None
                item['deliveries']=[{**dict(r),'result':json.loads(r['result'])} for r in db.execute('SELECT * FROM deliveries WHERE item_id=?',(item['id'],))]
                week['items'].append(item)
            change=db.execute("SELECT slot FROM plan_changes WHERE week_id=? AND status='queued' ORDER BY created DESC LIMIT 1",(week['id'],)).fetchone()
            week['pending_slot']=change['slot'] if change else None
            weeks.append(week)
        reqs=[dict(r) for r in db.execute('SELECT * FROM requests ORDER BY created DESC LIMIT 100')]
        events=[dict(r) for r in db.execute('SELECT * FROM events ORDER BY id DESC LIMIT 40')]
        paused=db.execute("SELECT value FROM settings WHERE key='paused'").fetchone()[0]=='true'
    products=[{k:p.get(k) for k in ('id','title','ean','url','thumbnail','price','available')} for p in generator.catalogue]
    return {'paused':paused,'weeks':weeks,'requests':reqs,'products':products,'events':events}

@app.post('/editorial/api/requests')
async def add_request(request:Request):
    who=await actor(request);data=await body(request)
    return {'id':store.add_request(data.get('query',''),data.get('note',''),data.get('price_mode','hide'),data.get('price'),data.get('priority','normal'),who)}

@app.post('/editorial/api/requests/{id}/delete')
async def delete_request(id:str,request:Request):
    who=await actor(request);await body(request)
    store.delete_request(id,who)
    return {'ok':True}

@app.get('/editorial/api/catalogue')
async def search_catalogue_api(request:Request,q:str=Query('',max_length=300),category:str=Query('',max_length=120),in_stock:bool=False,limit:int=Query(12,ge=1,le=50)):
    await actor(request)
    return await asyncio.to_thread(agent_service.search_catalogue,q,category,in_stock,None,None,limit)

@app.get('/editorial/api/rules')
async def get_rules_api(request:Request):
    await actor(request)
    return store.get_rules()

@app.post('/editorial/api/rules')
async def save_rules_api(request:Request):
    who=await actor(request);data=await body(request)
    return store.save_rules(data,who)

@app.get('/editorial/api/agent-activity')
async def agent_activity_api(request:Request):
    await actor(request)
    with store.db() as db:
        events=[dict(r) for r in db.execute("SELECT id,created,message,actor FROM events WHERE actor IN ('grok-agent','owner-via-grok') OR message LIKE '%Grok%' ORDER BY id DESC LIMIT 40")]
        counts={
            'review':db.execute("SELECT count(*) FROM items WHERE status='review'").fetchone()[0],
            'queued':db.execute("SELECT count(*) FROM items WHERE status IN ('queued','generating','rendering')").fetchone()[0],
            'published':db.execute('SELECT count(*) FROM published').fetchone()[0],
            'week_status':(db.execute('SELECT status FROM weeks ORDER BY week DESC LIMIT 1').fetchone() or [None])[0],
        }
    return {'events':events,'stats':counts}

@app.get('/editorial/api/contents')
async def contents(request:Request,q:str=Query('',max_length=1000),filter:str='all',offset:int=Query(0,ge=0),limit:int=Query(30,ge=1,le=1000)):
    await actor(request)
    return list_contents(store,q=q,filter=filter,offset=offset,limit=limit)

@app.get('/editorial/api/contents/{id}')
async def content(id:str,request:Request):
    await actor(request)
    return content_detail(store,id)

@app.get('/editorial/api/strategy')
async def strategy_context(request:Request):
    await actor(request)
    return strategy.context()

@app.post('/editorial/api/strategy/watch')
@app.post('/editorial/api/strategy/report')
async def strategy_refresh(request:Request):
    await actor(request);data=await body(request)
    return strategy.queue('watch' if request.url.path.endswith('/watch') else 'performance',data.get('request_id'))

@app.post('/editorial/api/strategy/ideas/{id}/prepare')
async def strategy_idea(id:str,request:Request):
    await actor(request);data=await body(request)
    return await asyncio.to_thread(strategy.prepare_idea,id,data.get('request_id'),data.get('create_blog',False),data.get('scheduled_at'))

@app.post('/editorial/api/strategy/campaigns')
async def strategy_campaign(request:Request):
    await actor(request);data=await body(request)
    return strategy.create_campaign(data.get('request_id'),data.get('brief'),data.get('start_date'),data.get('end_date'),data.get('post_count',3),data.get('create_blog',True))

@app.post('/editorial/api/strategy/campaigns/{id}/prepare')
async def strategy_campaign_prepare(id:str,request:Request):
    await actor(request);data=await body(request)
    return strategy.prepare_campaign(id,data.get('revision'),data.get('request_id'))

@app.post('/editorial/api/strategy/campaigns/{id}/retry')
async def strategy_campaign_retry(id:str,request:Request):
    await actor(request);data=await body(request)
    return strategy.retry_campaign(id,data.get('revision'),data.get('request_id'))

@app.post('/editorial/api/prepare')
async def prepare(request:Request):
    await actor(request);await body(request)
    return {'id':store.prepare()}

@app.post('/editorial/api/pause')
async def pause(request:Request):
    who=await actor(request);data=await body(request)
    if type(data.get('paused')) is not bool:raise Conflict('Choisissez pause ou reprise.')
    with store.db() as db:
        db.execute("UPDATE settings SET value=? WHERE key='paused'",('true' if data['paused'] else 'false',));store.event(db,'Préparation et publication suspendues.' if data['paused'] else 'Préparation et publication reprises.',who)
    return {'ok':True}

@app.post('/editorial/api/weeks/{id}/subjects/{slot}/revise')
async def revise_subject(id:str,slot:int,request:Request):
    who=await actor(request);data=await body(request)
    return {'id':store.revise_subject(id,slot,data.get('revision'),data.get('instruction',''),data.get('request_id'),who)}

@app.post('/editorial/api/weeks/{id}/save')
@app.post('/editorial/api/weeks/{id}/approve')
async def plan_action(id:str,request:Request):
    who=await actor(request);data=await body(request)
    if request.url.path.endswith('/approve'):
        store.approve_week(id,data.get('revision'),who)
    else:
        store.save_week(id,data.get('revision'),data.get('plan'),who)
    return {'ok':True}

@app.post('/editorial/api/weeks/{id}/retry')
async def retry_week(id:str,request:Request):
    who=await actor(request);data=await body(request)
    store.retry_week(id,data.get('revision'),who)
    return {'ok':True}

@app.post('/editorial/api/items/{id}/save')
@app.post('/editorial/api/items/{id}/approve')
@app.post('/editorial/api/items/{id}/reject')
@app.post('/editorial/api/items/{id}/retry')
async def item_action(id:str,request:Request):
    who=await actor(request);data=await body(request);action=request.url.path.rsplit('/',1)[-1]
    if action=='save':
        item=store.item(id)
        store.save_item(id,data.get('revision'),editable_content(data.get('content',{}),item),date(data.get('scheduled_at')),who)
    elif action=='approve':
        item=store.item(id);editable_content(item['content'],item)
        with store.db() as db:
            demand=db.execute('SELECT 1 FROM demand_items WHERE item_id=?',(id,)).fetchone()
        if demand and item['kind']=='social':
            occupied=await asyncio.to_thread(calendar_times)
            with store.db() as db:
                proposed=available_slot(item['scheduled_at'],occupied+reservations(db,id))
                if proposed!=item['scheduled_at']:
                    label=datetime.fromisoformat(proposed).astimezone(PARIS).strftime('%d/%m à %H:%M')
                    raise Conflict('Ce créneau est trop proche d’un autre sujet. Enregistrez un nouvel horaire, par exemple le '+label+' (Paris), puis validez.')
        # The authenticated approval click includes the owner's standing media confirmation.
        store.approve_item(id,data.get('revision'),who,True,data.get('create_blog',False))
    else:
        with store.db() as db:
            item=store.item(id,db);store.check_revision(item,data.get('revision'))
            if db.execute("SELECT 1 FROM deliveries WHERE item_id=? AND status!='failed'",(id,)).fetchone():raise Conflict('Une livraison existe : vérifiez Postiz avant toute nouvelle tentative.')
            if item['status'] not in ('review','approved','rejected','failed','blocked'):raise Conflict('Cette opération est indisponible pendant le traitement.')
            if action=='reject':
                item['content']['_feedback']=str(data.get('note','À revoir'))[:2000]
                db.execute('UPDATE items SET content=? WHERE id=?',(dumps(item['content']),id))
                db.execute("UPDATE items SET status='rejected',approval_hash=NULL,approved_by=NULL,approved_at=NULL,error=? WHERE id=?",(str(data.get('note','À revoir'))[:1000],id));store.event(db,'Contenu renvoyé en correction.',who)
            else:
                # Explicit retry may replace text and media; always revoke approval.
                store.snapshot(db,item)
                db.execute("UPDATE items SET status='queued',revision=revision+1,approval_hash=NULL,approved_by=NULL,approved_at=NULL,error=NULL,media='{}' WHERE id=?",(id,))
                db.execute("DELETE FROM jobs WHERE target=?",(id,));store.job(db,'demand' if db.execute('SELECT 1 FROM demand_items WHERE item_id=?',(id,)).fetchone() else 'draft',id);store.event(db,'Nouvelle proposition demandée ; validation annulée.',who)
    return {'ok':True}

@app.post('/editorial/api/items/{id}/ai-revise')
async def item_ai_revise(id:str,request:Request):
    who=await actor(request);data=await body(request)
    if type(data.get('revision')) is not int:raise Conflict('Indiquez la révision du contenu.')
    result=agent_service.revise_from_owner(id,data['revision'],data.get('instruction',''),data.get('scope','both'),data.get('template'),who)
    return {'ok':True,'result':result,'item':content_detail(store,id)}

@app.post('/editorial/api/items/{id}/visual')
async def item_visual(id:str,request:Request):
    who=await actor(request);data=await body(request)
    if type(data.get('revision')) is not int:raise Conflict('Indiquez la révision du contenu.')
    result=agent_service.visual_from_owner(id,data['revision'],data,who)
    return {'ok':True,'result':result,'item':content_detail(store,id)}

# Shop photos: real locations the studio stages products in.
@app.get('/editorial/api/store-scenes')
async def store_scenes_api(request:Request):
    await actor(request)
    from scenes import list_scenes, STAGINGS
    return {'scenes':list_scenes(store),'stagings':STAGINGS}

@app.post('/editorial/api/store-scenes')
async def add_store_scene_api(request:Request):
    who=await actor(request)
    data=await binary_body(request,16*1024*1024)
    from urllib.parse import unquote
    from scenes import add_scene
    name=unquote(request.headers.get('x-file-name','Photo du magasin'))
    label=re.sub(r'\.[A-Za-z0-9]{2,5}$','',name).replace('_',' ').replace('-',' ').strip()[:80] or 'Photo du magasin'
    try:return await asyncio.to_thread(add_scene,store,data,label,'',[],who)
    except MediaBlocked as exc:raise Conflict(str(exc))

@app.post('/editorial/api/store-scenes/{id}')
async def update_store_scene_api(id:str,request:Request):
    who=await actor(request);data=await body(request)
    from scenes import update_scene
    return update_scene(store,id,data,who)

@app.post('/editorial/api/store-scenes/{id}/delete')
async def delete_store_scene_api(id:str,request:Request):
    who=await actor(request);await body(request)
    from scenes import delete_scene
    return delete_scene(store,id,who)

@app.post('/editorial/api/items/{id}/upload-image')
async def item_upload_image(id:str,request:Request):
    who=await actor(request)
    raw=await binary_body(request,8*1024*1024)
    from urllib.parse import unquote
    try:revision=int(request.headers.get('x-item-revision',''))
    except ValueError:raise Conflict('Indiquez la révision du contenu.')
    purpose=request.headers.get('x-image-purpose','final')
    filename=unquote(request.headers.get('x-file-name','image'))
    result=await asyncio.to_thread(agent_service.upload_image_from_owner,id,revision,purpose,raw,filename,who)
    return {'ok':True,'result':result,'item':content_detail(store,id)}

@app.post('/editorial/api/items/{id}/delete')
async def item_delete(id:str,request:Request):
    who=await actor(request);data=await body(request)
    if type(data.get('revision')) is not int:raise Conflict('Indiquez la révision du contenu.')
    store.delete_draft(id,data['revision'],who)
    return {'ok':True}

@app.post('/editorial/api/items/{id}/update-published')
async def update_published_article(id: str, request: Request):
    who = await actor(request)
    data = await body(request)
    allowed_keys = {'revision', 'markdown', 'title', 'excerpt', 'seo_title', 'seo_description', 'category', 'tags'}
    if not set(data) <= allowed_keys or type(data.get('revision')) is not int or not (set(data) - {'revision'}):
        raise Conflict('Indiquez la révision et les champs de l’article à modifier.')
    store.update_published_article(
        id, data['revision'], data.get('markdown'), who,
        title=data.get('title'), excerpt=data.get('excerpt'),
        seo_title=data.get('seo_title'), seo_description=data.get('seo_description'),
        category=data.get('category'), tags=data.get('tags'),
    )
    return {'ok': True, 'item': content_detail(store, id)}

@app.get('/editorial/media/{name}')
async def media(name:str,request:Request):
    await actor(request)
    if not re.fullmatch(r'[A-Za-z0-9_.-]+',name):raise HTTPException(404)
    path=store.root/'media'/name
    if not path.is_file() or path.suffix.lower() not in ('.png','.jpg','.jpeg','.webp'):raise HTTPException(404)
    return FileResponse(path)

@app.get('/editorial/public/articles')
def articles(view: str = 'full', after: str = '', slug: str = ''):
    import hashlib
    base = os.environ.get('PUBLIC_URL', '')
    if slug:
        with store.db() as db:
            row = db.execute('SELECT body FROM published WHERE slug=?', (slug,)).fetchone()
        return {'articles': [optimized_article(json.loads(row[0]), base)] if row else []}
    if view == 'full':
        return {'articles': [optimized_article(article, base) for article in store.public_articles()]}
    if view != 'index' or len(after) > 512:
        raise HTTPException(400, 'Invalid article index request')

    # Keyset pagination stays bounded when new articles are published between requests.
    limit = 200
    with store.db() as db:
        rows = db.execute('SELECT slug,body FROM published WHERE slug>? ORDER BY slug LIMIT ?',
                          (after, limit + 1)).fetchall()
    summaries = []
    for _, body in rows[:limit]:
        article = optimized_article(json.loads(body), base)
        content = article.pop('content', '')
        if not content.strip():
            continue
        article['readingMinutes'] = max(1, (len(content.split()) + 199) // 200)
        article['contentHash'] = hashlib.sha256(content.encode('utf-8')).hexdigest()
        explicit = article.get('catalogProductIds', [])
        handles = [value for value in explicit if isinstance(value, str) and
                   re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', value)] if isinstance(explicit, list) else []
        embeds = re.findall(r'^[ \t]*\[produit:([a-z0-9]+(?:-[a-z0-9]+)*)\][ \t]*\r?$', content, re.M)
        article['catalogProductIds'] = list(dict.fromkeys([*handles, *embeds]))
        summaries.append(article)
    return {'version': 1, 'articles': summaries,
            'nextCursor': rows[limit - 1][0] if len(rows) > limit else None}

@app.get('/editorial/public/media/{name}')
def public_media(name:str):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
        raise HTTPException(404)
    suffix = next((s for s in SUPPORTED_DERIVATIVE_SUFFIXES if name.endswith(s)), '')
    original = name[:-len(suffix)] if suffix else name
    base = os.environ.get('PUBLIC_URL', '').rstrip('/') + '/editorial/public/media/'
    image_column = "json_extract(body, '$.imageUrl')"
    with store.db() as db:
        # Exact indexed lookup for ordinary local covers. Legacy external/relative
        # URLs are checked using only the image URL index, never article bodies.
        covers = db.execute(f'SELECT {image_column} FROM published WHERE {image_column} IN (?,?)',
                            (base + name, base + original)).fetchall()
        if not covers and ((store.root / 'media' / original).is_file() or (store.root / 'media' / name).is_file()):
            covers = db.execute(f'SELECT {image_column} FROM published INDEXED BY published_cover_url '
                                f'WHERE {image_column} IS NOT NULL').fetchall()
    path = public_image_path(store.root, name, [{'imageUrl': row[0]} for row in covers])
    if path is None:raise HTTPException(404)
    media_type='image/webp' if path.suffix.lower()=='.webp' else None
    return FileResponse(path,media_type=media_type,headers={'Cache-Control':'public, max-age=3600'})

async def binary_body(request,limit):
    if request.headers.get('origin')!=os.environ['PUBLIC_URL'].rstrip('/') or request.headers.get('x-editorial-action')!='1':raise HTTPException(403,'Origine de la demande refusée.')
    chunks=[];size=0
    async for chunk in request.stream():
        size+=len(chunk)
        if size>limit:raise HTTPException(413,'Fichier trop volumineux.')
        chunks.append(chunk)
    if not size:raise HTTPException(400,'Fichier vide.')
    return b''.join(chunks)

@app.post('/editorial/media-upload')
async def agent_media_upload(request:Request):
    # The token lives only in a private MCP response and this header, never in
    # an access-loggable URL. Claiming happens before reading any upload bytes.
    origin=request.headers.get('origin')
    if origin and origin!=os.environ['PUBLIC_URL'].rstrip('/'):
        raise HTTPException(403,'Origine de la demande refusée.')
    grant=await asyncio.to_thread(agent_service.claim_media_upload,request.headers.get('x-editorial-upload-token',''))
    chunks=[];size=0;limit=8*1024*1024
    async for chunk in request.stream():
        size+=len(chunk)
        if size>limit:raise HTTPException(413,'Fichier trop volumineux.')
        chunks.append(chunk)
    if not size:raise HTTPException(400,'Fichier vide.')
    import base64
    encoded=base64.b64encode(b''.join(chunks)).decode('ascii')
    args=('upload-'+uid(),grant['item_id'],grant['revision'],encoded)
    from agent_identity import current_identity
    identity={'key_id':grant['key_id'],'scope':'full'} if grant.get('key_id') else None
    context_token=current_identity.set(identity)
    try:
        if grant['purpose']=='reference':
            return await asyncio.to_thread(agent_service.attach_reference_image,*args,'Photo transmise par le propriétaire')
        return await asyncio.to_thread(agent_service.import_final_visual,*args)
    finally:current_identity.reset(context_token)

@app.get('/editorial/api/conversations')
async def conversations(request:Request):
    who=await actor(request)
    with store.db() as db:
        rows=[dict(r) for r in db.execute('SELECT * FROM conversations ORDER BY created DESC LIMIT 100')]
    return {'conversations':rows,'voice':bool(os.environ.get('TRANSCRIPTION_URL')),'spacing_minutes':120,'owner_id':who}

@app.post('/editorial/api/conversations')
async def new_conversation(request:Request):
    await actor(request);await body(request)
    return {'id':conversation.create()}

@app.get('/editorial/api/conversations/{id}')
async def get_conversation(id:str,request:Request):
    await actor(request)
    with store.db() as db:
        conversation.require(db,id)
        messages=[]
        for row in db.execute('SELECT * FROM messages WHERE conversation_id=? ORDER BY created',(id,)):
            msg=dict(row);msg['attachments']=json.loads(msg['attachments']);msg['proposals']=json.loads(msg['proposals'])
            msg['accepted']={str(i):r[0] for i in range(len(msg['proposals'])) if (r:=db.execute('SELECT value FROM settings WHERE key=?',('accepted:'+msg['id']+':'+str(i),)).fetchone())}
            messages.append(msg)
        photos=[{**dict(r),'url':'/editorial/media/'+r['filename']} for r in db.execute('SELECT id,name,filename FROM chat_photos WHERE conversation_id=?',(id,))]
        items=[]
        for row in db.execute('SELECT item_id FROM demand_items WHERE conversation_id=? ORDER BY rowid',(id,)):
            item=store.item(row[0],db)
            for key,field in [('media','media_url'),('blog_media','blog_media_url'),('source_media','source_media_url'),('source_media_2','source_media_2_url'),('source_media_3','source_media_3_url')]:
                item[field]='/editorial/media/'+item['media'][key] if item['media'].get(key) else None
            item['deliveries']=[{**dict(r),'result':json.loads(r['result'])} for r in db.execute('SELECT * FROM deliveries WHERE item_id=?',(item['id'],))]
            items.append(item)
    return {'messages':messages,'photos':photos,'items':items}

@app.post('/editorial/api/conversations/{id}/messages')
async def send_message(id:str,request:Request):
    who=await actor(request);data=await body(request)
    return {'id':conversation.send(id,data,who)}

@app.post('/editorial/api/conversations/{id}/photos')
async def add_photo(id:str,request:Request):
    await actor(request)
    data=await binary_body(request,12*1024*1024)
    from urllib.parse import unquote
    try:return await asyncio.to_thread(conversation.photo,id,data,unquote(request.headers.get('x-file-name','Photo produit')))
    except MediaBlocked as exc:raise Conflict(str(exc))

@app.post('/editorial/api/conversations/{id}/proposals/{message_id}')
async def prepare_proposal(id:str,message_id:str,request:Request):
    who=await actor(request);data=await body(request)
    # Calendar reads happen outside the write transaction; local reservations are
    # then rechecked under the transaction to serialize simultaneous requests.
    with store.db() as db:
        message=db.execute('SELECT proposals,target FROM messages WHERE id=? AND conversation_id=?',(message_id,id)).fetchone()
        index=data.get('index')
        proposals=json.loads(message['proposals']) if message else []
        if type(index) is not int or not 0<=index<len(proposals):raise Conflict('Proposition introuvable.')
        kind=store.item(message['target'],db)['kind'] if message['target'] else proposals[index].get('format','social')
    occupied=await asyncio.to_thread(calendar_times) if kind=='social' else []
    return {'id':conversation.accept(id,message_id,data,who,occupied)}

@app.post('/editorial/api/conversations/{id}/retry/{message_id}')
async def retry_message(id:str,message_id:str,request:Request):
    await actor(request);await body(request)
    with store.db() as db:
        if not db.execute("SELECT 1 FROM messages WHERE id=? AND conversation_id=? AND role='user' AND status='failed'",(message_id,id)).fetchone():raise Conflict('Ce message ne peut pas être relancé.')
        if db.execute("SELECT 1 FROM messages WHERE conversation_id=? AND status IN ('queued','running')",(id,)).fetchone():raise Conflict('Une réponse est déjà en cours.')
        db.execute("UPDATE messages SET status='queued',error=NULL WHERE id=?",(message_id,))
        db.execute("DELETE FROM jobs WHERE kind='chat' AND target=?",(message_id,));store.job(db,'chat',message_id)
    return {'ok':True}

@app.post('/editorial/api/transcribe')
async def transcribe(request:Request):
    await actor(request)
    data=await binary_body(request,12*1024*1024)
    url=os.environ.get('TRANSCRIPTION_URL')
    if not url:raise Conflict('La dictée est momentanément indisponible. Vous pouvez écrire votre brief.')
    def invoke():
        try:
            response=requests.post(url.rstrip('/')+'/transcribe',data=data,headers={'Authorization':'Bearer '+os.environ['CODEX_BRIDGE_TOKEN'],'Content-Type':'application/octet-stream'},timeout=180)
            if response.status_code==429:raise Conflict('Une transcription est déjà en cours. Réessayez dans un instant.')
            if response.status_code==422:raise Conflict('Audio illisible ou trop long. Dictez un message de moins de trois minutes.')
            if response.status_code!=200:raise Conflict('La transcription est indisponible. Votre message n’a pas été envoyé à l’IA.')
            text=response.json().get('text','')
            if not isinstance(text,str) or len(text)>6000:raise ValueError()
            return {'text':text}
        except requests.RequestException:raise Conflict('La transcription a pris trop de temps. Réessayez avec un message plus court.')
        except ValueError:raise Conflict('Réponse de transcription invalide.')
    return await asyncio.to_thread(invoke)


@app.get('/editorial/connect')
def connect_page():return FileResponse(ROOT/'static'/'connect.html')

@app.get('/editorial/api/agent-connection')
async def agent_connection(request:Request):
    await actor(request)
    rules=store.get_rules()
    instructions=INSTRUCTIONS+('\n\nConsignes personnalisées du propriétaire :\n'+rules['custom_instructions'] if rules.get('custom_instructions') else '')
    return {**agent_service.token_status(),'keys':agent_service.list_agent_keys(),'url':os.environ['PUBLIC_URL'].rstrip('/')+'/editorial/agent/mcp','instructions':instructions,'bot_prompt':BOT_PROMPT,'rules':rules}

@app.post('/editorial/api/agent-connection')
async def change_agent_connection(request:Request):
    who=await actor(request);data=await body(request)
    if data.get('action')=='rotate':return {'token':agent_service.rotate(who)}
    if data.get('action')=='revoke':agent_service.revoke(who);return {'ok':True}
    if data.get('action')=='create_key':return agent_service.create_agent_key(who,data.get('label',''),'full')
    if data.get('action')=='revoke_key':agent_service.revoke_agent_key(who,data.get('id'));return {'ok':True}
    raise Conflict('Action inconnue.')
